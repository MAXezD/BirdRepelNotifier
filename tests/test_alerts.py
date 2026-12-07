import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from alerts import (ALERTS, BIRD, CRITICAL, INFO, RECOVERY, STATUS, WARNING, AlertEngine,  # noqa: E402
                    node02_distance, to_float)


def state(temp=30.0, ldr=50.0, distance=100.0, uptime=None, node01_ts=None, flat=False):
    node01 = {"temp": temp, "ldr_percent": ldr, "hum": 60.0, "pir": 0}
    if node01_ts is not None:
        node01["ts"] = node01_ts
    if flat:
        node02 = {"distance_cm": distance, "is_safe": True}
    else:
        node02 = {"sensors": {"distance_cm": distance}, "decision": {"is_safe": True}}
    if uptime is not None:
        node02["uptime_sec"] = uptime
    return {"Node_01": node01, "Node_02": node02}


def keys(alerts):
    return [(a.key, a.level) for a in alerts]


class Helpers(unittest.TestCase):
    def test_to_float(self):
        self.assertEqual(to_float("31.5"), 31.5)
        self.assertIsNone(to_float(None))
        self.assertIsNone(to_float(True))
        self.assertIsNone(to_float("abc"))
        self.assertIsNone(to_float(float("nan")))

    def test_negative_distance_is_no_reading(self):
        self.assertIsNone(node02_distance({"sensors": {"distance_cm": -1.0}}))
        self.assertEqual(node02_distance({"distance_cm": 12}), 12.0)


class Proximity(unittest.TestCase):
    def setUp(self):
        self.e = AlertEngine()

    def test_fires_below_threshold_with_mention(self):
        alerts = self.e.on_snapshot(0, state(distance=20), {})
        self.assertEqual(keys(alerts), [("proximity", CRITICAL)])
        self.assertTrue(alerts[0].mention)
        self.assertEqual(alerts[0].channel, ALERTS)

    def test_exactly_threshold_is_safe(self):
        self.assertEqual(self.e.on_snapshot(0, state(distance=30), {}), [])

    def test_repeats_every_5_minutes_without_mention(self):
        self.e.on_snapshot(0, state(distance=20), {})
        self.assertEqual(self.e.on_snapshot(299, state(distance=20), {}), [])
        alerts = self.e.on_snapshot(300, state(distance=20), {})
        self.assertEqual(keys(alerts), [("proximity", CRITICAL)])
        self.assertFalse(alerts[0].mention)

    def test_recovers_after_10_seconds_clear(self):
        self.e.on_snapshot(0, state(distance=20), {})
        self.assertEqual(self.e.on_snapshot(2, state(distance=50), {}), [])
        self.assertEqual(self.e.on_snapshot(11, state(distance=50), {}), [])
        self.assertEqual(keys(self.e.on_snapshot(12, state(distance=50), {})), [("proximity", RECOVERY)])

    def test_recovery_timer_resets_if_object_returns(self):
        self.e.on_snapshot(0, state(distance=20), {})
        self.e.on_snapshot(2, state(distance=50), {})
        self.e.on_snapshot(8, state(distance=20), {})
        self.assertEqual(self.e.on_snapshot(12, state(distance=50), {}), [])
        self.assertEqual(keys(self.e.on_snapshot(22, state(distance=50), {})), [("proximity", RECOVERY)])

    def test_missing_data_neither_raises_nor_clears(self):
        self.e.on_snapshot(0, state(distance=20), {})
        for t in range(2, 30, 2):
            self.assertEqual(self.e.on_snapshot(t, state(distance=-1), {}), [])
        self.assertTrue(self.e.proximity.active)

    def test_flat_layout(self):
        self.assertEqual(keys(self.e.on_snapshot(0, state(distance=10, flat=True), {})),
                         [("proximity", CRITICAL)])


class Temperature(unittest.TestCase):
    def setUp(self):
        self.e = AlertEngine()

    def test_fires_at_45(self):
        self.assertEqual(self.e.on_snapshot(0, state(temp=44.9), {}), [])
        self.assertEqual(keys(self.e.on_snapshot(2, state(temp=45), {})), [("temperature", CRITICAL)])

    def test_repeats_every_10_minutes(self):
        self.e.on_snapshot(0, state(temp=46), {})
        self.assertEqual(self.e.on_snapshot(599, state(temp=46), {}), [])
        self.assertEqual(keys(self.e.on_snapshot(600, state(temp=46), {})), [("temperature", CRITICAL)])

    def test_hysteresis_and_recovery(self):
        self.e.on_snapshot(0, state(temp=46), {})
        self.assertEqual(self.e.on_snapshot(10, state(temp=44), {}), [])
        self.assertEqual(self.e.on_snapshot(200, state(temp=44), {}), [])
        self.assertTrue(self.e.temperature.active)
        self.e.on_snapshot(300, state(temp=42), {})
        self.assertEqual(self.e.on_snapshot(359, state(temp=42), {}), [])
        self.assertEqual(keys(self.e.on_snapshot(360, state(temp=42), {})), [("temperature", RECOVERY)])

    def test_non_numeric_ignored(self):
        self.assertEqual(self.e.on_snapshot(0, state(temp="err"), {}), [])


