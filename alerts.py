from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

CRITICAL = "critical"
WARNING = "warning"
INFO = "info"
RECOVERY = "recovery"
BIRD = "bird"

# Channels
ALERTS = "alerts"
STATUS = "status"


@dataclass
class Alert:
    key: str
    level: str
    title: str
    detail: str
    channel: str
    fields: Dict[str, str] = field(default_factory=dict)
    mention: bool = False


@dataclass
class Settings:
    # Proximity
    proximity_cm: float = 30.0
    proximity_clear_seconds: float = 10.0
    proximity_repeat_seconds: float = 300.0

    # Bird detection
    no_bird_reasons: tuple = ("NO_BIRD",)
    bird_clear_seconds: float = 30.0

    # Temperature
    temp_c: float = 45.0
    temp_clear_c: float = 43.0
    temp_clear_seconds: float = 60.0
    temp_repeat_seconds: float = 600.0

    # Daylight
    day_percent: float = 30.0
    night_percent: float = 27.0
    daylight_stable_seconds: float = 120.0
    daylight_cooldown_seconds: float = 3 * 3600.0

    # Live stream
    stream_fail_count: int = 2

    # Heartbeat
    node01_stale_seconds: float = 15.0
    node02_stale_seconds: float = 30.0

    # Firebase
    firebase_down_seconds: float = 30.0


def to_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def fmt(number: Optional[float], unit: str = "") -> str:
    if number is None:
        return "ไม่มีข้อมูล"
    text = f"{number:.1f}".rstrip("0").rstrip(".")
    return f"{text}{unit}"


def lookup(node: Optional[dict], *paths: str) -> Any:
    for path in paths:
        value: Any = node
        for key in path.split("/"):
            value = value.get(key) if isinstance(value, dict) else None
        if value is not None:
            return value
    return None


def node02_distance(node02: Optional[dict]) -> Optional[float]:
    distance = to_float(lookup(node02, "sensors/distance_cm", "distance_cm"))
    if distance is None or distance < 0:
        return None
    return distance


def node02_is_safe(node02: Optional[dict]) -> Any:
    return lookup(node02, "decision/is_safe", "is_safe")


class Latch:
    def __init__(self, repeat_seconds: Optional[float], clear_seconds: float):
        self.repeat_seconds = repeat_seconds
        self.clear_seconds = clear_seconds
        self.active = False
        self.last_sent = 0.0
        self.clear_since: Optional[float] = None

    def update(self, now: float, triggered: Optional[bool], cleared: Optional[bool]) -> Optional[str]:
        if not self.active:
            if triggered:
                self.active = True
                self.last_sent = now
                self.clear_since = None
                return "fire"
            return None

        if cleared:
            if self.clear_since is None:
                self.clear_since = now
            if now - self.clear_since >= self.clear_seconds:
                self.active = False
                self.clear_since = None
                return "recover"
            return None

        self.clear_since = None
        if triggered and self.repeat_seconds and now - self.last_sent >= self.repeat_seconds:
            self.last_sent = now
            return "repeat"
        return None


