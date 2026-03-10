#!/usr/bin/env python3
"""
Site Uptime Monitor — checks HTTP status, response time, and basic content for
a list of sites. Logs results to a Google Sheet and prints a console summary.

Usage:
    python3 uptime_monitor.py

Environment variables (for GitHub Actions):
    SERVICE_ACCOUNT_JSON  — contents of the GCP service account key file (JSON string)

Local usage:
    Place service_account.json in the same directory as this script.

Setup:
    1. pip3 install requests gspread google-auth
    2. Share your Google Sheet with the service account email as Editor
    3. Create an "Uptime Log" tab in the spreadsheet (or let the script create it)
"""

import json
import logging
import os
import smtplib
import sys
import tempfile
import time
from datetime import datetime, timezone
from email.mime.text import MIMEText

import requests

log = logging.getLogger(__name__)

# ── Config ──────────────────────────────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Google Sheets
SPREADSHEET_ID = "1VdHk2IgK43x8ZmdI585KvPnvd1bl4fqEPXgTxmvXFeY"
TAB_NAME = "Uptime Log"

# Service account auth — file path (local) or JSON string (CI)
SERVICE_ACCOUNT_PATH = os.path.join(SCRIPT_DIR, "service_account.json")
SERVICE_ACCOUNT_JSON_ENV = os.environ.get("SERVICE_ACCOUNT_JSON", "")

# Alert email
ALERT_EMAIL = "amy@cassastrategy.com"
SMTP_USER = os.environ.get("SMTP_USER", "amy.cass@gmail.com")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "qfqk mqac kvgl ytpu")

# Thresholds
SLOW_RESPONSE_THRESHOLD_SECONDS = 10
REQUEST_TIMEOUT_SECONDS = 30

# ── Sites to Monitor ────────────────────────────────────────────────────────────
# Each entry: url, expected_content (substring that should appear in the HTML body)
SITES = [
    {
        "url": "https://swickwines.com",
        "expected_content": "Swick",
    },
    {
        "url": "https://benetpkcourse.com",
        "expected_content": "Benet",
    },
    {
        "url": "https://thesoftballgroup.com",
        "expected_content": "Softball",
    },
]

# ── Auth ────────────────────────────────────────────────────────────────────────

def get_gspread_client():
    """Build a gspread client using service account credentials.

    Supports two auth modes:
      1. SERVICE_ACCOUNT_JSON env var (GitHub Actions) — JSON string written to a temp file
      2. service_account.json file on disk (local dev)
    """
    import gspread
    from google.oauth2 import service_account

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    if SERVICE_ACCOUNT_JSON_ENV:
        # GitHub Actions: write the secret to a temp file for gspread
        sa_info = json.loads(SERVICE_ACCOUNT_JSON_ENV)
        creds = service_account.Credentials.from_service_account_info(sa_info, scopes=scopes)
    elif os.path.exists(SERVICE_ACCOUNT_PATH):
        creds = service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_PATH, scopes=scopes)
    else:
        log.error(
            "No service account credentials found. "
            "Set SERVICE_ACCOUNT_JSON env var or place service_account.json in the script directory."
        )
        return None

    return gspread.authorize(creds)


# ── Site Check ──────────────────────────────────────────────────────────────────

def check_site(url: str, expected_content: str = "") -> dict:
    """Perform an HTTP GET and return check results.

    Returns a dict with:
        url, status_code, response_time_ms, status (UP/DOWN/SLOW), error, content_ok
    """
    result = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "url": url,
        "status_code": 0,
        "response_time_ms": 0,
        "status": "DOWN",
        "error": "",
        "content_ok": "",
    }

    try:
        start = time.monotonic()
        resp = requests.get(
            url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers={"User-Agent": "CassaUptimeMonitor/1.0"},
            allow_redirects=True,
        )
        elapsed_ms = round((time.monotonic() - start) * 1000)

        result["status_code"] = resp.status_code
        result["response_time_ms"] = elapsed_ms

        if resp.status_code != 200:
            result["status"] = "DOWN"
            result["error"] = f"HTTP {resp.status_code}"
        elif elapsed_ms > SLOW_RESPONSE_THRESHOLD_SECONDS * 1000:
            result["status"] = "SLOW"
        else:
            result["status"] = "UP"

        # Content check
        if expected_content:
            if expected_content.lower() in resp.text.lower():
                result["content_ok"] = "PASS"
            else:
                result["content_ok"] = "FAIL"
                if result["status"] == "UP":
                    result["status"] = "DOWN"
                    result["error"] = f"Expected content '{expected_content}' not found"

    except requests.exceptions.Timeout:
        result["status"] = "DOWN"
        result["error"] = "Connection timed out"
    except requests.exceptions.ConnectionError as e:
        result["status"] = "DOWN"
        result["error"] = f"Connection error: {e}"
    except requests.exceptions.RequestException as e:
        result["status"] = "DOWN"
        result["error"] = f"Request error: {e}"

    return result


