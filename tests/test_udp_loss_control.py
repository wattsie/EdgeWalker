"""Fresh receiver evidence for strict and tolerant UDP rate decisions."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from operator_cli import LiveDirection
from replay import Direction


def config(**changes):
    return dict(dict(start_bps=800_000, ceiling_bps=1_000_000,
                     ramp_step_bps=100_000, probe_step_bps=50_000,
                     window_ms=1000, min_packets=90, early_loss_count=3, probe_ms=3000,
                     hold_ms=5000, suspend_ms=9000, loss_tolerance_pct=2,
                     loss_grace_ms=2000, initial_flows=1, min_gain_bps=1000,
                     growth_us=10000, minimum_bps=0, persistent_steps=2, target_bps=None),
                **changes)


def feedback(c, start, duration=1000, sent=100, lost=0, **extra):
    first = (c.last_seq or 0) + 1
    event = dict(start_ms=start, end_ms=start+duration, offered_bps=c.rate,
                 first=first, last=first+sent-1, received_bytes=(sent-lost)*1000,
                 sequence_counts=dict(lost=lost, reordered=0, duplicates=0), **extra)
    evidence = {}
    return c.feedback(event, start+duration, evidence), evidence


class PolicyFeedback(unittest.TestCase):
    def test_all_startup_and_increase_grace_holds_until_full_post_grace_window(self):
        c = Direction(config(loss_grace_ms=1500))
        for t in (10_000, 10_500, 11_000):
            reason, _ = feedback(c, t, 500, sent=50)
            self.assertEqual((reason, c.rate, c.last_clean, c.edge),
                             ("loss_grace_hold", 800000, None, None))
        self.assertEqual(feedback(c, 11_500, 500, sent=50)[0], "observing")
        self.assertEqual(feedback(c, 12_000, 500, sent=50)[0], "clean_ramp")
        self.assertEqual(c.rate, 900000)
        reason, row = feedback(c, 13_000, 1000, lost=6)
        self.assertEqual((reason, row["lost"], c.last_clean, c.edge),
                         ("loss_grace_hold", 6, 800000, None))
        # An interval crossing the grace deadline is never qualified as clean.
        self.assertEqual(feedback(c, 14_000)[0], "loss_grace_boundary")
        self.assertEqual(feedback(c, 15_000, 1000, lost=2)[0], "tolerated_ramp")
        self.assertEqual((c.rate, c.last_tolerated, c.last_clean, c.edge),
                         (1000000, 900000, 800000, None))

    def test_straddling_grace_cannot_hide_excess_loss(self):
        c = Direction(config(loss_grace_ms=500))
        self.assertEqual(feedback(c, 8000, lost=4)[0], "loss_backoff")
        self.assertEqual(feedback(c, 9000, lost=4)[0], "loss_backoff")
        self.assertEqual((c.rate, c.last_tolerated), (200000, None))

    def test_severe_in_grace_before_evidence_gates_and_pending_is_not_loss(self):
        c = Direction(config(min_packets=5000, early_loss_count=10))
        reason, data = feedback(c, 0, 100, sent=10, lost=1)
        self.assertEqual((reason, c.rate, data["lost"]), ("severe_loss_backoff", 400000, 1))
        reason, data = feedback(c, 100, 100, sent=100, lost=1, pending_tail=True)
        self.assertEqual(reason, "trailing_delivery_unverified")
        self.assertIsNone(c.last_tolerated)
        self.assertIsNone(c.edge)

    def test_percent_boundary_and_time_and_packet_gates(self):
        c = Direction(config(loss_grace_ms=0, loss_tolerance_pct=.3, min_packets=2000))
        self.assertEqual(feedback(c, 0, 1000, sent=1000, lost=3)[0], "observing")
        reason, data = feedback(c, 1000, 1000, sent=1000, lost=3)
        self.assertEqual((reason, data["window_sent"], data["window_loss"], c.last_clean),
                         ("tolerated_ramp", 2000, 6, None))
        self.assertEqual(feedback(c, 2000, 1000, sent=1000, lost=4)[0], "loss_backoff")
        self.assertEqual(c.last_tolerated, 800000)

    def test_delayed_feedback_and_timeout_do_not_certify_a_rate(self):
        c = Direction(config(loss_grace_ms=0))
        reason, _ = feedback(c, 0, lost=2)
        self.assertEqual(reason, "tolerated_ramp")
        self.assertEqual(c.timeout(c.deadline()), "feedback_hold")
        self.assertEqual(feedback(c, 1000, lost=2)[0], "ignored_feedback")
        self.assertEqual(c.timeout(c.deadline()), "feedback_suspend")
        self.assertEqual((c.edge, c.rate), (None, 0))

    def test_restart_rearms_and_repeated_same_rate_or_live_edit_does_not(self):
        live = LiveDirection(config(loss_grace_ms=1000), "udp")
        c = live.c
        self.assertEqual(feedback(c,0)[0], "loss_grace_hold")
        c.settings["loss_tolerance_pct"] = 3
        live.reset_loss_policy()
        self.assertEqual(feedback(c,1000,lost=2)[0], "tolerated_ramp")
        self.assertEqual(c.timeout(c.deadline()), "feedback_hold")
        self.assertEqual(c.timeout(c.deadline()), "feedback_suspend")
        c.rate, c.state = c.settings["start_bps"], "ramp"
        self.assertEqual(feedback(c,c.epoch,lost=5)[0], "loss_grace_hold")

    def test_tolerance_and_grace_do_not_mask_delay_hold(self):
        c = Direction(config(loss_grace_ms=1000,
                      delay_policy=dict(growth_us=10000, observe_ms=1000, min_gain_bps=1000)))
        for t in (0,1000):
            feedback(c,t, excess_delay_us=0, delay_growth_us=0)
        self.assertEqual(c.last_clean, 800000)
        reason, _ = feedback(c,2000,lost=2,excess_delay_us=30000,delay_growth_us=20000)
        self.assertEqual((reason, c.rate), ("rising_delay_hold",900000))
        reason, _ = feedback(c,3000,lost=2,excess_delay_us=50000,delay_growth_us=20000)
        self.assertEqual((reason,c.rate,c.edge), ("rising_delay_flat_throughput",800000,None))


class CorrectedLoss(unittest.TestCase):
    def test_correction_uses_original_denominator_and_grace_even_after_expiry(self):
        def run(late_lost, grace):
            live = LiveDirection(config(ceiling_bps=800000, loss_grace_ms=grace), "udp")
            sender = dict(udp=dict(sent=100), tcp=[], udp_sequence_base=0,
                          timing=dict(requested=0, valid=0, mean_raw_rtt_us=None,
                                      mean_adjusted_rtt_us=None))
            rx = dict(window_bytes=80000, highest=80, skipped=0, reordered=0, duplicates=0,
                      median_transit_us=None, delay_growth_us=None, mean_abs_variation_us=None)
            receiver = dict(udp=dict(received=rx), tcp=[])
            live.update(sender,receiver,1000,0,1000)
            live.previous_window = 1
            receiver["prior_udp"] = dict(window=1,lost=late_lost,sent=100)
            sender["udp_sequence_base"]=100
            return live.update(sender,receiver,1000,1000,2000)
        self.assertEqual(run(6, 1000)["reason"], "trailing_delivery_unverified")
        self.assertEqual(run(2, 0)["reason"], "trailing_delivery_unverified")
        self.assertEqual(run(3, 0)["reason"], "confirmed_prior_window_loss_backoff")
        row = run(10, 1000)
        self.assertEqual((row["reason"], row["newly_confirmed_prior_loss"], row["udp_lost"],
                          row["udp_pending"], row["edge_bps"], row["next_bps"]),
                         ("confirmed_prior_severe_loss_backoff",10,0,20,None,400000))
