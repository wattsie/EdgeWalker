"""Exercise setup evidence handling through the offline field kit."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]


class SetupExport(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / "run"
        self.run.mkdir()
        (self.run / "session.json").write_text(json.dumps({
            "mode": "tcp", "status": "failed", "sessions": 0, "settings": {"return": {}},
        }))
        self.failure = {
            "attempt": 1, "attempt_id": "1a" * 16, "client_attempt_id": "f0" * 16,
            "status": "setup_failure", "session": None, "stage": "tcp_connect", "cause": "timeout",
            "retryable": True, "at_ms": 5500, "elapsed_ms": 4900,
        }

    def review(self):
        # Zero receiver windows is expected. The review ZIP must still exist.
        cp = subprocess.run(["sh", ROOT / "validation/field.sh", "review", self.run],
                            capture_output=True, text=True, timeout=5)
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        path, = self.root.glob("field-review-*.zip")
        with zipfile.ZipFile(path) as z:
            return {m: z.read(m) for m in z.namelist()}

    def test_share_only_safe_fields_and_preserve_successive_outcomes(self):
        ready = dict(self.failure, attempt=2, at_ms=5700, elapsed_ms=100,
                     stage="ready", cause="ready", retryable=False, status="ready", session=1)
        source = (dict(self.failure, peer="private.example.test", extra={"secret": "private"}), ready)
        (self.run / "setup-attempts.jsonl").write_text("".join(json.dumps(x) + "\n" for x in source))
        files = self.review()
        self.assertEqual([json.loads(r) for r in files["setup-attempts.jsonl"].splitlines()],
                         [self.failure, ready])
        for data in files.values():
            self.assertNotIn(b"private", data)

    def test_reject_malformed_and_partial_records_preserving_valid_prefix(self):
        source = [self.failure, dict(self.failure, cause="a free text error"),
                  dict(self.failure, attempt_id="private"), dict(self.failure, attempt=True),
                  dict(self.failure, stage="startup", cause="refused")]
        (self.run / "setup-attempts.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in source) + '{"unfinished"')
        files = self.review()
        self.assertEqual([json.loads(r) for r in files["setup-attempts.jsonl"].splitlines()], [self.failure])
        self.assertIn("Omitted 5 invalid setup attempt record(s).", json.loads(
            files["session-summary.json"])["evidence_notes"])

    def test_no_synthetic_attempts_for_earlier_records(self):
        files = self.review()
        self.assertNotIn("setup-attempts.jsonl", files)

    def test_os_error_is_optional_signed_int32_on_failure_only(self):
        valid = [self.failure, dict(self.failure, os_error=-(2**31)), dict(self.failure, os_error=2**31 - 1)]
        ready = dict(self.failure, stage="ready", cause="ready", status="ready", session=1, retryable=False)
        invalid = [dict(self.failure, os_error=value) for value in (True, "61", -2**31 - 1, 2**31)]
        invalid.append(dict(ready, os_error=61))
        (self.run / "setup-attempts.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in valid + invalid))
        files = self.review()
        self.assertEqual([json.loads(r) for r in files["setup-attempts.jsonl"].splitlines()], valid)
        self.assertIn("Omitted 5 invalid setup attempt record(s).", json.loads(
            files["session-summary.json"])["evidence_notes"])

    def test_legacy_and_outer_failures_preserve_limited_stage(self):
        a = dict(self.failure, stage="startup", cause="legacy_data_setup_timeout")
        b = dict(self.failure, attempt=2, stage="startup", cause="run_deadline", retryable=False)
        (self.run / "setup-attempts.jsonl").write_text(json.dumps(a) + "\n" + json.dumps(b) + "\n")
        files = self.review()
        self.assertEqual([json.loads(r)["stage"] for r in files["setup-attempts.jsonl"].splitlines()],
                         ["startup", "startup"])