# ── Google Sheets Logging ────────────────────────────────────────────────────────

def log_to_sheet(results: list[dict]):
    """Append check results as new rows in the Google Sheet 'Uptime Log' tab."""
    client = get_gspread_client()
    if not client:
        log.error("Could not authenticate with Google Sheets — skipping logging")
        return

    try:
        spreadsheet = client.open_by_key(SPREADSHEET_ID)
    except Exception as e:
        log.error(f"Could not open spreadsheet {SPREADSHEET_ID}: {e}")
        return

    # Get or create the tab
    try:
        worksheet = spreadsheet.worksheet(TAB_NAME)
    except Exception:
        worksheet = spreadsheet.add_worksheet(title=TAB_NAME, rows=1000, cols=10)
        # Write header row
        headers = ["Timestamp", "URL", "Status Code", "Response Time (ms)", "Status", "Error", "Content Check"]
        worksheet.append_row(headers, value_input_option="RAW")
        log.info(f"Created '{TAB_NAME}' tab with headers")

    # Check if header row exists (in case tab was created externally)
    existing = worksheet.get_all_values()
    if not existing:
        headers = ["Timestamp", "URL", "Status Code", "Response Time (ms)", "Status", "Error", "Content Check"]
        worksheet.append_row(headers, value_input_option="RAW")

    # Append result rows
    rows_to_append = []
    for r in results:
        rows_to_append.append([
            r["timestamp"],
            r["url"],
            r["status_code"],
            r["response_time_ms"],
            r["status"],
            r["error"],
            r["content_ok"],
        ])

    if rows_to_append:
        worksheet.append_rows(rows_to_append, value_input_option="RAW")
        log.info(f"Appended {len(rows_to_append)} rows to '{TAB_NAME}'")


# ── Email Alerts ─────────────────────────────────────────────────────────────────

def send_alert_email(failures: list[dict]):
    """Send an email alert for any sites that are DOWN or SLOW.

    Requires SMTP_USER and SMTP_PASSWORD environment variables.
    Uses Gmail SMTP (smtp.gmail.com:587) with a Gmail App Password.

    TODO: To enable email alerts:
      1. Go to https://myaccount.google.com/apppasswords
      2. Generate an App Password for "Mail"
      3. Set SMTP_USER and SMTP_PASSWORD as GitHub Actions secrets
    """
    if not SMTP_USER or not SMTP_PASSWORD:
        log.warning("Email alerting not configured (SMTP_USER / SMTP_PASSWORD not set)")
        return

    subject = f"[UPTIME ALERT] {len(failures)} site(s) need attention"

    body_lines = ["The following sites have issues:\n"]
    for f in failures:
        body_lines.append(f"  {f['url']}")
        body_lines.append(f"    Status: {f['status']}")
        body_lines.append(f"    Status Code: {f['status_code']}")
        body_lines.append(f"    Response Time: {f['response_time_ms']} ms")
        if f["error"]:
            body_lines.append(f"    Error: {f['error']}")
        if f["content_ok"] == "FAIL":
            body_lines.append(f"    Content Check: FAILED")
        body_lines.append("")

    body_lines.append(f"Checked at: {failures[0]['timestamp']}")
    body = "\n".join(body_lines)

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ALERT_EMAIL

    try:
        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_USER, [ALERT_EMAIL], msg.as_string())
        log.info(f"Alert email sent to {ALERT_EMAIL}")
    except Exception as e:
        log.error(f"Failed to send alert email: {e}")


# ── Main ─────────────────────────────────────────────────────────────────────────

def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    log.info("=== Uptime Monitor Starting ===")

    results = []
    for site in SITES:
        result = check_site(site["url"], site.get("expected_content", ""))
        results.append(result)

    # Console summary
    print("\n" + "=" * 80)
    print(f"  UPTIME CHECK — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
    print("=" * 80)

    all_ok = True
    for r in results:
        icon = "OK" if r["status"] == "UP" else "!!"
        line = f"  [{icon}] {r['url']:40s}  {r['status']:5s}  {r['response_time_ms']:>6d} ms  HTTP {r['status_code']}"
        if r["error"]:
            line += f"  — {r['error']}"
        if r["content_ok"] == "FAIL":
            line += "  — content check FAILED"
        print(line)
        if r["status"] != "UP":
            all_ok = False

    print("=" * 80 + "\n")

    # Log to Google Sheets
    try:
        log_to_sheet(results)
    except Exception as e:
        log.error(f"Failed to log to Google Sheets: {e}")

    # Send alerts for failures
    failures = [r for r in results if r["status"] != "UP"]
    if failures:
        log.warning(f"{len(failures)} site(s) are DOWN or SLOW")
        try:
            send_alert_email(failures)
        except Exception as e:
            log.error(f"Failed to send alert email: {e}")

    # Exit with non-zero code if any site is down (useful for CI)
    if not all_ok:
        log.error("One or more sites failed uptime check")
        sys.exit(1)

    log.info("=== All sites UP ===")


if __name__ == "__main__":
    main()
