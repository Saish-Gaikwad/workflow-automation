"""Deterministic task validation, impact classification, and report metrics."""
from collections import Counter, defaultdict
from datetime import date, datetime
import hashlib
import json
import math
import re

from dateutil import parser as dparser

from .reader import SpreadsheetError

ALIASES = {
    "task_id": ["task id", "task identifier", "ticket id", "work item id", "id"],
    "employee": ["employee", "employee name", "assignee", "assignee name", "assigned to",
                 "assigned employee", "task owner", "owner", "owner name", "person", "resource", "member"],
    "employee_email": ["employee email", "assignee email", "assigned email", "email", "email address"],
    "project": ["project", "project name", "program", "portfolio"],
    "task": ["task", "task name", "work", "title", "item", "activity", "ticket", "description"],
    "start_date": ["start date", "start", "started on", "planned start"],
    "deadline": ["deadline", "due", "due date", "end date", "target date", "eta"],
    "completion_date": ["completion date", "completed on", "date completed", "closed date"],
    "status": ["status", "state", "progress status", "stage"],
    "priority": ["priority", "urgency", "importance"],
    "progress": ["progress", "progress percent", "progress %", "completion %", "percent complete", "% complete"],
    "actual_hours": ["actual hours", "hours spent", "time spent", "logged hours"],
    "estimated_hours": ["estimated hours", "estimate hours", "planned hours", "hours estimate"],
}

STATUS_MAP = {
    "completed": {"completed", "complete", "done", "closed", "finished", "resolved"},
    "in progress": {"in progress", "in-progress", "ongoing", "wip", "started", "working", "active"},
    "pending": {"pending", "not started", "todo", "to do", "to-do", "open", "new", "waiting", "planned"},
    "blocked": {"blocked", "on hold", "hold", "stuck", "delayed", "at risk"},
}
PRIORITY_MAP = {
    "critical": {"critical", "urgent", "p0", "sev0", "severity 0"},
    "high": {"high", "p1", "sev1", "severity 1"},
    "medium": {"medium", "normal", "p2", "sev2", "severity 2"},
    "low": {"low", "minor", "p3", "p4", "sev3", "severity 3"},
}
SEVERITY_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}

GUIDANCE = {
    "missing_task": ("Add a clear task name before work is assigned.", "Project manager"),
    "missing_assignee": ("Assign an accountable employee and add their email if reminders are needed.", "Project manager"),
    "missing_deadline": ("Set a delivery deadline and confirm it with the assignee.", "Project manager and assignee"),
    "invalid_deadline": ("Replace the unreadable deadline with a valid date (YYYY-MM-DD is recommended).", "Assignee"),
    "invalid_start_date": ("Correct the start date using a valid date.", "Assignee"),
    "invalid_completion_date": ("Correct or remove the unreadable completion date.", "Assignee"),
    "invalid_status": ("Use a recognized status: Pending, In Progress, Blocked, or Completed.", "Assignee"),
    "invalid_priority": ("Set priority to Critical, High, Medium, or Low (P0–P3 are also accepted).", "Project manager"),
    "blocked": ("Contact the assignee, record the blocker, and agree on an owner and unblock date.", "Project manager and assignee"),
    "overdue": ("Confirm the remaining work, agree a recovery date, and update the tracker.", "Assignee and project manager"),
    "due_soon": ("Confirm the remaining work and raise any risk before the deadline.", "Assignee"),
    "progress_out_of_range": ("Correct progress to a percentage between 0 and 100.", "Assignee"),
    "completed_without_full_progress": ("Verify completion, then set progress to 100% or reopen the task.", "Assignee"),
    "pending_with_completion_date": ("Resolve the conflict: clear the completion date or mark the task Completed.", "Assignee"),
    "start_after_deadline": ("Re-plan the start/deadline dates or confirm the delivery commitment.", "Project manager"),
    "actual_hours_high": ("Review the estimate and time entries with the assignee; revise the plan if needed.", "Project manager and assignee"),
    "invalid_hours": ("Correct the hours field to a non-negative number.", "Assignee"),
    "duplicate_task": ("Compare the records, keep one canonical task, and merge or remove the duplicate.", "Project manager"),
}


