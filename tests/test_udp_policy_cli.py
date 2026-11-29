"""Operator contracts for the per-direction UDP loss policy."""
from argparse import Namespace
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from live_menu import LiveMenu
from operator_cli import LiveDirection, plan
from replay import LOSS_POLICY_DEFAULTS


def options(**overrides):
    fields = dict(mode="udp", forward_max=1_000_000, return_max=1_000_000,
                  forward_start=None, return_start=None, window_ms=500,
                  flows=None, flow_limit=1, udp_size=1000, overload_ms=0)
    fields.update(overrides)
    return Namespace(**fields)


class UdpPolicyInputs(unittest.TestCase):
    def test_defaults_common_cli_and_directional_precedence(self):
        rows = plan(options(), {})
        for row in rows.values():
            self.assertEqual({k: row[k] for k in LOSS_POLICY_DEFAULTS}, LOSS_POLICY_DEFAULTS)
        config = {"forward": {"loss_tolerance_pct": 1.2, "severe_loss_pct": 15},
                  "return": {"loss_grace_ms": 600, "severe_loss_pct": 13}}
        rows = plan(options(loss_tolerance_pct=.25, return_loss_tolerance_pct=.5,
                            forward_loss_grace_ms=800, severe_loss_pct=8.5), config)
        self.assertEqual([(r["loss_grace_ms"], r["loss_tolerance_pct"], r["severe_loss_pct"])
                          for r in rows.values()], [(800, .25, 8.5), (600, .5, 8.5)])
        self.assertEqual(config["forward"]["loss_tolerance_pct"], 1.2)

    def test_plan_boundaries_and_modes(self):
        bounds = {"loss_grace_ms": 60000, "loss_tolerance_pct": 99.99, "severe_loss_pct": 100}
        row = plan(options(), {"forward": bounds})["forward"]
        self.assertEqual({k: row[k] for k in bounds}, bounds)
        for key, bad in (("loss_grace_ms", -1), ("loss_grace_ms", 60001),
                         ("loss_grace_ms", True), ("loss_grace_ms", 12.5),
                         ("loss_tolerance_pct", -0.2), ("loss_tolerance_pct", 10),
                         ("loss_tolerance_pct", "2"), ("severe_loss_pct", 101),
                         ("severe_loss_pct", 0), ("severe_loss_pct", False),
                         ("severe_loss_pct", float("inf")), ("loss_tolerance_pct", float("nan"))):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                plan(options(), {"forward": {key: bad}})
        with self.assertRaises(ValueError):
            plan(options(return_max=None, return_loss_tolerance_pct=1), {})
        for mode in ("tcp", "combined"):
            self.assertFalse(LOSS_POLICY_DEFAULTS.keys() & plan(options(mode=mode), {})["return"].keys())
            with self.assertRaisesRegex(ValueError, "UDP mode"):
                plan(options(mode=mode), {"forward": {"loss_tolerance_pct": 0}})
            with self.assertRaisesRegex(ValueError, "UDP mode"):
                plan(options(mode=mode, severe_loss_pct=10), {})

    def test_live_edit_only_resets_for_an_effective_change(self):
        settings = plan(options(), {})
        active = {d: LiveDirection(row, "udp") for d, row in settings.items()}
        menu = LiveMenu(settings, "udp")
        record = Mock()

        def validate(direction, changes):
            cfg = {k: v for k, v in settings[direction].items() if k not in ("udp_size", "delay_policy")}
            cfg.update(changes)
            return plan(options(forward_max=None, return_max=None), {direction: cfg})[direction]

        def send(text):
            with patch("sys.stdin", io.StringIO(text+"\n")), patch(
                "select.select", return_value=([True], [], [])), contextlib.redirect_stderr(io.StringIO()):
                menu.poll(active, settings, 100, record, None, Mock(), validate)

        live = active["forward"]
        with patch.object(live, "reset_loss_policy", wraps=live.reset_loss_policy) as reset:
            send("set forward loss_tolerance_pct 2.5")
            send("set forward loss_tolerance_pct 2.50")
            send("set forward loss_tolerance_pct 10")
            reset.assert_called_once()
            self.assertEqual(live.c.settings["loss_tolerance_pct"], 2.5)
            self.assertEqual(active["return"].c.settings["loss_tolerance_pct"], 0)
            self.assertEqual(live.c.rate, 1000000)
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp, "udp plan.json")
            send("save " + str(target))
            saved = plan(options(forward_max=None, return_max=None), json.loads(target.read_text()))
            self.assertEqual(saved, settings)

    def test_invalid_flags_reject_before_creating_run(self):
        cli = ROOT / "edgewalker"
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp, "run")
            common = [cli, "run", "--connect", "127.0.0.1:0", "--output", dest, "--forward-max", "1M"]
            for mode, flags in (
                ("udp", ["--forward-loss-tolerance-pct", "nan"]),
                ("udp", ["--forward-severe-loss-pct", "1", "--loss-tolerance-pct", "1"]),
                ("udp", ["--return-loss-grace-ms", "10"]),
                ("tcp", ["--severe-loss-pct", "5"]),
                ("combined", ["--loss-grace-ms", "0"]),
            ):
                with self.subTest(mode=mode, flags=flags):
                    result = subprocess.run([*common, "--mode", mode, *flags],
                                            capture_output=True, text=True, timeout=3)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(dest.exists())
                    self.assertNotIn("Traceback", result.stderr)
