"""2027 profile maintenance. Manual dispatch always previews without writing."""
import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import http.client
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

IST = timezone(timedelta(hours=5, minutes=30), "IST")
USER = "sangamsingh18"
REPO = f"{USER}/{USER}"
ROOT = f"/repos/{REPO}"
TARGET = 5
COUNT = "Today's contributions (GitHub calendar)"
LINE = re.compile(rb"(?m)^Automated profile maintenance: \d{4}-\d{2}-\d{2}(?=\r?$)")
NETWORK = (URLError, TimeoutError, ConnectionError, http.client.HTTPException)


class Failure(Exception):
    """Safe to include in a public log. Never include HTTP/SMTP bodies."""


class Refresh(Failure):
    """Resolve a conflicting or uncertain write against a new snapshot."""


def now():
    return datetime.now(IST)


def eligible(t):
    local = t.astimezone(IST)
    return local.year == 2027 and local.hour >= 21


def edit(raw, day):
    raw.decode("utf-8")
    marker = f"Automated profile maintenance: {day}".encode()
    found = list(LINE.finditer(raw))
    if raw.count(b"Automated profile maintenance:") != len(found) or len(found) > 1:
        raise Failure("Ambiguous maintenance lines. README left untouched.")
    if found:
        match = found[0]
        if match.group() > marker:
            raise Failure("A later maintenance date already exists.")
        return raw[:match.start()] + marker + raw[match.end():]
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    # A blank separator keeps the footer out of the final Markdown paragraph.
    separator = b"" if not raw or raw.endswith(newline * 2) else (
        newline if raw.endswith(newline) else newline * 2)
    return raw + separator + marker + newline


def pause(seconds, reason):
    if seconds > 120:
        raise Failure(f"{reason}. Retry window exceeds 120 seconds.")
    print(f"{reason}. Retrying in {seconds}s", flush=True)
    time.sleep(seconds)


def api(path, data=None, *, method="GET", eventual=False):
    req = Request("https://api.github.com" + path,
                  data=json.dumps(data).encode() if data is not None else None,
                  headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                           "Accept": "application/vnd.github+json",
                           "Content-Type": "application/json",
                           "User-Agent": "daily-profile-maintenance"}, method=method)
    for attempt in range(4):
        delay = 2 ** (attempt + 1)
        try:
            with urlopen(req, timeout=20) as response:
                body = json.load(response)
            if path != "/graphql" or not body.get("errors"):
                return body
            if not any(e.get("type") == "RATE_LIMITED" for e in body["errors"]):
                raise Failure("GitHub contribution query denied or incomplete")
            reason, delay = "GraphQL rate limit", 60
        except HTTPError as exc:
            reason = f"GitHub {method} HTTP {exc.code}"
            if exc.code in (403, 429):
                h = exc.headers
                if h.get("Retry-After"):
                    delay = max(1, int(h["Retry-After"]))
                elif h.get("X-RateLimit-Remaining") == "0":
                    delay = max(1, int(h.get("X-RateLimit-Reset", 0)) - int(time.time()) + 2)
                elif exc.code == 429 or b"rate limit" in exc.read().lower():
                    delay = 60
                else:
                    raise Failure(reason) from None
            elif exc.code not in (408, 409, 500, 502, 503, 504) and not (
                    eventual and exc.code == 404):
                raise Failure(reason) from None
        except NETWORK + (json.JSONDecodeError,) as exc:
            reason = f"GitHub {method} {type(exc).__name__}"
        if method == "PUT":
            pause(delay, reason)
            raise Refresh(reason)
        if attempt == 3:
            raise Failure(reason)
        pause(delay, reason)


