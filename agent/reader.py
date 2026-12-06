"""Tool 1: read spreadsheet data from an uploaded file or a Google Sheets link."""
import io
import math
import re

import pandas as pd
import requests

MISSING = {"", "nan", "none", "nat", "null", "n/a", "na", "-"}
ALLOWED_EXT = (".csv", ".xlsx")
MAX_ROWS = 20000
MAX_SHEET_BYTES = 5 * 1024 * 1024


class SpreadsheetError(ValueError):
    """Raised for any user-fixable input problem."""


def _clean(value):
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    s = str(value).strip()
    return None if s.lower() in MISSING else s


def _to_records(df):
    df = df.dropna(how="all")
    if df.empty:
        raise SpreadsheetError("The spreadsheet has no data rows.")
    if len(df) > MAX_ROWS:
        raise SpreadsheetError(f"Spreadsheet too large (max {MAX_ROWS} rows).")
    columns = [str(c).strip() for c in df.columns]
    records = []
    for idx, row in zip(df.index, df.itertuples(index=False)):
        rec = {col: _clean(val) for col, val in zip(columns, row)}
        if all(v is None for v in rec.values()):
            continue
        # Preserve the physical spreadsheet row after blank rows are discarded.
        rec["__source_row__"] = int(idx) + 2
        records.append(rec)
    return columns, records


def read_bytes(filename, data):
    name = (filename or "").lower()
    if not name.endswith(ALLOWED_EXT):
        raise SpreadsheetError("Unsupported file type. Upload a .csv or .xlsx file.")
    try:
        if name.endswith(".csv"):
            try:
                df = pd.read_csv(io.BytesIO(data), dtype=str, encoding="utf-8-sig", skip_blank_lines=False)
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(data), dtype=str, encoding="latin-1", skip_blank_lines=False)
        else:
            df = pd.read_excel(io.BytesIO(data), dtype=str, engine="openpyxl")
    except SpreadsheetError:
        raise
    except Exception as exc:  # corrupt / empty file
        raise SpreadsheetError(f"Could not read the file: {exc}") from exc
    return _to_records(df)


def read_google_sheet(url):
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", url or "")
    if not m:
        raise SpreadsheetError("That does not look like a Google Sheets link.")
    gid = re.search(r"[#&?]gid=(\d+)", url)
    export = f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv"
    if gid:
        export += f"&gid={gid.group(1)}"
    try:
        resp = requests.get(export, timeout=20, stream=True)
    except requests.RequestException as exc:
        raise SpreadsheetError(f"Could not reach Google Sheets: {exc}") from exc
    try:
        media_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        accepted_types = {"text/csv", "application/csv", "application/vnd.ms-excel", "application/octet-stream"}
        if resp.status_code != 200 or media_type not in accepted_types:
            raise SpreadsheetError(
                "Could not read the sheet. Set sharing to 'Anyone with the link can view'."
            )
        content_length = resp.headers.get("Content-Length")
        if content_length:
            try:
                length = int(content_length)
            except ValueError:
                length = None
            if length is not None and length > MAX_SHEET_BYTES:
                raise SpreadsheetError("Google Sheet is too large (max 5 MB).")
        content = bytearray()
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            if len(content) + len(chunk) > MAX_SHEET_BYTES:
                raise SpreadsheetError("Google Sheet is too large (max 5 MB).")
            content.extend(chunk)
        return read_bytes("sheet.csv", bytes(content))
    except requests.RequestException as exc:
        raise SpreadsheetError(f"Could not download the Google Sheet: {exc}") from exc
    finally:
        resp.close()
