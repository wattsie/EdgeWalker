"""Fixed-offer receiver evidence from an independent continuous UDP sender."""
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from replay import replay


FIXTURE = Path(__file__).resolve().parents[1] / "examples/udp20-return-loss.json"
OFFER = 20_000_000


class UDPFieldReplay(unittest.TestCase):
    def test_default_and_opt_in_at_the_first_measured_offer(self):
        trace = json.loads(FIXTURE.read_text())
        strict = copy.deepcopy(trace)
        for key in ("loss_grace_ms", "loss_tolerance_pct", "severe_loss_pct"):
            del strict["directions"]["return"][key]

        # The independent sender stayed at 20 Mbps. Only the first window
        # represents the offer the strict controller actually requested.
        strict["events"] = strict["events"][:1]
        first = replay(strict)[1]
        self.assertEqual((first["lost"], first["sent"], first["offered_bps"], first["reason"]),
                         (788, 12_497, OFFER // 2, "loss_backoff"))
        self.assertIsNone(first["last_clean_bps"])

        rows = replay(trace)[1:]
        self.assertEqual(rows, replay(copy.deepcopy(trace))[1:])
        self.assertEqual(len(rows), 12)
        self.assertEqual(sum(row["sent"] for row in rows), 149_970)
        self.assertEqual(sum(row["lost"] for row in rows), 790)
        self.assertEqual(sum(e["received_bytes"] for e in trace["events"]), 149_180_000)
        self.assertEqual([r["at_ms"] for r in rows], list(range(5000, 60_001, 5000)))
        self.assertTrue(all(r["offered_bps"] == OFFER for r in rows))
        self.assertEqual((rows[0]["reason"], rows[0]["lost"]), ("loss_grace_hold", 788))
        self.assertIsNone(rows[0]["last_clean_bps"])
        self.assertIsNone(rows[0]["edge_bps"])
        for i in (3, 8):
            self.assertEqual((rows[i]["reason"], rows[i]["lost"]), ("tolerated_at_ceiling", 1))
            self.assertEqual(rows[i]["tolerated_rate_bps"], OFFER)
            self.assertIsNone(rows[i]["edge_bps"])
        clean = [r for r in rows if r["lost"] == 0]
        self.assertEqual(len(clean), 9)
        self.assertTrue(all(r["reason"] == "clean_at_ceiling" and r["edge_bps"] == OFFER for r in clean))