def _norm_header(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value).lower()).strip()


def _norm(value):
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def detect_columns(columns):
    normalized = {_norm_header(c): c for c in columns}
    found = {}
    used = set()
    for field, names in ALIASES.items():
        for name in names:
            actual = normalized.get(_norm_header(name))
            if actual is not None and actual not in used:
                found[field] = actual
                used.add(actual)
                break
    if "task" not in found or "status" not in found:
        raise SpreadsheetError(
            "Could not find the required Task and Status columns. Add columns such as Task Name and Status. "
            "Found: " + ", ".join(columns)
        )
    return found


def normalize_status(raw):
    if raw is None:
        return None
    key = _norm(raw)
    for canonical, variants in STATUS_MAP.items():
        if key in variants:
            return canonical
    return "unknown"


def normalize_priority(raw):
    if raw is None:
        return None
    key = _norm(raw)
    for canonical, variants in PRIORITY_MAP.items():
        if key in variants:
            return canonical
    return "unknown"


def parse_date(raw, as_of):
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        default = datetime(as_of.year, as_of.month, as_of.day)
        return dparser.parse(text, dayfirst=True, default=default).date()
    except (ValueError, OverflowError, TypeError):
        return None


def parse_deadline(raw, as_of):  # compatibility for callers/tests
    return parse_date(raw, as_of)


def _number(raw):
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "").replace("%", "")
    try:
        value = float(text)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


def _date_key(value):
    return value.isoformat() if value else ""


def _task_identity(task_id, task, employee, project, start_date, deadline, row_number):
    if task_id:
        return "id:" + _norm(task_id)
    if task and employee and project:
        parts = [_norm(task), _norm(employee), _norm(project), _date_key(start_date), _date_key(deadline)]
        return "composite:" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    return f"row:{row_number}"


def _health(severity_counts):
    if severity_counts.get("Critical", 0):
        return "Critical"
    if severity_counts.get("High", 0):
        return "At risk"
    if severity_counts.get("Medium", 0):
        return "Needs attention"
    if severity_counts.get("Low", 0):
        return "Monitor"
    return "Healthy"


