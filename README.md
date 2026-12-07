# BirdRepelNotifier

BirdRepelNotifier is the Discord notification service for the Smart Bird Repellent System. It reads the system's live state from Firebase Realtime Database and posts an alert to Discord when a bird is detected, when a safety condition is violated, when the live stream is unavailable, or when the system's operating mode changes. Every critical alert is followed by a recovery message once the condition has cleared.

## Contents

1. [Requirements](#1-requirements)
2. [Installation](#2-installation)
3. [Configuration](#3-configuration)
4. [Running the Bot](#4-running-the-bot)
5. [Verifying the Setup](#5-verifying-the-setup)
6. [Alert Reference](#6-alert-reference)
7. [Firebase Data Requirements](#7-firebase-data-requirements)
8. [Project Structure](#8-project-structure)
9. [Testing](#9-testing)
10. [Troubleshooting](#10-troubleshooting)

## 1. Requirements

- Python 3.9 or later
- A Discord application with a bot user, created in the [Discord Developer Portal](https://discord.com/developers/applications)
  - Under **Bot** > **Privileged Gateway Intents**, enable **Message Content Intent**.
  - Invite the bot to your server with the **View Channels**, **Send Messages** and **Embed Links** permissions.
- The URL of the project's Firebase Realtime Database (for example `https://<project-id>-default-rtdb.<region>.firebasedatabase.app`)

## 2. Installation

Open a terminal in the project directory.

**macOS / Linux**

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

**Windows (PowerShell)**

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell blocks the activation script, run `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser` once and try again. In Command Prompt, use `venv\Scripts\activate.bat` instead.

## 3. Configuration

Copy the example file and fill in the values:

```bash
cp .env.example .env
```

| Variable | Required | Description |
|---|---|---|
| `DISCORD_TOKEN` | Yes | The bot token from the Developer Portal (**Bot** > **Reset Token**). |
| `FIREBASE_DB_URL` | For alerts | The Realtime Database URL. If left empty, the bot runs in command-only mode and does not monitor the system. |
| `DISCORD_ALERT_CHANNEL_ID` | For alerts | The channel that receives critical alerts. |
| `DISCORD_STATUS_CHANNEL_ID` | No | The channel for status and information messages. Defaults to the alert channel. |
| `DISCORD_ALERT_MENTION` | No | Who to mention on a new critical alert: a role ID, `here` or `everyone`. No one is mentioned by default. |
| `FIREBASE_AUTH` | No | A database secret or ID token, required only once the database rules no longer allow public reads. |
| `POLL_SECONDS` | No | How often Firebase is read, in seconds. Default `2`, minimum `1`. |
| `STREAM_CHECK_SECONDS` | No | How often the live-stream URL is checked, in seconds. Default `60`, minimum `10`. |

To copy a channel or role ID, enable **Developer Mode** in Discord (**User Settings** > **Advanced**), then right-click the channel or role and select **Copy ID**.

The `.env` file contains the bot token and must never be committed. It is already listed in `.gitignore`.

## 4. Running the Bot

With the virtual environment activated:

```bash
python bot.py
```

On a successful start the terminal prints:

```text
Logged in as <BotName>#<Tag>
```

Within a few seconds the bot posts **"บอทเริ่มเฝ้าระบบแล้ว"** to the status channel. If either `Node_01` or `Node_02` is missing from Firebase, the message says so.

The bot must run continuously to deliver alerts. Run only one instance at a time; a second instance would send every alert twice.

If a setting in `.env` is missing or invalid, the bot stops immediately and lists each problem.

## 5. Verifying the Setup

Send the following commands in any channel the bot can read:

| Command | Expected result |
|---|---|
| `!ping` | The bot replies `Pong!`. |
| `!status` | The bot replies with the latest sensor values, the operating mode, whether a bird is present, the live-stream URL, where alerts are sent and any alerts that are still active. |
| `!testalert` | The bot posts a sample critical alert, marked `[ทดสอบ]`, to the alert channel, or to subscribers' DMs after `!subscribe`. Use this to confirm that the channel ID and permissions are correct. |
| `!subscribe` | Alerts go to your direct messages instead of the channels. Works in a server channel or in a DM with the bot. Several people can subscribe; while anyone is subscribed, nothing is posted to the channels. |
| `!unsubscribe` | Stops your DM alerts. When no one is subscribed, alerts go back to the channels. |

## 6. Alert Reference

Thresholds follow Table 4 (safety conditions) of the project report.

| Alert | Trigger | Level | Channel | Repeats | Recovery message |
|---|---|---|---|---|---|
| Bird detected | `Node_02/decision/reason` is anything other than `NO_BIRD` | Bird | Alert | No | "Bird left" when `reason` has been `NO_BIRD` for 30 seconds, with the duration and whether the laser fired |
| Object too close | `Node_02/sensors/distance_cm` below 30 cm (negative values are treated as no reading) | Critical | Alert | Every 5 minutes while active | When the distance has been 30 cm or more for 10 seconds |
| High temperature | `Node_01/temp` at or above 45 °C | Critical | Alert | Every 10 minutes while active | When the temperature has stayed below 43 °C for 60 seconds |
| Node_01 offline | `Node_01/ts` older than 15 seconds (requires firmware change, see section 7) | Critical | Alert | No | When a new heartbeat arrives |
| Node_02 offline | `Node_02/uptime_sec` unchanged for 30 seconds | Warning | Status | No | When `uptime_sec` changes again |
| Gateway restarted | `Node_02/uptime_sec` decreases | Warning | Status | No | Not applicable |
| Stream URL changed | `birdml/streamUrl` changes | Warning | Status | No | Not applicable |
| Stream unavailable | The stream URL fails two checks in a row (no response, or HTTP 500 or higher) | Warning | Status | No | When the next check succeeds |
| Daytime started | `Node_01/ldr_percent` at or above 30% for 2 minutes | Information | Status | At most once every 3 hours | Not applicable |
| Night-time started | `Node_01/ldr_percent` below 27% for 2 minutes | Information | Status | At most once every 3 hours | Not applicable |
| Firebase unreachable | The bot cannot read Firebase for 30 seconds | Warning | Status | No | When a read succeeds |

Notes on behaviour:

- The Channel column applies when no one has used `!subscribe`. Once anyone has, every alert goes to the subscribers' DMs instead and nothing is posted to the channels.
- A bird alert does not repeat while the bird stays, and a gap shorter than 30 seconds does not count as a new bird. `reason` values that mean "no bird" are listed in `no_bird_reasons` in `alerts.py`.
- Alerts are sent only when a condition changes state, not on every reading. Only the first message of a critical alert mentions the configured role.
- The values present when the bot starts are taken as the baseline. A stream URL or operating mode found at start-up does not produce a message; an unsafe condition found at start-up does.
- A missing or non-numeric value is treated as "no data": it neither raises nor clears an alert.
- If the gateway is already switched off when the bot starts, the Node_02 offline alert is sent 30 seconds after start-up.
- The gap between 27% and 30% light prevents repeated day and night messages at dusk.
- The bot reads Firebase every 2 seconds by default, so a condition that lasts less than one interval may not be reported. The device's own safety logic is not affected by this.
- If Discord rejects a message, the bot retries twice before logging the failure.

## 7. Firebase Data Requirements

The bot reads two paths:

```json
{
  "birdml": { "streamUrl": "https://....trycloudflare.com" },
  "live_status": {
    "Node_01": { "hum": 67.2, "ldr_percent": 0, "ldr_raw": 0, "pir": 1, "temp": 31.4 },
    "Node_02": {
      "decision": { "is_safe": true, "reason": "READY_TO_ACTIVATE", "safety_status": "BLOCKED", "should_work": true },
      "sensors": { "distance_cm": -1.0, "ina219": { "bus_voltage_v": 0.0, "current_ma": 0.2, "power_mw": 0.0 } },
      "turret": { "laser_on": false, "pan_deg": 75.0, "state": "SAFETY_BLOCK", "tilt_deg": 0.0 },
      "uptime_sec": 3856
    }
  }
}
```

| Field | Used for |
|---|---|
| `Node_01/temp` | High temperature |
| `Node_01/ldr_percent` | Daytime and night-time |
| `Node_02/sensors/distance_cm` | Object too close |
| `Node_02/decision/is_safe` | Shown in the object alert |
| `Node_02/decision/reason` | Bird detected (`NO_BIRD` means no bird) |
| `Node_02/turret/laser_on` | Shown in the bird-left message |
| `Node_02/uptime_sec` | Node_02 offline and gateway restarted |
| `birdml/streamUrl` | Stream URL changed and stream unavailable |

The bot also accepts the older flat layout described in the project report (`Node_02/distance_cm`, `Node_02/is_safe`).

The current firmware already writes every field above. Node_01 has no field that changes on every update, so its offline alert requires one additional field: a server timestamp named `ts`, written whenever the node updates its status. With the Firebase-ESP-Client library, add the following line to the `FirebaseJson` object before it is written (for example with `Firebase.RTDB.setJSON` or `Firebase.RTDB.updateNode`):

```cpp
json.set("ts/.sv", "timestamp");
```

Until Node_01 writes `ts`, the bot skips its offline check. If Node_02 writes `ts`, the bot uses it in place of `uptime_sec`.

## 8. Project Structure

| File | Purpose |
|---|---|
| `bot.py` | Discord client: configuration, Firebase polling, message delivery and commands |
| `alerts.py` | Alert rules and thresholds. Contains no I/O and can be tested on its own. |
| `monitor.py` | Firebase REST reader and live-stream check |
| `tests/test_alerts.py` | Unit tests for every alert rule |
| `requirements.txt` | Python dependencies |
| `.env.example` | Template for the `.env` configuration file |
| `subscribers.json` | Created by `!subscribe`: user IDs that receive alerts by DM. Not committed. |

To change a threshold, edit the `Settings` class in `alerts.py` and run the tests.

## 9. Testing

```bash
python -m unittest discover -s tests -v
```

The tests cover each alert's threshold, repeat interval, recovery delay and behaviour when data is missing. They do not require Discord or Firebase.

## 10. Troubleshooting

**`CERTIFICATE_VERIFY_FAILED` on macOS**
If Python was installed from python.org, run its bundled certificate installer once, replacing `3.x` with your version:

```bash
"/Applications/Python 3.x/Install Certificates.command"
```

**`LoginFailure: Improper token has been passed`**
The token in `.env` is wrong or has been reset. Copy a new token from the Developer Portal.

**The bot is online but posts nothing**
Check the log for a line starting with `เข้าห้อง` or `บอทส่งข้อความในห้อง`. Confirm the channel ID and that the bot has the **View Channels**, **Send Messages** and **Embed Links** permissions in that channel. Then run `!testalert`.

**`!subscribe` replies that the bot cannot send you a DM**
In Discord, open the server's **Privacy Settings** and allow direct messages from server members, then run `!subscribe` again. The bot must share a server with you.

**`!ping` gets no reply**
Enable **Message Content Intent** in the Developer Portal and restart the bot.

**Repeated `อ่าน Firebase ไม่ได้` warnings**
Check `FIREBASE_DB_URL`. If the database rules now require authentication, set `FIREBASE_AUTH`.