def count(day):
    query = """query($login:String!, $start:DateTime!, $end:DateTime!) {
      user(login:$login) { contributionsCollection(from:$start, to:$end) {
        contributionCalendar { weeks { contributionDays { date contributionCount } } }
      } }
    }"""
    variables = {"login": USER, "start": f"{day}T00:00:00+05:30",
                 "end": f"{day}T23:59:59+05:30"}
    try:
        data = api("/graphql", {"query": query, "variables": variables}, method="POST")
        weeks = data["data"]["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
        return str(next(d["contributionCount"] for w in weeks
                        for d in w["contributionDays"] if d["date"] == day))
    except (Failure, TypeError, KeyError, StopIteration) as exc:
        return "Unavailable (" + safe(exc) + ")"


def safe(exc):
    return str(exc) if isinstance(exc, Failure) else type(exc).__name__


def readme(ref, eventual=False):
    doc = api(ROOT + "/contents/README.md?" + urlencode({"ref": ref}), eventual=eventual)
    if doc["type"] != "file" or doc["encoding"] != "base64" or not doc["size"]:
        raise Failure("Unexpected or empty README")
    raw = base64.b64decode(doc["content"])
    if len(raw) != doc["size"]:
        raise Failure("Incomplete README response")
    return doc["sha"], raw


def previous(head, message):
    # Scan the complete path history pinned to the snapshot. No search index lag.
    page = 1
    while True:
        args = urlencode(dict(sha=head, path="README.md", per_page=100, page=page))
        rows = api(ROOT + "/commits?" + args)
        for row in rows:
            if row["commit"]["message"].split("\n")[0] == message:
                return row["sha"]
        if len(rows) < 100:
            return None
        page += 1


def verify(sha, message, expected, report):
    report["Commit URL"] = f"https://github.com/{REPO}/commit/{sha}"
    doc = api(ROOT + "/commits/" + sha, eventual=True)
    if doc["sha"] != sha or doc["commit"]["message"].split("\n")[0] != message:
        raise Failure("Commit verification failed")
    if [f["filename"] for f in doc["files"]] != ["README.md"]:
        raise Failure("Unexpected changed files")
    if readme(sha, eventual=True)[1] != expected:
        raise Failure("Committed README does not match the expected bytes")
    report["Commit"] += " (verified on GitHub)"
    if (doc.get("author") or {}).get("login") != USER:
        report["Contribution verification"] = "GitHub author link unconfirmed"
        raise Failure("Expected GitHub author was not returned")
    report["Contribution verification"] = (
        f"GitHub links the commit to @{USER}. Calendar inclusion of this SHA is unconfirmed.")


def maintain(day, preview, report):
    message = f"docs: automated profile maintenance {day}"
    branch = api(ROOT)["default_branch"]
    if branch != os.environ["DEFAULT_BRANCH"]:
        raise Failure("Default branch changed during run")
    author = os.environ.get("PROFILE_AUTHOR_EMAIL", "")
    if not author or "@" not in author:
        raise Failure("Missing PROFILE_AUTHOR_EMAIL")
    for attempt in range(4):
        head = api(ROOT + "/branches/" + quote(branch, safe=""))["commit"]["sha"]
        blob, raw = readme(head)
        updated = edit(raw, day)
        prior = previous(head, message)
        if prior:
            report.update(README="Already current" if raw == updated else "Line changed since commit",
                          Commit="Existing commit found, skipped write")
            # Verify the original bytes independently of later unrelated edits.
            original = readme(prior + "^")[1]
            verify(prior, message, edit(original, day), report)
            if raw != updated:
                raise Failure("Today's line was removed or changed. Duplicate commit prevented.")
            return
        if raw == updated:
            report.update(README="Date already present", Commit="Skipped to prevent a duplicate")
            raise Failure("Date present without matching maintenance commit")
        if preview:
            report.update(README="Preview validated, unchanged", Commit="Dry run, no push")
            return
        t = now()
        if not eligible(t) or t.date().isoformat() != day:
            raise Failure("Outside the scheduled IST date, write blocked")
        payload = {"branch": branch, "message": message, "sha": blob,
                   "content": base64.b64encode(updated).decode(),
                   "author": {"name": USER, "email": author, "date": t.isoformat(timespec="seconds")}}
        report.update(README="Update requested", Commit="Awaiting GitHub confirmation")
        try:
            result = api(ROOT + "/contents/README.md", payload, method="PUT")
        except Refresh:
            if attempt == 3:
                raise
            continue
        report.update(README="Updated", Commit="Pushed to " + branch)
        verify(result["commit"]["sha"], message, updated, report)
        return


def send(day, body):
    address = os.environ.get("GMAIL_ADDRESS")
    password = "".join(os.environ.get("GMAIL_APP_PASSWORD", "").split())
    if not address or not password:
        raise Failure("Missing GMAIL_ADDRESS or GMAIL_APP_PASSWORD")
    msg = EmailMessage()
    msg["From"] = msg["To"] = address
    msg["Subject"] = f"GitHub Daily Contribution Report — {day}"
    msg.set_content(body)
    for attempt in range(4):
        try:
            smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=25,
                                    context=ssl.create_default_context())
            try:
                smtp.login(address, password)
                smtp.send_message(msg)
                return
            finally:
                smtp.close()
        except smtplib.SMTPResponseException as exc:
            if exc.smtp_code >= 500:
                raise Failure(f"Gmail SMTP rejected request ({exc.smtp_code})") from None
        except smtplib.SMTPRecipientsRefused as exc:
            if any(code >= 500 for code, _ in exc.recipients.values()):
                raise Failure("Gmail rejected recipient") from None
        except OSError:
            pass
        if attempt < 3:
            pause(5 * 2**attempt, "Temporary SMTP failure")
    raise Failure("Gmail delivery failed after four attempts")


