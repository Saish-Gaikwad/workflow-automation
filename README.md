# Workflow Automation Agent

A Flask app for validating task trackers from CSV, Excel, or a publicly viewable Google Sheet. It calculates task health and issue counts deterministically, creates follow-up email drafts for overdue/critical work, and requires a token-backed human approval before sending any email.

## What it detects

- Missing task names, assignees, or deadlines; invalid dates, statuses, priorities, progress, and hour values.
- Overdue Pending/In Progress tasks, due-soon tasks, blocked work, progress outside 0–100%, and completed tasks below 100%.
- Pending tasks with completion dates, start dates after deadlines, actual hours at least 150% of estimates, and genuine duplicate records.
- Duplicate matching uses Task ID when supplied. Without an ID, a duplicate requires the same task, assignee, project, and at least one matching planning date. Matching task names alone are not duplicates.

Dates without a year use the year selected in “Check deadlines as of”. ISO dates (`YYYY-MM-DD`) are parsed without locale ambiguity. Spreadsheet row references point back to physical rows.

## Run locally

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python app.py
```

Open <http://localhost:8000>. Upload CSV/XLSX, paste a public Google Sheets URL, or click **Try sample data**. The sample button uses the 50-row regression fixture with a fixed as-of date of `2026-12-07`.

For the test suite, install `requirements-dev.txt` and run `pytest -q`.

## Workflow and automation

1. The reader validates the file/link, caps input at 5 MB and 20,000 nonblank rows, preserves source row numbers, and normalizes values.
2. The analyzer generates findings, severity, ownership, and recommendations from explicit rules. Dashboard counts, report counts, and the issue table all use the same result object.
3. The app records the run, every issue, task status changes between analyses of the same source, and generated actions in SQLite.
4. Overdue and Critical issues create email follow-up drafts. Missing assignee emails are marked `needs_recipient`.
5. Email is sent only after an authorized human enters the approval token, supplies their name, and confirms the action. Rejections, SMTP failures, and successful sends are written to execution history.

The app does not write changes back to the source spreadsheet. Status changes are tracked between uploaded snapshots. Re-analyze the same named file or Google Sheet to record a status transition.

## Notification setup

Set these values in `.env` for local use or in the deployment host's secret settings:

```dotenv
WORKFLOW_ADMIN_TOKEN=use-a-long-random-secret
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=your-smtp-user
SMTP_PASSWORD=your-smtp-password
SMTP_FROM=workflow@example.com
SMTP_STARTTLS=true
```

The spreadsheet must include an `Employee Email` or `Assignee Email` column for delivery. Without SMTP settings, reminders are still generated and logged, but sending stays locked. The app never sends email automatically.

`WORKFLOW_DB_PATH` defaults to `instance/workflow_history.sqlite3`. For Docker, mount a persistent volume at `/app/instance`. Render's default container filesystem is ephemeral; attach a persistent disk and set `WORKFLOW_DB_PATH` to a path on that disk if history must survive redeploys. Render disk availability may depend on the selected service plan.

## Deploy

- **Render:** create a Web Service from `render.yaml` and provide `WORKFLOW_ADMIN_TOKEN`. Add SMTP values only if email delivery is wanted. Configure persistent storage as described above for durable history.
- **Docker:** `docker build -t workflow-agent .` then `docker run -p 8000:8000 -v workflow-history:/app/instance workflow-agent`.
- **Railway/Heroku:** the included `Procfile` runs Gunicorn; configure `PORT`, secrets, and a persistent volume for the SQLite history file.

`/health` returns `{"status":"ok"}`. `.gitignore` and `.dockerignore` exclude secrets, local databases, and development artifacts.

## Sample validation data

`sample_data/tasks_50.csv` has exactly 50 task rows. `sample_data/tasks_50_expected.json` maps each deliberately inserted issue type to its expected physical CSV row. The regression test asserts exact issue-type/row matches, so unexpected findings are treated as false positives.

## Scope and limits

- Google Sheets must be shared as “Anyone with the link can view”; private OAuth-backed Sheets are not supported. Invalid links, non-CSV responses, inaccessible sheets, missing columns, malformed rows, and oversized downloads return clear errors.
- Follow-up drafts are generated when a tracker is analyzed. There is no background scheduler that polls Sheets continuously.
- This task-tracker project does not currently implement proposal approvals, points, or budget tracking.
- The app has no general user login. Protect a public deployment with the host's access-control layer; the admin token only protects history/notification access and approval endpoints.