def analyze(columns, records, as_of=None, due_soon_days=2):
    as_of = as_of or date.today()
    cmap = detect_columns(columns)
    findings, rows_view, status_counts = [], [], Counter()
    flagged_rows, seen = set(), {}

    def flag(rownum, kind, severity, message, *, task_id, task, owner, email, project, status, priority):
        recommendation, fallback_owner = GUIDANCE[kind]
        findings.append({
            "row": rownum, "task_id": task_id, "employee": owner, "employee_email": email,
            "responsible": owner or fallback_owner, "project": project, "task": task,
            "status": status, "priority": priority or "Unspecified", "severity": severity,
            "type": kind, "message": message, "recommendation": recommendation,
        })
        flagged_rows.add(rownum)

    for i, rec in enumerate(records):
        rownum = rec.get("__source_row__", i + 2)
        get = lambda field: rec.get(cmap[field]) if field in cmap else None
        task_id, owner, email, project, task = get("task_id"), get("employee"), get("employee_email"), get("project"), get("task")
        raw_status, raw_priority = get("status"), get("priority")
        raw_start, raw_deadline, raw_completed = get("start_date"), get("deadline"), get("completion_date")
        raw_progress, raw_actual, raw_estimate = get("progress"), get("actual_hours"), get("estimated_hours")
        status = normalize_status(raw_status)
        priority = normalize_priority(raw_priority)
        start_date, deadline, completed_date = (parse_date(raw_start, as_of), parse_date(raw_deadline, as_of),
                                                  parse_date(raw_completed, as_of))
        progress, actual_hours, estimated_hours = _number(raw_progress), _number(raw_actual), _number(raw_estimate)
        status_counts[status or "missing"] += 1
        task_key = _task_identity(task_id, task, owner, project, start_date, deadline, rownum)
        rows_view.append({
            "row": rownum, "task_key": task_key, "task_id": task_id, "employee": owner,
            "employee_email": email, "project": project, "task": task, "start_date": raw_start,
            "deadline": raw_deadline, "completion_date": raw_completed, "status": raw_status,
            "normalized_status": status, "priority": raw_priority, "normalized_priority": priority,
            "progress": raw_progress, "actual_hours": raw_actual, "estimated_hours": raw_estimate,
        })
        common = dict(task_id=task_id, task=task, owner=owner, email=email, project=project,
                      status=raw_status, priority=priority)
        label = f"'{task}'" if task else "(unnamed task)"

        if not task:
            flag(rownum, "missing_task", "High", f"Row {rownum} is missing a task name.", **common)
        if not owner:
            flag(rownum, "missing_assignee", "Medium", f"Row {rownum} {label} has no assignee.", **common)
        if not raw_deadline:
            flag(rownum, "missing_deadline", "High", f"Row {rownum} {label} has no deadline.", **common)
        elif deadline is None:
            flag(rownum, "invalid_deadline", "High", f"Row {rownum} {label} has an unreadable deadline ('{raw_deadline}').", **common)
        if raw_start and start_date is None:
            flag(rownum, "invalid_start_date", "Medium", f"Row {rownum} {label} has an unreadable start date ('{raw_start}').", **common)
        if raw_completed and completed_date is None:
            flag(rownum, "invalid_completion_date", "Medium", f"Row {rownum} {label} has an unreadable completion date ('{raw_completed}').", **common)
        if not raw_status:
            flag(rownum, "invalid_status", "Medium", f"Row {rownum} {label} has no task status.", **common)
        elif status == "unknown":
            flag(rownum, "invalid_status", "Medium", f"Row {rownum} {label} has an unrecognized status ('{raw_status}').", **common)
        if raw_priority and priority == "unknown":
            flag(rownum, "invalid_priority", "Medium", f"Row {rownum} {label} has an invalid priority ('{raw_priority}').", **common)

        if status == "blocked":
            severity = "Critical" if priority == "critical" else "High"
            flag(rownum, "blocked", severity, f"Row {rownum} {label} is blocked.", **common)
        if status in {"pending", "in progress"} and deadline:
            days_late = (as_of - deadline).days
            if days_late > 0:
                severity = "Critical" if days_late >= 7 or priority == "critical" else "High"
                flag(rownum, "overdue", severity,
                     f"Row {rownum} {label} ({status}) is {days_late} day(s) overdue (deadline {deadline.isoformat()}).", **common)
            elif -due_soon_days <= days_late <= 0:
                due_severity = "Medium" if priority in {"high", "critical"} else "Low"
                flag(rownum, "due_soon", due_severity,
                     f"Row {rownum} {label} ({status}) is due in {abs(days_late)} day(s).", **common)

        if raw_progress and progress is None:
            flag(rownum, "progress_out_of_range", "Medium", f"Row {rownum} {label} has invalid progress ('{raw_progress}').", **common)
        elif progress is not None and not 0 <= progress <= 100:
            flag(rownum, "progress_out_of_range", "High", f"Row {rownum} {label} progress is {progress:g}%; it must be between 0% and 100%.", **common)
        if status == "completed" and "progress" in cmap and progress != 100:
            flag(rownum, "completed_without_full_progress", "Medium",
                 f"Row {rownum} {label} is Completed but progress is {progress:g}% (expected 100%)." if progress is not None
                 else f"Row {rownum} {label} is Completed but has no 100% progress value.", **common)
        if status == "pending" and raw_completed:
            flag(rownum, "pending_with_completion_date", "Medium",
                 f"Row {rownum} {label} is Pending but has a completion date ('{raw_completed}').", **common)
        if start_date and deadline and start_date > deadline:
            flag(rownum, "start_after_deadline", "High",
                 f"Row {rownum} {label} starts after its deadline ({start_date.isoformat()} > {deadline.isoformat()}).", **common)

        for raw, parsed, field in ((raw_actual, actual_hours, "actual"), (raw_estimate, estimated_hours, "estimated")):
            if raw and (parsed is None or parsed < 0):
                flag(rownum, "invalid_hours", "Medium", f"Row {rownum} {label} has invalid {field} hours ('{raw}').", **common)
        if actual_hours is not None and estimated_hours is not None and estimated_hours >= 0 and (estimated_hours > 0 or actual_hours > 0):
            ratio = actual_hours / estimated_hours if estimated_hours > 0 else float("inf")
            if ratio >= 2:
                flag(rownum, "actual_hours_high", "Critical",
                     f"Row {rownum} {label} has {actual_hours:g} actual hours against {estimated_hours:g} estimated hours ({ratio:.0%}).", **common)
            elif ratio >= 1.5:
                flag(rownum, "actual_hours_high", "High",
                     f"Row {rownum} {label} has {actual_hours:g} actual hours against {estimated_hours:g} estimated hours ({ratio:.0%}).", **common)

        # A task name alone is never a duplicate key. Prefer Task ID; otherwise
        # require task + assignee + project + at least one planning date.
        if task_id:
            duplicate_key = ("id", _norm(task_id))
        elif task and owner and project and (start_date or deadline):
            duplicate_key = ("composite", _norm(task), _norm(owner), _norm(project), _date_key(start_date), _date_key(deadline))
        else:
            duplicate_key = None
        if duplicate_key and duplicate_key in seen:
            prior = seen[duplicate_key]
            flag(rownum, "duplicate_task", "Medium",
                 f"Row {rownum} {label} duplicates row {prior} using its Task ID or task/assignee/project/date signature.", **common)
        elif duplicate_key:
            seen[duplicate_key] = rownum

    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["row"], f["type"]))
    severity_counts = Counter(f["severity"] for f in findings)
    type_counts = Counter(f["type"] for f in findings)
    completed_rows = [r["row"] for r in rows_view if normalize_status(r["status"]) == "completed"]
    unique_by_type = lambda kind: len({f["row"] for f in findings if f["type"] == kind})
    priority_distribution = Counter((r["normalized_priority"] if r["normalized_priority"] not in (None, "unknown") else
                                     ("invalid" if r["normalized_priority"] == "unknown" else "unspecified")) for r in rows_view)
    workload = defaultdict(lambda: {"tasks": 0, "open": 0, "overdue": 0, "blocked": 0})
    row_findings = defaultdict(set)
    for f in findings:
        row_findings[f["row"]].add(f["type"])
    for row in rows_view:
        person = row["employee"] or "Unassigned"
        stats = workload[person]
        stats["tasks"] += 1
        if row["normalized_status"] not in {"completed", None}:
            stats["open"] += 1
        stats["overdue"] += int("overdue" in row_findings[row["row"]])
        stats["blocked"] += int("blocked" in row_findings[row["row"]])
    affected_rows = sorted(flagged_rows)
    next_actions = [{k: f[k] for k in ("row", "task", "employee", "responsible", "severity", "type", "recommendation")}
                    for f in findings]
    result = {
        "as_of": as_of.isoformat(), "columns_detected": cmap, "total_rows": len(records),
        "total_tasks": len(records), "flagged_rows": len(affected_rows), "affected_records": len(affected_rows),
        "total_issues": len(findings), "status_counts": dict(status_counts),
        "severity_counts": {s: severity_counts.get(s, 0) for s in SEVERITY_ORDER},
        "issue_counts": dict(type_counts), "priority_distribution": dict(priority_distribution),
        "employee_workload": dict(workload), "findings": findings, "rows": rows_view,
        "completed_rows": completed_rows, "completed_tasks": status_counts.get("completed", 0),
        "pending_tasks": status_counts.get("pending", 0), "overdue_tasks": unique_by_type("overdue"),
        "blocked_tasks": unique_by_type("blocked"), "critical_issues": [f for f in findings if f["severity"] == "Critical"],
        "project_health": _health(severity_counts), "next_actions": next_actions,
    }
    return result