class AlertEngine:
    def __init__(self, settings: Optional[Settings] = None):
        self.s = settings or Settings()
        s = self.s
        self.proximity = Latch(s.proximity_repeat_seconds, s.proximity_clear_seconds)
        self.temperature = Latch(s.temp_repeat_seconds, s.temp_clear_seconds)
        self.bird = Latch(None, s.bird_clear_seconds)
        self.bird_since = 0.0
        self.bird_laser_fired = False
        self.node01_stale = Latch(None, 0)
        self.node02_stale = Latch(None, 0)
        self.firebase_down = Latch(None, 0)
        self.stream_down = Latch(None, 0)

        self.daylight: Optional[str] = None
        self.daylight_candidate: Optional[str] = None
        self.daylight_candidate_since = 0.0
        self.daylight_last_notified: Dict[str, float] = {}

        self.stream_url: Optional[str] = None
        self.stream_failures = 0
        self.firebase_fail_since: Optional[float] = None
        self.node02_uptime: Optional[float] = None
        self.node02_uptime_changed_at = 0.0

        self.snapshot: Dict[str, Any] = {}
        self.last_success: Optional[float] = None

    # Data

    def on_fetch_failed(self, now: float, error: str) -> List[Alert]:
        if self.firebase_fail_since is None:
            self.firebase_fail_since = now
        down_for = now - self.firebase_fail_since
        result = self.firebase_down.update(now, down_for >= self.s.firebase_down_seconds, False)
        if result == "fire":
            return [Alert(
                "firebase_down", WARNING, "บอทอ่านข้อมูลจาก Firebase ไม่ได้",
                f"อ่านไม่ได้ต่อเนื่องมา {int(down_for)} วินาที ระหว่างนี้บอทจะแจ้งเตือนอื่นไม่ได้",
                STATUS, {"ข้อผิดพลาด": error[:200]},
            )]
        return []

    def on_snapshot(self, now: float, live_status: Any, birdml: Any) -> List[Alert]:
        alerts: List[Alert] = []
        self.firebase_fail_since = None
        if self.firebase_down.update(now, False, True) == "recover":
            alerts.append(Alert("firebase_down", RECOVERY, "บอทอ่าน Firebase ได้แล้ว",
                                "กลับมาตรวจสถานะตามปกติ", STATUS))

        live_status = live_status if isinstance(live_status, dict) else {}
        birdml = birdml if isinstance(birdml, dict) else {}
        node01 = live_status.get("Node_01") if isinstance(live_status.get("Node_01"), dict) else None
        node02 = live_status.get("Node_02") if isinstance(live_status.get("Node_02"), dict) else None
        self.snapshot = {"Node_01": node01, "Node_02": node02, "birdml": birdml}
        self.last_success = now

        alerts += self._check_proximity(now, node02)
        alerts += self._check_bird(now, node02)
        alerts += self._check_temperature(now, node01)
        alerts += self._check_daylight(now, node01)
        alerts += self._check_stream_url(birdml)
        alerts += self._check_stale(now, node01, node02)
        return alerts

    def on_stream_check(self, now: float, url: str, ok: bool, detail: str) -> List[Alert]:
        if url != self.stream_url:
            return []
        self.stream_failures = 0 if ok else self.stream_failures + 1
        triggered = self.stream_failures >= self.s.stream_fail_count
        result = self.stream_down.update(now, triggered, ok)
        if result == "fire":
            return [Alert("stream_down", WARNING, "เปิดภาพสดไม่ได้",
                          f"ตรวจไม่ผ่าน {self.stream_failures} ครั้งติดกัน แดชบอร์ดอาจไม่แสดงภาพ "
                          "ตรวจว่าสคริปต์ Python และ Cloudflare Tunnel ยังทำงานอยู่",
                          STATUS, {"ลิงก์": url, "ผลตรวจ": detail})]
        if result == "recover":
            return [Alert("stream_down", RECOVERY, "ภาพสดกลับมาเปิดได้แล้ว", "", STATUS, {"ลิงก์": url})]
        return []

    # Rules

    def _check_proximity(self, now: float, node02: Optional[dict]) -> List[Alert]:
        distance = node02_distance(node02)
        limit = self.s.proximity_cm
        triggered = None if distance is None else distance < limit
        cleared = None if distance is None else distance >= limit
        result = self.proximity.update(now, triggered, cleared)
        fields = {"ระยะที่วัดได้": fmt(distance, " ซม."), "เกณฑ์": f"ไม่ต่ำกว่า {fmt(limit)} ซม."}
        is_safe = node02_is_safe(node02)
        if is_safe is not None:
            fields["is_safe"] = str(is_safe).lower()
        if result == "fire":
            return [Alert("proximity", CRITICAL, "มีวัตถุเข้าใกล้เครื่อง",
                          "VL53L0X วัดได้ใกล้กว่าเกณฑ์ ระบบควรระงับการยิงเลเซอร์ทันที",
                          ALERTS, fields, mention=True)]
        if result == "repeat":
            return [Alert("proximity", CRITICAL, "ยังมีวัตถุอยู่ใกล้เครื่อง",
                          "สภาพนี้ยังไม่หาย ระบบยังระงับการทำงานอยู่", ALERTS, fields)]
        if result == "recover":
            return [Alert("proximity", RECOVERY, "ไม่มีวัตถุใกล้เครื่องแล้ว",
                          f"ระยะกลับมาไม่ต่ำกว่า {fmt(limit)} ซม. ต่อเนื่อง "
                          f"{int(self.s.proximity_clear_seconds)} วินาที", ALERTS, fields)]
        return []

    def _check_bird(self, now: float, node02: Optional[dict]) -> List[Alert]:
        reason = lookup(node02, "decision/reason")
        reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
        detected = None if reason is None else reason.upper() not in self.s.no_bird_reasons
        if self.bird.active and lookup(node02, "turret/laser_on") is True:
            self.bird_laser_fired = True
        result = self.bird.update(now, detected, None if detected is None else not detected)
        if result == "fire":
            self.bird_since = now
            self.bird_laser_fired = lookup(node02, "turret/laser_on") is True
            fields = {"เหตุผล": reason}
            for name, path in (("สถานะความปลอดภัย", "decision/safety_status"),
                               ("should_work", "decision/should_work"),
                               ("ป้อมเลเซอร์", "turret/state")):
                value = lookup(node02, path)
                if value is not None:
                    fields[name] = str(value).lower() if isinstance(value, bool) else str(value)
            fields["เลเซอร์"] = "เปิด" if self.bird_laser_fired else "ปิด"
            if self.stream_url:
                fields["ดูภาพสด"] = self.stream_url
            return [Alert("bird", BIRD, "ตรวจพบนก",
                          "ระบบตรวจพบนกในพื้นที่ จะยิงเลเซอร์เมื่อผ่านเงื่อนไขความปลอดภัย",
                          ALERTS, fields)]
        if result == "recover":
            duration = int(now - self.bird_since - self.s.bird_clear_seconds)
            return [Alert("bird", RECOVERY, "นกออกจากพื้นที่แล้ว",
                          f"ไม่พบนกต่อเนื่อง {int(self.s.bird_clear_seconds)} วินาที", ALERTS,
                          {"พบนกนาน": f"ประมาณ {max(duration, 0)} วินาที",
                           "ยิงเลเซอร์": "ใช่" if self.bird_laser_fired else "ไม่"})]
        return []

    def _check_temperature(self, now: float, node01: Optional[dict]) -> List[Alert]:
        temp = to_float(node01.get("temp")) if node01 else None
        triggered = None if temp is None else temp >= self.s.temp_c
        cleared = None if temp is None else temp < self.s.temp_clear_c
        result = self.temperature.update(now, triggered, cleared)
        fields = {"อุณหภูมิ": fmt(temp, " °C"), "เกณฑ์": f"ต่ำกว่า {fmt(self.s.temp_c)} °C"}
        if result == "fire":
            return [Alert("temperature", CRITICAL, "อุณหภูมิสูงเกินเกณฑ์",
                          "ระบบควรระงับการทำงานจนกว่าอุณหภูมิจะลดลง", ALERTS, fields, mention=True)]
        if result == "repeat":
            return [Alert("temperature", CRITICAL, "อุณหภูมิยังสูงอยู่",
                          "สภาพนี้ยังไม่หาย ระบบยังระงับการทำงานอยู่", ALERTS, fields)]
        if result == "recover":
            return [Alert("temperature", RECOVERY, "อุณหภูมิกลับมาปกติ",
                          f"ต่ำกว่า {fmt(self.s.temp_clear_c)} °C ต่อเนื่อง "
                          f"{int(self.s.temp_clear_seconds)} วินาที", ALERTS, fields)]
        return []

    def _check_daylight(self, now: float, node01: Optional[dict]) -> List[Alert]:
        light = to_float(node01.get("ldr_percent")) if node01 else None
        if light is None:
            self.daylight_candidate = None
            return []
        if light >= self.s.day_percent:
            desired = "day"
        elif light < self.s.night_percent:
            desired = "night"
        else:
            desired = self.daylight or "night"

        if self.daylight is None:
            self.daylight = desired
            return []
        if desired == self.daylight:
            self.daylight_candidate = None
            return []
        if self.daylight_candidate != desired:
            self.daylight_candidate = desired
            self.daylight_candidate_since = now
            return []
        if now - self.daylight_candidate_since < self.s.daylight_stable_seconds:
            return []

        self.daylight = desired
        self.daylight_candidate = None
        last = self.daylight_last_notified.get(desired)
        if last is not None and now - last < self.s.daylight_cooldown_seconds:
            return []
        self.daylight_last_notified[desired] = now
        fields = {"ระดับแสง": fmt(light, "%"), "เกณฑ์กลางวัน": f"ตั้งแต่ {fmt(self.s.day_percent)}%"}
        if desired == "day":
            return [Alert("daylight", INFO, "เริ่มช่วงกลางวัน ระบบพร้อมไล่นก",
                          "แสงถึงเกณฑ์แล้ว ระบบจะทำงานเมื่อตรวจพบนกและผ่านเงื่อนไขอื่น", STATUS, fields)]
        return [Alert("daylight", INFO, "เข้าช่วงกลางคืน ระบบหยุดไล่นก",
                      "แสงต่ำกว่าเกณฑ์ ระบบจะไม่ยิงเลเซอร์จนกว่าจะสว่างอีกครั้ง", STATUS, fields)]

    def _check_stream_url(self, birdml: dict) -> List[Alert]:
        url = birdml.get("streamUrl")
        if not isinstance(url, str) or not url.strip():
            return []
        url = url.strip()
        if self.stream_url is None:
            self.stream_url = url
            return []
        if url == self.stream_url:
            return []
        old = self.stream_url
        self.stream_url = url
        self.stream_failures = 0
        self.stream_down = Latch(None, 0)
        return [Alert("stream_url", WARNING, "ลิงก์ภาพสดเปลี่ยน",
                      "Cloudflare Tunnel ได้ที่อยู่ใหม่ แดชบอร์ดจะดึงลิงก์ใหม่จาก Firebase เอง",
                      STATUS, {"ลิงก์ใหม่": url, "ลิงก์เดิม": old})]

    def _check_stale(self, now: float, node01: Optional[dict], node02: Optional[dict]) -> List[Alert]:
        alerts: List[Alert] = []
        checks = (
            ("Node_01", node01, self.node01_stale, self.s.node01_stale_seconds, CRITICAL, ALERTS,
             "ไม่ทราบค่าแสงและอุณหภูมิ ระบบควรระงับการทำงาน"),
            ("Node_02", node02, self.node02_stale, self.s.node02_stale_seconds, WARNING, STATUS,
             "เกตเวย์ไม่อัปเดตสถานะขึ้น Firebase"),
        )
        for name, node, latch, limit, level, channel, why in checks:
            ts = to_float(node.get("ts")) if node else None
            if ts is not None:
                age = now - ts / 1000.0
                text = f"ไม่ได้อัปเดตมา {int(age)} วินาที {why}"
            elif name == "Node_02":
                age, reboot = self._uptime_age(now, node)
                if reboot:
                    alerts.append(reboot)
                if age is None:
                    continue
                text = f"uptime_sec ไม่เปลี่ยนมาอย่างน้อย {int(age)} วินาที {why}"
            else:
                continue
            result = latch.update(now, age > limit, age <= limit)
            if result == "fire":
                alerts.append(Alert(f"stale_{name}", level, f"{name} ขาดการติดต่อ", text, channel,
                                    {"เกณฑ์": f"{int(limit)} วินาที"}, mention=level == CRITICAL))
            elif result == "recover":
                alerts.append(Alert(f"stale_{name}", RECOVERY, f"{name} กลับมาส่งข้อมูลแล้ว", "", channel))
        return alerts

    def _uptime_age(self, now: float, node02: Optional[dict]):
        uptime = to_float(node02.get("uptime_sec")) if node02 else None
        if uptime is None:
            return None, None
        reboot = None
        if self.node02_uptime is None or uptime != self.node02_uptime:
            if self.node02_uptime is not None and uptime < self.node02_uptime:
                reboot = Alert("node02_reboot", WARNING, "เกตเวย์รีสตาร์ท",
                               "uptime_sec ลดลง เกตเวย์เพิ่งเริ่มทำงานใหม่และจะเริ่มจากสถานะไม่อนุญาตให้ยิง",
                               STATUS, {"uptime เดิม": f"{int(self.node02_uptime)} วินาที",
                                        "uptime ใหม่": f"{int(uptime)} วินาที"})
            self.node02_uptime = uptime
            self.node02_uptime_changed_at = now
        return now - self.node02_uptime_changed_at, reboot

    # Status

    def active_alerts(self) -> List[str]:
        names = []
        if self.proximity.active:
            names.append("มีวัตถุเข้าใกล้เครื่อง")
        if self.temperature.active:
            names.append("อุณหภูมิสูงเกินเกณฑ์")
        if self.node01_stale.active:
            names.append("Node_01 ขาดการติดต่อ")
        if self.node02_stale.active:
            names.append("Node_02 ขาดการติดต่อ")
        if self.stream_down.active:
            names.append("เปิดภาพสดไม่ได้")
        if self.firebase_down.active:
            names.append("บอทอ่าน Firebase ไม่ได้")
        return names