class Daylight(unittest.TestCase):
    def setUp(self):
        self.e = AlertEngine()

    def test_baseline_is_silent(self):
        self.assertEqual(self.e.on_snapshot(0, state(ldr=0), {}), [])
        self.assertEqual(self.e.daylight, "night")

    def test_day_after_2_minutes(self):
        self.e.on_snapshot(0, state(ldr=0), {})
        self.assertEqual(self.e.on_snapshot(10, state(ldr=40), {}), [])
        self.assertEqual(self.e.on_snapshot(129, state(ldr=40), {}), [])
        alerts = self.e.on_snapshot(130, state(ldr=40), {})
        self.assertEqual(keys(alerts), [("daylight", INFO)])
        self.assertEqual(alerts[0].channel, STATUS)

    def test_short_flicker_ignored(self):
        self.e.on_snapshot(0, state(ldr=0), {})
        self.e.on_snapshot(10, state(ldr=40), {})
        self.e.on_snapshot(60, state(ldr=0), {})
        self.assertEqual(self.e.on_snapshot(200, state(ldr=0), {}), [])
        self.assertEqual(self.e.daylight, "night")

    def test_hysteresis_band_keeps_mode(self):
        self.e.on_snapshot(0, state(ldr=50), {})
        for t in range(0, 600, 10):
            self.assertEqual(self.e.on_snapshot(t, state(ldr=28), {}), [])
        self.assertEqual(self.e.daylight, "day")

    def test_cooldown_3_hours(self):
        self.e.on_snapshot(0, state(ldr=0), {})
        self.e.on_snapshot(1, state(ldr=40), {})
        self.assertEqual(len(self.e.on_snapshot(200, state(ldr=40), {})), 1)
        self.e.on_snapshot(300, state(ldr=0), {})
        self.assertEqual(len(self.e.on_snapshot(500, state(ldr=0), {})), 1)
        self.e.on_snapshot(600, state(ldr=40), {})
        self.assertEqual(self.e.on_snapshot(800, state(ldr=40), {}), [])
        self.assertEqual(self.e.daylight, "day")


class StreamAndFirebase(unittest.TestCase):
    def setUp(self):
        self.e = AlertEngine()

    def test_url_change(self):
        self.assertEqual(self.e.on_snapshot(0, state(), {"streamUrl": "https://a"}), [])
        alerts = self.e.on_snapshot(2, state(), {"streamUrl": "https://b"})
        self.assertEqual(keys(alerts), [("stream_url", WARNING)])
        self.assertEqual(self.e.stream_url, "https://b")

    def test_stream_down_after_two_failures_then_recovers(self):
        self.e.on_snapshot(0, state(), {"streamUrl": "https://a"})
        self.assertEqual(self.e.on_stream_check(60, "https://a", False, "x"), [])
        self.assertEqual(keys(self.e.on_stream_check(120, "https://a", False, "x")),
                         [("stream_down", WARNING)])
        self.assertEqual(self.e.on_stream_check(180, "https://a", False, "x"), [])
        self.assertEqual(keys(self.e.on_stream_check(240, "https://a", True, "ok")),
                         [("stream_down", RECOVERY)])

    def test_stale_check_result_ignored(self):
        self.e.on_snapshot(0, state(), {"streamUrl": "https://a"})
        self.assertEqual(self.e.on_stream_check(60, "https://old", False, "x"), [])
        self.assertEqual(self.e.stream_failures, 0)

    def test_firebase_down_after_30_seconds(self):
        self.assertEqual(self.e.on_fetch_failed(0, "err"), [])
        self.assertEqual(self.e.on_fetch_failed(29, "err"), [])
        self.assertEqual(keys(self.e.on_fetch_failed(30, "err")), [("firebase_down", WARNING)])
        self.assertEqual(self.e.on_fetch_failed(60, "err"), [])
        self.assertEqual(keys(self.e.on_snapshot(62, state(), {})), [("firebase_down", RECOVERY)])


