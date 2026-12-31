"""Run from the repository root with python -m unittest discover -s tests."""
import io
import os
import smtplib
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import daily_contribution as d


DAY = "2027-01-01"
CLOCK = datetime(2027, 1, 1, 15, 30, tzinfo=timezone.utc).astimezone(d.IST)
RAW = b"# Profile\n\n[link](https://example.org)\n"
MSG = "docs: automated profile maintenance " + DAY


class Tests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, DEFAULT_BRANCH="main", PROFILE_AUTHOR_EMAIL="a@example.org",
                         GITHUB_REPOSITORY=d.REPO, GITHUB_EVENT_NAME="schedule", GH_TOKEN="test",
                         GMAIL_ADDRESS="a@example.org", GMAIL_APP_PASSWORD="dummy", GITHUB_RUN_ATTEMPT="1",
                         GITHUB_STEP_SUMMARY="")
        env.start()
        self.addCleanup(env.stop)
        self.enterContext(patch.object(d, "now", return_value=CLOCK))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_daily_goal(self):
        self.assertIn("5 remaining", d.progress("0"))
        self.assertIn("1 remaining", d.progress("4"))
        self.assertIn("reached", d.progress("5"))
        self.assertIn("reached", d.progress("7"))
        self.assertIn("unknown", d.progress("Unavailable"))

    def test_year(self):
        self.assertFalse(d.eligible(CLOCK - timedelta(seconds=1)))
        self.assertFalse(d.eligible(CLOCK - timedelta(days=1)))
        self.assertFalse(d.eligible(CLOCK + timedelta(days=365)))
        self.assertFalse(d.eligible(CLOCK + timedelta(days=364, hours=3)))
        raw = RAW
        for i in range(365):
            t = CLOCK + timedelta(days=i)
            self.assertTrue(d.eligible(t.astimezone(timezone.utc)))
            day = str(t.date())
            raw = d.edit(raw, day)
            self.assertEqual(raw, RAW + f"\nAutomated profile maintenance: {day}\n".encode())
            self.assertEqual(d.edit(raw, day), raw)

    def test_preserve_bytes(self):
        raw = b"\xef\xbb\xbf# x  \r\nAutomated profile maintenance: 2026-12-31\r\n![a](b)  "
        self.assertEqual(d.edit(raw, DAY), raw.replace(b"2026-12-31", DAY.encode()))
        self.assertTrue(d.edit(b"x", DAY).startswith(b"x\n\n"))
        with self.assertRaises(d.Failure):
            d.edit(raw + b"\r\n" + raw, DAY)
        with self.assertRaises(d.Failure):
            d.edit(b"Automated profile maintenance: ???", DAY)

    def test_history_pagination(self):
        with patch.object(d, "api", side_effect=[
            [{"commit": {"message": "other"}}] * 100,
            [{"commit": {"message": MSG}, "sha": "abc"}]
        ]):
            self.assertEqual(d.previous("head", MSG), "abc")

    def simulate(self, mode, report):
        self.writes = []
        updated = d.edit(RAW, DAY)
        committed = mode == "removed"

        def fake(path, data=None, method="GET", **kw):
            nonlocal committed
            if path == d.ROOT:
                return {"default_branch": "main"}
            if "/branches/" in path:
                return {"commit": {"sha": "head"}}
            if "/commits?" in path:
                return [{"commit": {"message": MSG}, "sha": "abc"}] if committed else []
            if "/commits/abc" in path:
                return {"author": {"login": "other" if mode == "wrong" else d.USER},
                        "commit": {"message": MSG}, "files": [{"filename": "README.md"}], "sha": "abc"}
            if method == "PUT":
                self.assertEqual(data["sha"], "blob")
                self.assertEqual(data["message"], MSG)
                self.assertEqual(d.base64.b64decode(data["content"]), updated)
                self.writes.append(data)
                committed = True
                if mode == "lost":
                    raise d.Refresh("network")
                return {"commit": {"sha": "abc"}}
            self.assertIn("/contents/README.md?", path)
            raw = updated if path.endswith("=abc") or (
                path.endswith("=head") and committed and mode != "removed") else RAW
            return {"type": "file", "encoding": "base64", "sha": "blob", "size": len(raw),
                    "content": d.base64.b64encode(raw)}
        with patch.object(d, "api", side_effect=fake):
            d.maintain_one(DAY, mode == "manual", report, "main", "a@example.org")

    def test_snapshot_freezes_and_preserves(self):
        raw = b"Title\r\n\r\n[link](a)\r\n"
        for metric in d.METRICS:
            saved = d.snapshot(raw, DAY, metric, 2)
            self.assertTrue(saved.startswith(raw))
            self.assertEqual(d.snapshot(saved, DAY, metric, 3), saved)
            tomorrow = d.snapshot(saved, "2027-01-02", metric, 3)
            self.assertEqual(tomorrow, raw + saved[len(raw):].replace(b"2027-01-01 | 2", b"2027-01-02 | 3"))
            with self.assertRaises(d.Failure):
                d.snapshot(saved + saved, DAY, metric, 3)
            raw = saved
        self.assertEqual(raw.count(b"<!-- Automated GitHub"), 4)

    def test_five_even_when_above_target(self):
        with patch.object(d, "api", return_value={"default_branch": "main"}), \
                patch.object(d, "public_metrics", return_value=dict.fromkeys(d.METRICS, 1)), \
                patch.object(d, "maintain_one") as one:
            def record(day, preview, report, branch, author, metric, value):
                report.update(Commit="OK", README="Updated")
                report["Commit URL"] = "https://example.org/" + str(metric)
            one.side_effect = record
            report = {d.COUNT: "15"}
            d.maintain(DAY, False, report)
            self.assertEqual(one.call_count, 5)
            self.assertEqual(len(set(report["Commit URL"].splitlines())), 5)
            self.assertIn("5/5 verified", report["Commit"])

    def test_write_and_lost_reply(self):
        for mode in ("normal", "lost"):
            report = {}
            self.simulate(mode, report)
            self.assertEqual(len(self.writes), 1)
            self.assertIn("verified on GitHub", report["Commit"])
            self.assertIn("unconfirmed", report["Contribution verification"])

    def test_removed_line_never_recommits(self):
        with self.assertRaisesRegex(d.Failure, "Duplicate"):
            self.simulate("removed", {})
        self.assertFalse(self.writes)

    def test_wrong_author(self):
        with self.assertRaisesRegex(d.Failure, "author"):
            self.simulate("wrong", {})

    def test_manual(self):
        self.simulate("manual", {})
        self.assertFalse(self.writes)

    def test_rate_limit(self):
        exc = HTTPError("url", 429, "", {"Retry-After": "7"}, None)
        with patch.object(d, "urlopen", side_effect=[exc, io.BytesIO(b"{}")]), \
                patch.object(d.time, "sleep") as sleep:
            self.assertEqual(d.api("/test"), {})
            sleep.assert_called_once_with(7)

    def test_conflict_requires_a_new_snapshot(self):
        exc = HTTPError("url", 409, "", {}, None)
        with patch.object(d, "urlopen", side_effect=exc) as http, patch.object(d.time, "sleep"):
            with self.assertRaises(d.Refresh):
                d.api("/test", {}, method="PUT")
            self.assertEqual(http.call_count, 1)

    def test_temporary_network_failure(self):
        with patch.object(d, "urlopen", side_effect=[TimeoutError(), io.BytesIO(b"{}")]), \
                patch.object(d.time, "sleep") as sleep:
            self.assertEqual(d.api("/test"), {})
            sleep.assert_called_once_with(2)

    def test_smtp(self):
        with patch.object(d.smtplib, "SMTP_SSL") as factory, patch.object(d.time, "sleep"):
            conn = factory.return_value
            conn.login.side_effect = [smtplib.SMTPResponseException(421, b"temp"), None]
            d.send(DAY, "test")
            self.assertEqual(factory.call_count, 2)
            msg = conn.send_message.call_args.args[0]
            self.assertEqual(msg["Subject"], "GitHub Daily Contribution Report — " + DAY)
            conn.login.side_effect = smtplib.SMTPAuthenticationError(535, b"sensitive")
            with self.assertRaisesRegex(d.Failure, r"^Gmail SMTP rejected request \(535\)$"):
                d.send(DAY, "test")

    def test_failure_report(self):
        with patch.object(d, "count", return_value="0"), patch.object(d, "send") as send, \
                patch.object(d, "maintain", side_effect=d.Failure("conflict")):
            self.assertEqual(d.main(), 1)
            self.assertIn("Status: FAILURE", send.call_args.args[1])
            self.assertIn("Error: conflict", send.call_args.args[1])

    def test_end_guard(self):
        with patch.object(d, "now", return_value=CLOCK + timedelta(days=365)), \
                patch.object(d, "api") as api, patch.object(d, "send") as send:
            self.assertEqual(d.main(), 0)
            api.assert_not_called()
            send.assert_not_called()
