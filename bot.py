from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Optional

import aiohttp
import discord
from dotenv import load_dotenv

from alerts import (ALERTS, BIRD, CRITICAL, INFO, RECOVERY, WARNING, Alert, AlertEngine, fmt, lookup,
                    node02_distance, node02_is_safe, to_float)
from monitor import FirebaseError, FirebaseReader, check_stream

log = logging.getLogger("birdnotifier")
SUBSCRIBERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "subscribers.json")

LEVELS = {
    CRITICAL: ("วิกฤต", 0xD92D20),
    WARNING: ("เตือน", 0xF79009),
    INFO: ("ข้อมูล", 0x2E90FA),
    RECOVERY: ("กลับมาปกติ", 0x17B26A),
    BIRD: ("พบนก", 0x7A5AF8),
}


@dataclass
class Config:
    token: str
    db_url: Optional[str]
    db_auth: Optional[str]
    alert_channel_id: Optional[int]
    status_channel_id: Optional[int]
    mention: Optional[str]
    poll_seconds: float
    stream_check_seconds: float


def load_config() -> Config:
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    problems = []

    def env(name: str) -> Optional[str]:
        value = os.environ.get(name, "").strip()
        return value or None

    def channel(name: str) -> Optional[int]:
        value = env(name)
        if value is None:
            return None
        if not value.isdigit():
            problems.append(f"{name} ต้องเป็นตัวเลข ID ของห้อง (ได้ '{value}')")
            return None
        return int(value)

    def seconds(name: str, default: float, minimum: float) -> float:
        value = env(name)
        if value is None:
            return default
        try:
            number = float(value)
        except ValueError:
            problems.append(f"{name} ต้องเป็นตัวเลข (ได้ '{value}')")
            return default
        if number < minimum:
            problems.append(f"{name} ต้องไม่ต่ำกว่า {minimum:g}")
            return default
        return number

    token = env("DISCORD_TOKEN")
    if token is None or token == "YOUR_TOKEN_HERE":
        problems.append("ยังไม่ได้ใส่ DISCORD_TOKEN ในไฟล์ .env")

    db_url = env("FIREBASE_DB_URL")
    local = db_url and db_url.startswith(("http://127.0.0.1", "http://localhost"))
    if db_url and not (db_url.startswith("https://") or local):
        problems.append("FIREBASE_DB_URL ต้องขึ้นต้นด้วย https://")

    alert_channel = channel("DISCORD_ALERT_CHANNEL_ID")
    status_channel = channel("DISCORD_STATUS_CHANNEL_ID") or alert_channel
    if db_url and alert_channel is None:
        problems.append("ตั้ง FIREBASE_DB_URL แล้ว ต้องตั้ง DISCORD_ALERT_CHANNEL_ID ด้วย")

    mention = env("DISCORD_ALERT_MENTION")
    if mention and not (mention.isdigit() or mention in ("here", "everyone")):
        problems.append("DISCORD_ALERT_MENTION ต้องเป็น ID ของ role หรือคำว่า here / everyone")

    config = Config(
        token=token or "",
        db_url=db_url,
        db_auth=env("FIREBASE_AUTH"),
        alert_channel_id=alert_channel,
        status_channel_id=status_channel,
        mention=mention,
        poll_seconds=seconds("POLL_SECONDS", 2.0, 1.0),
        stream_check_seconds=seconds("STREAM_CHECK_SECONDS", 60.0, 10.0),
    )
    if problems:
        print("ตั้งค่าใน .env ไม่ครบหรือไม่ถูกต้อง:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        sys.exit(1)
    return config


class NotifierBot(discord.Client):
    def __init__(self, config: Config):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.config = config
        self.engine = AlertEngine()
        self.queue: Optional["asyncio.Queue[tuple[Alert, bool]]"] = None
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.announced = False
        self.subscribers = self.load_subscribers()

    # Direct-message subscribers

    @staticmethod
    def load_subscribers() -> set:
        try:
            with open(SUBSCRIBERS_FILE, encoding="utf-8") as f:
                return {int(x) for x in json.load(f)}
        except FileNotFoundError:
            return set()
        except (ValueError, TypeError, OSError) as exc:
            log.error("อ่าน %s ไม่ได้: %s", SUBSCRIBERS_FILE, exc)
            return set()

    def save_subscribers(self) -> None:
        tmp = SUBSCRIBERS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(self.subscribers), f)
        os.replace(tmp, SUBSCRIBERS_FILE)

    async def dm_channel(self, user_id: int) -> Optional[discord.abc.Messageable]:
        try:
            user = self.get_user(user_id) or await self.fetch_user(user_id)
            return user.dm_channel or await user.create_dm()
        except discord.DiscordException:
            return None

    @property
    def monitoring(self) -> bool:
        return bool(self.config.db_url)

    async def setup_hook(self) -> None:
        self.queue = asyncio.Queue()
        self.http_session = aiohttp.ClientSession(headers={"User-Agent": "BirdRepelNotifier/1.0"})
        self.loop.create_task(self.sender_worker())
        if self.monitoring:
            self.loop.create_task(self.poll_loop())
            self.loop.create_task(self.stream_loop())

    async def close(self) -> None:
        if self.http_session:
            await self.http_session.close()
        await super().close()

    # Lifecycle

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user}", flush=True)
        if self.announced:
            return
        self.announced = True
        if not self.monitoring:
            log.warning("ไม่ได้ตั้ง FIREBASE_DB_URL บอทจะตอบคำสั่งได้ แต่จะไม่เฝ้าระบบ")
            return
        for name, channel_id in (("แจ้งเตือน", self.config.alert_channel_id),
                                 ("สถานะ", self.config.status_channel_id)):
            if await self.resolve_channel(channel_id) is None:
                log.error("เข้าห้อง%s (ID %s) ไม่ได้: ตรวจ ID และสิทธิ์ View Channel / Send Messages / "
                          "Embed Links ของบอท", name, channel_id)
        log.info("เริ่มเฝ้า %s ทุก %.0f วินาที", self.config.db_url, self.config.poll_seconds)

    async def resolve_channel(self, channel_id: Optional[int]) -> Optional[discord.abc.Messageable]:
        if channel_id is None:
            return None
        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.DiscordException:
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    # Monitoring

    async def poll_loop(self) -> None:
        await self.wait_until_ready()
        reader = FirebaseReader(self.http_session, self.config.db_url, self.config.db_auth)
        first = True
        failures = 0
        while not self.is_closed():
            started = time.monotonic()
            try:
                live_status, birdml = await reader.read_state()
                alerts = self.engine.on_snapshot(time.time(), live_status, birdml)
                if first:
                    first = False
                    await self.announce_start(live_status)
                if failures:
                    log.info("อ่าน Firebase ได้อีกครั้งหลังล้มเหลว %d ครั้ง", failures)
                    failures = 0
            except FirebaseError as exc:
                failures += 1
                if failures == 1 or failures % 30 == 0:
                    log.warning("อ่าน Firebase ไม่ได้ (ครั้งที่ %d): %s", failures, exc)
                alerts = self.engine.on_fetch_failed(time.time(), str(exc))
            except Exception:
                log.exception("เกิดข้อผิดพลาดระหว่างตรวจสถานะ")
                alerts = []
            for alert in alerts:
                self.queue.put_nowait((alert, False))
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.2, self.config.poll_seconds - elapsed))

    async def stream_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            await asyncio.sleep(self.config.stream_check_seconds)
            url = self.engine.stream_url
            if not url:
                continue
            try:
                ok, detail = await check_stream(self.http_session, url)
                for alert in self.engine.on_stream_check(time.time(), url, ok, detail):
                    self.queue.put_nowait((alert, False))
            except Exception:
                log.exception("ตรวจภาพสดไม่สำเร็จ")

    async def announce_start(self, live_status) -> None:
        live_status = live_status if isinstance(live_status, dict) else {}
        found = [name for name in ("Node_01", "Node_02") if isinstance(live_status.get(name), dict)]
        missing = [name for name in ("Node_01", "Node_02") if name not in found]
        detail = "อ่าน Firebase ได้แล้ว"
        if missing:
            detail += f" แต่ยังไม่พบข้อมูลของ {', '.join(missing)}"
        alert = Alert("startup", INFO, "บอทเริ่มเฝ้าระบบแล้ว", detail, "status",
                      {"ตรวจทุก": f"{self.config.poll_seconds:g} วินาที"})
        self.queue.put_nowait((alert, False))

    # Sending

    async def sender_worker(self) -> None:
        await self.wait_until_ready()
        while True:
            alert, is_test = await self.queue.get()
            try:
                await self.deliver(alert, is_test)
            except Exception:
                log.exception("ส่งแจ้งเตือน '%s' ไม่สำเร็จ", alert.title)

    def build_embed(self, alert: Alert, is_test: bool) -> discord.Embed:
        label, color = LEVELS[alert.level]
        title = f"{label} · {alert.title}"
        if is_test:
            title = f"[ทดสอบ] {title}"
        embed = discord.Embed(title=title[:256], description=alert.detail[:4000] or None, color=color,
                              timestamp=discord.utils.utcnow())
        for name, value in alert.fields.items():
            embed.add_field(name=name[:256], value=str(value)[:1024] or "-", inline=True)
        embed.set_footer(text="Smart Bird Repellent")
        return embed

    def mention_text(self) -> tuple:
        mention = self.config.mention
        if not mention:
            return None, discord.AllowedMentions.none()
        if mention in ("here", "everyone"):
            return f"@{mention}", discord.AllowedMentions(everyone=True, roles=False, users=False)
        return f"<@&{mention}>", discord.AllowedMentions(everyone=False, roles=True, users=False)

    async def deliver(self, alert: Alert, is_test: bool) -> None:
        embed = self.build_embed(alert, is_test)
        if self.subscribers:
            for user_id in sorted(self.subscribers):
                channel = await self.dm_channel(user_id)
                if channel is None:
                    log.error("เปิดข้อความส่วนตัวกับผู้ใช้ ID %s ไม่ได้ ข้าม '%s'", user_id, alert.title)
                    continue
                await self.send_with_retry(channel, f"ผู้ใช้ ID {user_id}", None, embed,
                                           discord.AllowedMentions.none())
            return
        channel_id = self.config.alert_channel_id if alert.channel == ALERTS else self.config.status_channel_id
        channel = await self.resolve_channel(channel_id)
        if channel is None:
            log.error("ไม่พบห้อง ID %s ข้ามการแจ้งเตือน '%s'", channel_id, alert.title)
            return
        content, allowed = (None, discord.AllowedMentions.none())
        if alert.mention and not is_test:
            content, allowed = self.mention_text()
        await self.send_with_retry(channel, f"ห้อง ID {channel_id}", content, embed, allowed)

    async def send_with_retry(self, channel, target: str, content, embed, allowed) -> None:
        for attempt in range(1, 4):
            try:
                await channel.send(content=content, embed=embed, allowed_mentions=allowed)
                log.info("ส่งแล้ว (%s): %s", target, embed.title)
                return
            except (discord.Forbidden, discord.NotFound) as exc:
                log.error("บอทส่งข้อความถึง%sไม่ได้ (%s)", target, exc)
                return
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("ส่ง '%s' ไม่สำเร็จ ครั้งที่ %d: %s", embed.title, attempt, exc)
                await asyncio.sleep(2 * attempt)
        log.error("เลิกส่ง '%s' หลังลอง 3 ครั้ง", embed.title)

    # Commands

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        command = message.content.strip().split(" ")[0].lower()
        if command == "!ping":
            await message.channel.send("Pong!")
        elif command == "!status":
            await message.channel.send(embed=self.status_embed())
        elif command == "!testalert":
            await self.send_test(message)
        elif command == "!subscribe":
            self.subscribers.add(message.author.id)
            self.save_subscribers()
            log.info("ผู้ใช้ ID %s สมัครรับแจ้งเตือนทางข้อความส่วนตัว", message.author.id)
            try:
                await message.author.send("สมัครรับแจ้งเตือนแล้ว ต่อจากนี้การแจ้งเตือนทั้งหมดจะส่งมาที่ข้อความส่วนตัว "
                                          "แทนห้องในเซิร์ฟเวอร์ พิมพ์ `!unsubscribe` เพื่อยกเลิก")
            except discord.Forbidden:
                await message.channel.send("บอทส่งข้อความส่วนตัวถึงคุณไม่ได้ เปิด Allow direct messages "
                                           "จากสมาชิกเซิร์ฟเวอร์ใน Privacy Settings แล้วลองใหม่")
        elif command == "!unsubscribe":
            self.subscribers.discard(message.author.id)
            self.save_subscribers()
            log.info("ผู้ใช้ ID %s ยกเลิกรับแจ้งเตือนทางข้อความส่วนตัว", message.author.id)
            where = "ยังมีผู้รับคนอื่นทางข้อความส่วนตัวอยู่" if self.subscribers else \
                f"การแจ้งเตือนจะกลับไปส่งที่ <#{self.config.alert_channel_id}>"
            await message.channel.send(f"ยกเลิกแล้ว {where}", allowed_mentions=discord.AllowedMentions.none())

    def status_embed(self) -> discord.Embed:
        if not self.monitoring:
            return discord.Embed(title="สถานะระบบ", color=0x667085,
                                 description="ยังไม่ได้ตั้ง FIREBASE_DB_URL บอทจึงยังไม่เฝ้าระบบ")
        engine = self.engine
        active = engine.active_alerts()
        embed = discord.Embed(title="สถานะระบบ", color=0xD92D20 if active else 0x17B26A,
                              description="ปัญหาที่ยังไม่หาย: " + ", ".join(active) if active
                              else "ไม่มีปัญหาที่ยังค้างอยู่")
        if engine.last_success is None:
            embed.add_field(name="Firebase", value="ยังอ่านข้อมูลไม่สำเร็จ", inline=False)
            return embed
        node01 = engine.snapshot.get("Node_01") or {}
        node02 = engine.snapshot.get("Node_02") or {}
        pir = node01.get("pir")
        embed.add_field(name="Node_01", inline=False, value=(
            f"แสง {fmt(to_float(node01.get('ldr_percent')), '%')} · "
            f"อุณหภูมิ {fmt(to_float(node01.get('temp')), ' °C')} · "
            f"ความชื้น {fmt(to_float(node01.get('hum')), '%')} · "
            f"การเคลื่อนไหว {'พบ' if pir in (1, True, '1') else 'ไม่พบ' if pir is not None else 'ไม่มีข้อมูล'}"
        ) if node01 else "ไม่มีข้อมูล")
        embed.add_field(name="Node_02", inline=False, value=(
            f"ระยะ {fmt(node02_distance(node02), ' ซม.')} · "
            f"is_safe {str(node02_is_safe(node02)).lower() if node02_is_safe(node02) is not None else 'ไม่มีข้อมูล'} · "
            f"should_work {str(lookup(node02, 'decision/should_work')).lower() if lookup(node02, 'decision/should_work') is not None else 'ไม่มีข้อมูล'} · "
            f"เลเซอร์ {'เปิด' if lookup(node02, 'turret/laser_on') is True else 'ปิด'} · "
            f"uptime {fmt(to_float(node02.get('uptime_sec')), ' วินาที')}"
        ) if node02 else "ไม่มีข้อมูล")
        mode = {"day": "กลางวัน", "night": "กลางคืน"}.get(engine.daylight, "ยังไม่ทราบ")
        embed.add_field(name="ช่วงเวลา", value=mode, inline=True)
        embed.add_field(name="นก", value="กำลังพบนก" if engine.bird.active else "ไม่พบ", inline=True)
        embed.add_field(name="ภาพสด", value=engine.stream_url or "ไม่มีลิงก์", inline=True)
        embed.add_field(name="ส่งแจ้งเตือนไปที่", inline=False,
                        value=f"ข้อความส่วนตัว {len(self.subscribers)} คน" if self.subscribers
                        else f"<#{self.config.alert_channel_id}>")
        embed.set_footer(text=f"อ่าน Firebase ล่าสุด {int(time.time() - engine.last_success)} วินาทีที่แล้ว")
        return embed

    async def send_test(self, message: discord.Message) -> None:
        if not self.monitoring:
            await message.channel.send("ยังไม่ได้ตั้ง FIREBASE_DB_URL และห้องแจ้งเตือน")
            return
        alert = Alert("test", CRITICAL, "ตัวอย่างการแจ้งเตือน",
                      "ข้อความนี้ใช้ตรวจว่าบอทส่งเข้าห้องแจ้งเตือนได้ ไม่ใช่เหตุการณ์จริง", ALERTS,
                      {"ขอโดย": message.author.display_name})
        self.queue.put_nowait((alert, True))
        where = (f"ข้อความส่วนตัวของผู้สมัคร {len(self.subscribers)} คน" if self.subscribers
                 else f"<#{self.config.alert_channel_id}>")
        await message.channel.send(f"ส่งข้อความทดสอบไปที่ {where} แล้ว",
                                   allowed_mentions=discord.AllowedMentions.none())


def main() -> None:
    config = load_config()
    bot = NotifierBot(config)
    bot.run(config.token, log_level=logging.INFO, root_logger=True)


if __name__ == "__main__":
    main()
