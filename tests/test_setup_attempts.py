"""Setup diagnostics at the operator/native boundary and through the launcher."""
import csv
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from operator_cli import Deadline, SetupAttempt, SetupFailure


class SetupAttemptTests(unittest.TestCase):
    def test_shared_id_survives_deadline_after_admission(self):
        attempt = SetupAttempt(2)
        gateway_id = "8" * 32
        proc = Mock()
        proc.read.side_effect = [
            dict(status="admitted", attempt_id=gateway_id, elapsed_ms=10),
            Deadline(),
        ]
        with self.assertRaises(SetupFailure) as caught:
            attempt.ready(proc, 4, 4)
        failure = caught.exception
        self.assertEqual((failure.cause, failure.retryable), ("run_deadline", False))
        rec = Mock()
        attempt.record(rec, 150, failure=failure)
        path, line = rec.append.call_args.args
        self.assertEqual(path, "setup-attempts.jsonl")
        row = json.loads(line)
        self.assertEqual(row["attempt"], 2)
        self.assertNotEqual(row["client_attempt_id"], row["attempt_id"])
        self.assertEqual(row["attempt_id"], gateway_id)
        self.assertIsNone(row["session"])

    def test_setup_timeout_retains_local_id_before_admission(self):
        attempt = SetupAttempt(1)
        proc = Mock()
        proc.read.side_effect = Deadline()
        with self.assertRaises(SetupFailure) as caught:
            attempt.ready(proc, 5, 10)
        self.assertEqual(attempt.attempt_id, attempt.client_id)
        self.assertEqual((caught.exception.stage, caught.exception.cause,
                          caught.exception.retryable), ("startup", "setup_timeout", True))

    def test_native_envelope_rejects_malformed_or_replaced_identifier(self):
        shared = "a" * 32
        original = dict(status="setup_failure", attempt_id=shared, elapsed_ms=5,
                        stage="tcp_connect", cause="timeout", retryable=True)
        admitted = dict(status="admitted", attempt_id=shared, elapsed_ms=4)
        for changes in ({"stage": []}, {"stage": "unrecognized"}, {"cause": "free text"},
                        {"elapsed_ms": True}, {"retryable": 1}, {"attempt_id": "b" * 32},
                        {"attempt_id": shared + "\n"}, {"elapsed_ms": 3}, {"os_error": True}):
            with self.subTest(changes=changes):
                attempt = SetupAttempt(1)
                proc = Mock()
                proc.read.side_effect = [admitted, dict(original, **changes)]
                with self.assertRaises(SetupFailure) as caught:
                    attempt.ready(proc, 10, 10)
                self.assertEqual(caught.exception.cause, "invalid_diagnostic")
                self.assertFalse(caught.exception.retryable)


# This native-process fixture only emits startup messages. It does not open sockets.
FIXTURE = """#!/usr/bin/env python3
import json, os, pathlib, sys, time
if '--version' in sys.argv:
    print('edgewalker 0.2.2')
    sys.exit()
attempt = os.environ['EDGEWALKER_ATTEMPT_ID']
root = pathlib.Path(os.environ['FIELD_FIXTURE_ROOT'])
scenario = os.environ['FIELD_FIXTURE_SCENARIO']
def send(status, **extra):
    print(json.dumps(dict(status=status, attempt_id=attempt, elapsed_ms=9,
                         diagnostic_detail='private-fixture-marker', **extra)), flush=True)
if scenario == 'fatal':
    send('setup_failure', stage='authentication', cause='authentication_failed', retryable=False)
elif scenario == 'outer' or scenario == 'interrupt':
    attempt = 'c' * 32
    send('admitted')
    (root / 'admitted').touch()
    time.sleep(10)
elif scenario == 'retry':
    if not (root / 'offline').exists():
        (root / 'offline').touch()
        send('setup_failure', stage='control_connect', cause='refused', retryable=True, os_error=111)
    else:
        attempt = 'd' * 32
        send('admitted')
        send('ready')
"""


class SetupLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "results"
        self.engine = self.root / "engine"
        self.engine.write_text(FIXTURE)
        self.engine.chmod(0o700)

    def launch(self, scenario, duration):
        proc = subprocess.Popen(
            [ROOT / "edgewalker", "run", "--mode", "udp", "--connect", "127.0.0.1:0",
             "--manual-resume", "--duration", str(duration), "--window-ms", "250",
             "--return-max", "500000", "--output", self.out],
            env=dict(os.environ, FIELD_FIXTURE_SCENARIO=scenario, FIELD_FIXTURE_ROOT=str(self.root),
                     EDGEWALKER_ENGINE=str(self.engine)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: self.cleanup_process(proc))
        return proc

    @staticmethod
    def cleanup_process(proc):
        if proc.poll() is None:
            proc.kill()
        proc.communicate()

    def receipts(self):
        text = (self.out / "setup-attempts.jsonl").read_text()
        self.assertNotIn("private-fixture-marker", text)
        return [json.loads(line) for line in text.splitlines()]

    def test_fatal_initial_authentication_is_recorded_once_without_retry(self):
        proc = self.launch("fatal", 15)
        _, err = proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("private-fixture-marker", err)
        row, = self.receipts()
        self.assertEqual((row["attempt"], row["session"], row["elapsed_ms"]), (1, None, 9))
        self.assertEqual((row["stage"], row["cause"], row["retryable"]),
                         ("authentication", "authentication_failed", False))
        self.assertRegex(row["client_attempt_id"], "^[0-9a-f]{32}$")
        self.assertEqual(row["attempt_id"], row["client_attempt_id"])
        manifest = json.loads((self.out / "session.json").read_text())
        self.assertEqual(manifest["sessions"], 0)
        self.assertEqual(manifest["termination_reason"], "setup_authentication_authentication_failed")
        self.assertIn("setup/authentication/authentication_failed", (self.out / "events.csv").read_text())

    def test_retry_allocates_new_id_and_post_ready_eof_is_a_session_gap(self):
        proc = self.launch("retry", 2)
        proc.communicate(timeout=6)
        self.assertNotEqual(proc.returncode, 0)  # No receiver windows in the fixture.
        first, second = self.receipts()
        self.assertNotEqual(first["client_attempt_id"], second["client_attempt_id"])
        self.assertEqual((first["status"], first["cause"], first["os_error"]), ("setup_failure", "refused", 111))
        self.assertEqual((second["attempt"], second["status"], second["session"]), (2, "ready", 1))
        with (self.out / "events.csv").open() as f:
            gaps = [r["detail"] for r in csv.DictReader(f) if r["event"] == "coverage_gap"]
        self.assertEqual(gaps[0], "setup/control_connect/refused")
        self.assertTrue(any(not g.startswith("setup/") for g in gaps[1:]))

    def test_run_deadline_preserves_admitted_id_without_incrementing_sessions(self):
        proc = self.launch("outer", 0.5)
        proc.communicate(timeout=4)
        row, = self.receipts()
        self.assertEqual((row["attempt_id"], row["cause"], row["session"]), ("c"*32, "run_deadline", None))
        self.assertEqual(json.loads((self.out / "session.json").read_text())["sessions"], 0)

    def test_interruption_during_setup_has_no_interrupted_window(self):
        proc = self.launch("interrupt", 12)
        until = time.monotonic() + 4
        while not (self.root / "admitted").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.02)
        proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=4)
        self.assertEqual(proc.returncode, 130)
        row, = self.receipts()
        self.assertEqual((row["cause"], row["session"]), ("operator_stop", None))
        self.assertNotIn("interrupted window", (self.out / "events.csv").read_text())
