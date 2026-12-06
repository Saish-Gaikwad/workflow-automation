"""Deterministic report rendering from analyzer-calculated metrics and findings."""


def rule_based_report(result):
    lines = [
        f"Project health: {result['project_health']} (as of {result['as_of']})",
        f"Tasks reviewed: {result['total_tasks']} | Affected records: {result['affected_records']} | "
        f"Total issues: {result['total_issues']}",
        (f"Completed: {result['completed_tasks']} | Pending: {result['pending_tasks']} | "
         f"Overdue: {result['overdue_tasks']} | Blocked: {result['blocked_tasks']}"),
        "",
        "Issue severity:",
    ]
    lines.extend(f"- {severity}: {count}" for severity, count in result["severity_counts"].items())
    lines += ["", "Priority distribution:"]
    if result["priority_distribution"]:
        lines.extend(f"- {priority.title()}: {count}" for priority, count in sorted(result["priority_distribution"].items()))
    else:
        lines.append("- No priority values provided.")
    lines += ["", "Employee workload:"]
    if result["employee_workload"]:
        for employee, stats in sorted(result["employee_workload"].items(), key=lambda pair: pair[0].lower()):
            lines.append(f"- {employee}: {stats['tasks']} task(s), {stats['open']} open, "
                         f"{stats['overdue']} overdue, {stats['blocked']} blocked")
    else:
        lines.append("- No task rows.")
    critical = result["critical_issues"]
    lines += ["", "Critical issues:"]
    if critical:
        lines.extend(f"- Row {f['row']} — {f['task'] or 'Unnamed task'} ({f['responsible']}): {f['message']}"
                     for f in critical)
    else:
        lines.append("- None.")
    lines += ["", "Recommended next actions:"]
    if result["next_actions"]:
        lines.extend(f"- Row {a['row']} [{a['severity']}] {a['task'] or 'Unnamed task'} — "
                     f"Owner: {a['responsible']}. {a['recommendation']}" for a in result["next_actions"])
    else:
        lines.append("- No action required based on the supplied task data.")
    return "\n".join(lines)


def build_report(result):
    # Calculated counts and recommendations are always rule-based and auditable.
    return rule_based_report(result), "rule-based"