def progress(value):
    if not value.isdecimal():
        return f"Goal {TARGET}. Remaining count unknown."
    remaining = max(0, TARGET - int(value))
    return (f"Goal {TARGET} reached" if not remaining else
            f"{remaining} remaining to reach {TARGET} at last check. Calendar updates may lag.")


def main():
    start = now()
    event = os.environ["GITHUB_EVENT_NAME"]
    preview = event == "workflow_dispatch"
    if os.environ["GITHUB_REPOSITORY"] != REPO or event not in ("schedule", "workflow_dispatch"):
        raise Failure("Invalid execution context")
    if not preview and not eligible(start):
        print("Outside the 2027 schedule. No write or email.")
        return 0
    day = start.date().isoformat()
    report = {"Mode": "Manual test" if preview else "Scheduled maintenance",
              "Execution (IST)": start.isoformat(timespec="seconds"),
              COUNT: "Unavailable", "Daily target": "Pending",
              "README": "Unchanged", "Commit": "No write attempted",
              "Commit URL": "N/A", "Contribution verification": "No maintenance commit verified",
              "Status": "SUCCESS", "Error": "None"}
    try:
        if not preview and int(os.environ.get("GITHUB_RUN_ATTEMPT", 1)) > 1:
            run = api(ROOT + "/actions/runs/" + os.environ["GITHUB_RUN_ID"])
            if datetime.fromisoformat(run["created_at"]).astimezone(IST).date() != start.date():
                print("Ignoring a rerun from another day.")
                return 0
        report[COUNT] = count(day)
        maintain(day, preview, report)
        if not preview:
            report[COUNT] = count(day)
    except Exception as exc:
        report.update(Status="FAILURE", Error=safe(exc))
    report["Daily target"] = progress(report[COUNT])
    body = "\n".join(f"{k}: {v}" for k, v in report.items())
    print(body, flush=True)
    failed = report["Status"] != "SUCCESS"
    try:
        send(day, body)
        delivery = "Gmail accepted the report."
        print(delivery)
    except Exception as exc:
        delivery = "Email delivery failed - " + safe(exc)
        print("::error::" + delivery)
        failed = True
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write("### Daily profile report\n\n" + body.replace("\n", "  \n") + "\n\n" + delivery + "\n")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
