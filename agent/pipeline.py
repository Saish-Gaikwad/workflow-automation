"""Agent orchestration: read -> analyze -> report, with error handling at every step."""
from datetime import date, datetime

from .analyzer import analyze
from .reader import SpreadsheetError, read_bytes, read_google_sheet
from .reporter import build_report


def parse_as_of(value):
    if not value:
        return date.today()
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise SpreadsheetError("as_of must be in YYYY-MM-DD format.") from exc


def run_agent(*, filename=None, data=None, sheet_url=None, as_of=None):
    if sheet_url:
        columns, records = read_google_sheet(sheet_url)
    elif data is not None:
        columns, records = read_bytes(filename, data)
    else:
        raise SpreadsheetError("Upload a file or paste a Google Sheets link.")
    result = analyze(columns, records, as_of=parse_as_of(as_of))
    result["report"], result["report_engine"] = build_report(result)
    return result
