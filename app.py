import logging
import os
import hmac
import hashlib
from datetime import date
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from dotenv import load_dotenv

BASE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE, ".env"))

from agent import run_agent
from agent.history import (approve_action, create_followups, finish_action, get_action,
                            list_actions, list_history, record_analysis,
                            record_approval_failure, record_failure, reject_action)
from agent.notifications import NotificationError, email_ready, send_email
from agent.reader import SpreadsheetError

logging.basicConfig(level=logging.INFO)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.post("/api/analyze")
def api_analyze():
    source = "Uploaded task data"
    try:
        as_of = request.form.get("as_of") or None
        sheet_url = (request.form.get("sheet_url") or "").strip() or None
        if request.form.get("use_sample") == "1":
            source = "sample:tasks_50.csv"
            with open(os.path.join(BASE, "sample_data", "tasks_50.csv"), "rb") as fh:
                result = run_agent(filename="tasks_50.csv", data=fh.read(), as_of=as_of)
        else:
            up = request.files.get("file")
            if up and up.filename:
                source = Path(up.filename).name
                result = run_agent(filename=up.filename, data=up.read(), as_of=as_of)
            elif sheet_url:
                source = "Google Sheet " + hashlib.sha256(sheet_url.encode()).hexdigest()[:12]
                result = run_agent(sheet_url=sheet_url, as_of=as_of)
            else:
                result = run_agent(sheet_url=sheet_url, as_of=as_of)
        run_id = record_analysis(result, source)
        result["run_id"] = run_id
        result["automated_actions"] = create_followups(result, run_id)
        return jsonify(result)
    except SpreadsheetError as exc:
        record_failure(source, str(exc))
        return jsonify(error=str(exc)), 400
    except Exception:
        app.logger.exception("Unexpected error")
        record_failure(source, "Unexpected error while analysing the sheet.")
        return jsonify(error="Something went wrong while analysing the sheet."), 500


def _authorized_approver():
    expected = os.getenv("WORKFLOW_ADMIN_TOKEN", "").strip()
    supplied = request.headers.get("X-Admin-Token", "").strip()
    if not expected:
        return False, "WORKFLOW_ADMIN_TOKEN is not configured."
    if not supplied or not hmac.compare_digest(supplied, expected):
        return False, "Approval token is invalid."
    return True, ""


def _require_admin_json():
    authorized, error = _authorized_approver()
    return (None, None) if authorized else (jsonify(error=error), 403)


@app.get("/api/history")
def api_history():
    denied = _require_admin_json()
    if denied[0] is not None:
        return denied
    try:
        limit = max(1, min(int(request.args.get("limit", "50")), 200))
    except ValueError:
        return jsonify(error="limit must be an integer between 1 and 200."), 400
    return jsonify(list_history(limit))


@app.get("/api/notifications")
def api_notifications():
    denied = _require_admin_json()
    if denied[0] is not None:
        return denied
    return jsonify(actions=list_actions(), smtp_ready=email_ready(), approval_enabled=bool(os.getenv("WORKFLOW_ADMIN_TOKEN", "").strip()))


@app.post("/api/actions/<action_id>/approve")
def api_approve_action(action_id):
    data = request.get_json(silent=True) or {}
    authorized, error = _authorized_approver()
    if not authorized:
        record_approval_failure(action_id, error)
        return jsonify(error=error), 403
    if data.get("confirmed") is not True:
        record_approval_failure(action_id, "Explicit human confirmation was not supplied.")
        return jsonify(error="Explicit confirmation is required before sending an external notification."), 400
    approver = str(data.get("approved_by") or "").strip()[:100]
    if not approver:
        record_approval_failure(action_id, "Approver name was missing.")
        return jsonify(error="Enter the name of the person approving this notification."), 400
    action = get_action(action_id)
    if not action:
        return jsonify(error="Notification action was not found."), 404
    if action["status"] not in {"pending_approval", "failed"}:
        return jsonify(error=f"This action is already {action['status']} and cannot be sent again."), 409
    if action["status"] == "needs_recipient" or not action["recipient"]:
        record_approval_failure(action_id, "Assignee recipient email is missing or invalid.")
        return jsonify(error="Add an assignee email to the task before approving this notification."), 400
    if not email_ready():
        record_approval_failure(action_id, "Email delivery is not configured.")
        return jsonify(error="Email delivery is not configured. Set SMTP_HOST and SMTP_FROM first."), 503
    try:
        approve_action(action_id, approver)
        send_email(action["recipient"], action["subject"], action["body"])
        return jsonify(action=finish_action(action_id, True))
    except NotificationError as exc:
        record_approval_failure(action_id, str(exc))
        finish_action(action_id, False, str(exc))
        return jsonify(error=str(exc), action=get_action(action_id)), 502
    except ValueError as exc:
        return jsonify(error=str(exc)), 409


@app.post("/api/actions/<action_id>/reject")
def api_reject_action(action_id):
    data = request.get_json(silent=True) or {}
    authorized, error = _authorized_approver()
    if not authorized:
        record_approval_failure(action_id, error)
        return jsonify(error=error), 403
    if data.get("confirmed") is not True:
        record_approval_failure(action_id, "Explicit human rejection confirmation was not supplied.")
        return jsonify(error="Explicit confirmation is required to reject this notification."), 400
    approver = str(data.get("rejected_by") or "").strip()[:100]
    reason = str(data.get("reason") or "").strip()[:500]
    if not approver or not reason:
        record_approval_failure(action_id, "Rejecting user name or reason was missing.")
        return jsonify(error="Enter your name and a reason for rejecting this notification."), 400
    try:
        action = reject_action(action_id, approver, reason)
    except ValueError as exc:
        record_approval_failure(action_id, str(exc))
        return jsonify(error=str(exc)), 409
    return (jsonify(action=action), 200) if action else (jsonify(error="Notification action was not found."), 404)


@app.errorhandler(413)
def too_large(_):
    record_failure("upload", "File too large (max 5 MB).")
    return jsonify(error="File too large (max 5 MB)."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
