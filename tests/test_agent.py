import io
import json
import os
import sys
from datetime import date

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent import run_agent  # noqa: E402
from agent.reader import MAX_SHEET_BYTES, SpreadsheetError, read_google_sheet  # noqa: E402
import app as app_module  # noqa: E402
from app import app  # noqa: E402
from agent.history import list_history  # noqa: E402
from agent.notifications import send_email  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "sample_data", "tasks.csv")
SAMPLE_50 = os.path.join(os.path.dirname(__file__), "..", "sample_data", "tasks_50.csv")
EXPECTED_50 = os.path.join(os.path.dirname(__file__), "..", "sample_data", "tasks_50_expected.json")


@pytest.fixture(autouse=True)
def isolated_history(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKFLOW_DB_PATH", str(tmp_path / "workflow_history.sqlite3"))


def test_sample_findings():
    r = run_agent(filename="tasks.csv", data=open(SAMPLE, "rb").read(), as_of="2026-12-09")
    types = {f["type"] for f in r["findings"]}
    assert {"overdue", "missing_task", "invalid_deadline", "blocked"} <= types
    # Similar task names without a Task ID/project/date signature are not duplicates.
    assert "duplicate_task" not in types
    assert any("Amit" in f["responsible"] and f["type"] == "overdue" for f in r["findings"])
    assert "Project health:" in r["report"]


def test_excel_input():
    buf = io.BytesIO()
    pd.DataFrame({"Owner": ["A"], "Task": ["T"], "Due Date": ["2026-01-01"], "State": ["Done"]}).to_excel(buf, index=False)
    r = run_agent(filename="x.xlsx", data=buf.getvalue(), as_of="2026-12-09")
    assert r["findings"] == []


def test_bad_inputs():
    with pytest.raises(SpreadsheetError):
        run_agent(filename="x.txt", data=b"hi")
    with pytest.raises(SpreadsheetError):
        run_agent(filename="x.csv", data=b"a,b\n1,2\n")
    with pytest.raises(SpreadsheetError):
        run_agent()


def test_blank_rows_keep_original_sheet_row_numbers():
    data = b"Task,Status\nFirst,Pending\n\nBlocked,Blocked\n"
    result = run_agent(filename="rows.csv", data=data, as_of="2026-12-09")
    blocked = next(f for f in result["findings"] if f["type"] == "blocked")
    assert blocked["row"] == 4


def test_google_sheet_csv_export(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "text/csv; charset=utf-8", "Content-Length": "24"}
        closed = False

        def iter_content(self, chunk_size):
            assert chunk_size == 64 * 1024
            yield b"Task,Status\nSheet task,Open\n"

        def close(self):
            self.closed = True

    response = FakeResponse()
    def fake_get(url, **kwargs):
        assert "gid=42" in url
        assert kwargs["stream"] is True and kwargs["timeout"] == 20
        return response

    monkeypatch.setattr("agent.reader.requests.get", fake_get)
    columns, records = read_google_sheet("https://docs.google.com/spreadsheets/d/abc123/edit#gid=42")
    assert columns == ["Task", "Status"]
    assert records[0]["Task"] == "Sheet task"
    assert response.closed


def test_google_sheet_oversize_response_is_rejected(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "text/csv", "Content-Length": str(MAX_SHEET_BYTES + 1)}
        closed = False

        def iter_content(self, chunk_size):
            raise AssertionError("Oversize response should be rejected before download")

        def close(self):
            self.closed = True

    response = FakeResponse()
    monkeypatch.setattr("agent.reader.requests.get", lambda *_args, **_kwargs: response)
    with pytest.raises(SpreadsheetError, match="too large"):
        read_google_sheet("https://docs.google.com/spreadsheets/d/abc123/edit")
    assert response.closed


def test_50_row_regression_fixture_has_expected_findings_without_false_positives():
    with open(EXPECTED_50, encoding="utf-8") as fh:
        expected = json.load(fh)
    with open(SAMPLE_50, "rb") as fh:
        result = run_agent(filename="tasks_50.csv", data=fh.read(), as_of=expected["as_of"])
    actual = {}
    for finding in result["findings"]:
        actual.setdefault(finding["type"], []).append(finding["row"])
    for rows in actual.values():
        rows.sort()
    assert result["total_rows"] == expected["total_rows"]
    assert actual == expected["issue_rows"]
    assert all(f["recommendation"] and f["responsible"] for f in result["findings"])
    assert result["total_issues"] == len(result["findings"])
    assert result["affected_records"] == len({f["row"] for f in result["findings"]})
    assert result["total_issues"] == 17 and result["affected_records"] == 17
    assert set(f["severity"] for f in result["findings"]) == {"Critical", "High", "Medium", "Low"}
    assert sum(w["tasks"] for w in result["employee_workload"].values()) == 50
    assert sum(result["priority_distribution"].values()) == 50


def test_duplicate_task_names_with_different_ids_or_owners_are_not_duplicates():
    data = (b"Task ID,Employee,Project,Task,Start Date,Deadline,Status\n"
            b"T-1,Alice,Alpha,Review,2026-12-01,2026-12-20,In Progress\n"
            b"T-2,Bob,Alpha,Review,2026-12-01,2026-12-20,In Progress\n")
    result = run_agent(filename="same-name.csv", data=data, as_of="2026-12-07")
    assert not any(f["type"] == "duplicate_task" for f in result["findings"])


def test_analysis_creates_pending_reminder_and_requires_approval(monkeypatch):
    monkeypatch.setenv("WORKFLOW_ADMIN_TOKEN", "test-admin-token")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_FROM", "workflow@example.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    sent = []
    monkeypatch.setattr(app_module, "send_email", lambda to, subject, body: sent.append((to, subject, body)))
    csv = b"Task ID,Employee,Employee Email,Project,Task,Deadline,Status,Priority\nT-1,Ada,ada@example.test,Alpha,Ship release,2026-11-20,In Progress,Critical\n"
    client = app.test_client()
    response = client.post("/api/analyze", data={"as_of": "2026-12-07", "file": (io.BytesIO(csv), "tracker.csv")})
    assert response.status_code == 200
    data = response.json
    assert data["total_tasks"] == 1 and data["overdue_tasks"] == 1
    actions = data["automated_actions"]
    assert len(actions) == 1 and actions[0]["status"] == "pending_approval"
    action_id = actions[0]["id"]
    denied = client.post(f"/api/actions/{action_id}/approve", json={"confirmed": True, "approved_by": "Reviewer"})
    assert denied.status_code == 403 and sent == []
    missing_confirmation = client.post(f"/api/actions/{action_id}/approve", headers={"X-Admin-Token": "test-admin-token"},
                                       json={"confirmed": False, "approved_by": "Reviewer"})
    assert missing_confirmation.status_code == 400 and sent == []
    approved = client.post(f"/api/actions/{action_id}/approve", headers={"X-Admin-Token": "test-admin-token"},
                           json={"confirmed": True, "approved_by": "Reviewer"})
    assert approved.status_code == 200 and approved.json["action"]["status"] == "sent"
    assert len(sent) == 1 and sent[0][0] == "ada@example.test"
    history = list_history()
    event_types = {event["event_type"] for event in history["events"]}
    assert {"issue_detected", "notification_created", "notification_approved", "notification_sent"} <= event_types


def test_status_change_is_written_to_execution_history(tmp_path):
    from agent.history import record_analysis

    first = run_agent(filename="state.csv", data=b"Task ID,Employee,Project,Task,Status,Priority,Progress\nT-1,Ada,Alpha,Ship release,Pending,High,0\n", as_of="2026-12-07")
    record_analysis(first, "state.csv")
    second = run_agent(filename="state.csv", data=b"Task ID,Employee,Project,Task,Status,Priority,Progress,Completion Date\nT-1,Ada,Alpha,Ship release,Completed,High,100,2026-12-07\n", as_of="2026-12-07")
    record_analysis(second, "state.csv")
    events = list_history()["events"]
    change = next(event for event in events if event["event_type"] == "task_status_changed")
    assert change["detail"]["from"] == "pending" and change["detail"]["to"] == "completed"


def test_smtp_sender_uses_configured_secure_transport(monkeypatch):
    import smtplib

    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_FROM", "workflow@example.test")
    monkeypatch.setenv("SMTP_USERNAME", "workflow-user")
    monkeypatch.setenv("SMTP_PASSWORD", "test-password")
    deliveries = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("smtp.example.test", 587, 20)
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def starttls(self, context): assert context is not None
        def login(self, username, password): assert (username, password) == ("workflow-user", "test-password")
        def send_message(self, message): deliveries.append(message)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    send_email("ada@example.test", "Workflow follow-up", "Please review the overdue task.")
    assert len(deliveries) == 1 and deliveries[0]["To"] == "ada@example.test"
    assert "overdue task" in deliveries[0].get_content()


def test_history_and_notifications_require_admin_token(monkeypatch):
    client = app.test_client()
    monkeypatch.setenv("WORKFLOW_ADMIN_TOKEN", "a-strong-test-token")
    assert client.get("/api/history").status_code == 403
    headers = {"X-Admin-Token": "a-strong-test-token"}
    assert client.get("/api/history", headers=headers).status_code == 200
    assert client.get("/api/notifications", headers=headers).status_code == 200


def test_api():
    c = app.test_client()
    assert c.get("/health").json["status"] == "ok"
    assert c.get("/").status_code == 200
    sample = c.post("/api/analyze", data={"use_sample": "1", "as_of": "2026-12-07"})
    assert sample.status_code == 200 and sample.json["total_tasks"] == 50
    assert c.post("/api/analyze", data={}).status_code == 400
    r = c.post("/api/analyze", data={"file": (io.BytesIO(b"Task,Status\nA,Pending\n"), "t.csv")})
    assert r.status_code == 200