class Heartbeat(unittest.TestCase):
    def setUp(self):
        self.e = AlertEngine()

    def test_node02_offline_after_30_seconds_and_recovers(self):
        self.e.on_snapshot(0, state(uptime=100), {})
        self.assertEqual(self.e.on_snapshot(30, state(uptime=100), {}), [])
        alerts = self.e.on_snapshot(31, state(uptime=100), {})
        self.assertEqual(keys(alerts), [("stale_Node_02", WARNING)])
        self.assertEqual(alerts[0].channel, STATUS)
        self.assertEqual(keys(self.e.on_snapshot(33, state(uptime=133), {})), [("stale_Node_02", RECOVERY)])

    def test_node02_reboot(self):
        self.e.on_snapshot(0, state(uptime=100), {})
        self.assertEqual(keys(self.e.on_snapshot(2, state(uptime=3), {})), [("node02_reboot", WARNING)])

    def test_node01_skipped_without_ts(self):
        for t in range(0, 100, 10):
            self.assertEqual(self.e.on_snapshot(t, state(), {}), [])

    def test_node01_offline_with_ts(self):
        self.assertEqual(self.e.on_snapshot(10, state(node01_ts=10_000), {}), [])
        alerts = self.e.on_snapshot(26, state(node01_ts=10_000), {})
        self.assertEqual(keys(alerts), [("stale_Node_01", CRITICAL)])
        self.assertTrue(alerts[0].mention)
        self.assertEqual(keys(self.e.on_snapshot(28, state(node01_ts=28_000), {})),
                         [("stale_Node_01", RECOVERY)])


def bird_state(reason, laser=False):
    s = state()
    s["Node_02"]["decision"].update({"reason": reason, "should_work": reason != "NO_BIRD"})
    s["Node_02"]["turret"] = {"laser_on": laser, "state": "TRACKING" if laser else "STANDBY"}
    return s


class Bird(unittest.TestCase):
    def setUp(self):
        self.e = AlertEngine()
        self.e.on_snapshot(0, bird_state("NO_BIRD"), {"streamUrl": "https://a"})

    def test_fires_when_reason_is_not_no_bird(self):
        alerts = self.e.on_snapshot(2, bird_state("READY_TO_ACTIVATE"), {"streamUrl": "https://a"})
        self.assertEqual(keys(alerts), [("bird", BIRD)])
        self.assertEqual(alerts[0].channel, ALERTS)
        self.assertFalse(alerts[0].mention)
        self.assertEqual(alerts[0].fields["เหตุผล"], "READY_TO_ACTIVATE")
        self.assertEqual(alerts[0].fields["ดูภาพสด"], "https://a")

    def test_no_repeat_while_bird_stays(self):
        self.e.on_snapshot(2, bird_state("READY_TO_ACTIVATE"), {})
        for t in range(4, 1000, 2):
            self.assertEqual(self.e.on_snapshot(t, bird_state("READY_TO_ACTIVATE"), {}), [])

    def test_ends_after_30_seconds_and_reports_laser(self):
        self.e.on_snapshot(2, bird_state("READY_TO_ACTIVATE"), {})
        self.e.on_snapshot(4, bird_state("READY_TO_ACTIVATE", laser=True), {})
        self.assertEqual(self.e.on_snapshot(10, bird_state("NO_BIRD"), {}), [])
        self.assertEqual(self.e.on_snapshot(39, bird_state("NO_BIRD"), {}), [])
        alerts = self.e.on_snapshot(40, bird_state("NO_BIRD"), {})
        self.assertEqual(keys(alerts), [("bird", RECOVERY)])
        self.assertEqual(alerts[0].fields["ยิงเลเซอร์"], "ใช่")

    def test_brief_gap_does_not_end_or_refire(self):
        self.e.on_snapshot(2, bird_state("READY_TO_ACTIVATE"), {})
        self.e.on_snapshot(10, bird_state("NO_BIRD"), {})
        self.assertEqual(self.e.on_snapshot(20, bird_state("READY_TO_ACTIVATE"), {}), [])
        self.assertEqual(self.e.on_snapshot(45, bird_state("NO_BIRD"), {}), [])
        self.assertTrue(self.e.bird.active)

    def test_missing_reason_is_no_data(self):
        self.e.on_snapshot(2, bird_state("READY_TO_ACTIVATE"), {})
        for t in range(4, 100, 2):
            self.assertEqual(self.e.on_snapshot(t, state(), {}), [])
        self.assertTrue(self.e.bird.active)

    def test_lowercase_no_bird_is_not_a_bird(self):
        self.assertEqual(self.e.on_snapshot(2, bird_state("no_bird"), {}), [])


class Startup(unittest.TestCase):
    def test_unsafe_condition_at_start_is_reported(self):
        e = AlertEngine()
        alerts = e.on_snapshot(0, state(temp=50, distance=5), {"streamUrl": "https://a"})
        self.assertEqual(sorted(k for k, _ in keys(alerts)), ["proximity", "temperature"])

    def test_garbage_input_is_safe(self):
        e = AlertEngine()
        self.assertEqual(e.on_snapshot(0, None, None), [])
        self.assertEqual(e.on_snapshot(2, {"Node_01": "x", "Node_02": 5}, "y"), [])
        self.assertEqual(e.active_alerts(), [])


if __name__ == "__main__":
    unittest.main()
