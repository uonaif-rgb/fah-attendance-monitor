from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import html
import io
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from playwright.async_api import Browser, Page, TimeoutError as PlaywrightTimeoutError, async_playwright


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
EMPLOYEES_PATH = BASE_DIR / "employees.csv"
SCHEDULE_PATH = BASE_DIR / "schedule.csv"
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DB_PATH = DATA_DIR / "state.db"
PID_PATH = DATA_DIR / "monitor.pid"
ATTENDANCE_URL = "https://attendance.fahretail.com/attendanceonline/"
HEALTH_STATE = {"status": "starting", "last_cycle": None, "employees": 0}

DAY_ALIASES = {
    "mon": 0, "monday": 0, "الاثنين": 0, "الإثنين": 0,
    "tue": 1, "tuesday": 1, "الثلاثاء": 1,
    "wed": 2, "wednesday": 2, "الأربعاء": 2, "الاربعاء": 2,
    "thu": 3, "thursday": 3, "الخميس": 3,
    "fri": 4, "friday": 4, "الجمعة": 4,
    "sat": 5, "saturday": 5, "السبت": 5,
    "sun": 6, "sunday": 6, "الأحد": 6, "الاحد": 6,
}


@dataclass(frozen=True)
class Employee:
    employee_id: str
    name: str
    shift_start: str
    shift_end: str
    work_days: frozenset[int]
    grace_minutes: int


@dataclass(frozen=True)
class Shift:
    status: str
    start: str
    end: str
    grace_minutes: int


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(LOG_DIR / "monitor.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def read_config() -> dict:
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            config = json.load(file)
    else:
        config = {
            "telegram_bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", ""),
            "poll_interval_seconds": os.environ.get("POLL_INTERVAL_SECONDS", "60"),
            "daily_report_time": os.environ.get("DAILY_REPORT_TIME", "00:30"),
            "absence_after_minutes": os.environ.get("ABSENCE_AFTER_MINUTES", "60"),
            "timezone": os.environ.get("TIMEZONE", "Asia/Riyadh"),
            "browser_channel": os.environ.get("BROWSER_CHANNEL", ""),
            "parallel_workers": os.environ.get("PARALLEL_WORKERS", "1"),
            "headless": True,
            "redis_url": os.environ.get("REDIS_URL", ""),
        }
    required = {"telegram_bot_token", "telegram_chat_id"}
    missing = [key for key in required if not str(config.get(key, "")).strip()]
    if missing:
        raise RuntimeError("إعداد تيليجرام غير مكتمل. شغّل setup.py من جديد.")
    return config


def split_days(value: str) -> frozenset[int]:
    if not value.strip():
        return frozenset(range(7))
    days: set[int] = set()
    for part in re.split(r"[|,;/]+", value):
        key = part.strip().lower()
        if key in DAY_ALIASES:
            days.add(DAY_ALIASES[key])
    return frozenset(days)


def open_csv_source(path: Path, environment_key: str):
    encoded = os.environ.get(environment_key, "").strip()
    if encoded:
        content = base64.b64decode(encoded).decode("utf-8-sig")
        return io.StringIO(content)
    if not path.exists():
        raise RuntimeError(f"ملف {path.name} غير موجود.")
    return path.open("r", encoding="utf-8-sig", newline="")


def load_employees() -> list[Employee]:
    employees: list[Employee] = []
    with open_csv_source(EMPLOYEES_PATH, "EMPLOYEES_CSV_B64") as file:
        for row in csv.DictReader(file):
            employee_id = row.get("employee_id", "").strip()
            name = row.get("name", "").strip()
            active = row.get("active", "yes").strip().lower()
            if not employee_id or not name or active in {"no", "0", "false", "لا"}:
                continue
            employees.append(
                Employee(
                    employee_id=employee_id,
                    name=name,
                    shift_start=row.get("default_shift_start", "").strip(),
                    shift_end=row.get("default_shift_end", "").strip(),
                    work_days=split_days(row.get("work_days", "")),
                    grace_minutes=int(row.get("grace_minutes", "10") or 10),
                )
            )
    if not employees:
        raise RuntimeError("أضف الموظفين في employees.csv قبل التشغيل.")
    return employees


def load_schedule() -> dict[tuple[str, str], dict]:
    if not SCHEDULE_PATH.exists() and not os.environ.get("SCHEDULE_CSV_B64", "").strip():
        return {}
    result: dict[tuple[str, str], dict] = {}
    with open_csv_source(SCHEDULE_PATH, "SCHEDULE_CSV_B64") as file:
        for row in csv.DictReader(file):
            day = row.get("date", "").strip()
            employee_id = row.get("employee_id", "").strip()
            if day and employee_id:
                result[(day, employee_id)] = row
    return result


def get_shift(employee: Employee, work_date: date, overrides: dict[tuple[str, str], dict]) -> Shift:
    override = overrides.get((work_date.isoformat(), employee.employee_id))
    if override:
        status = override.get("status", "work").strip().lower() or "work"
        return Shift(
            status=status,
            start=override.get("shift_start", "").strip() or employee.shift_start,
            end=override.get("shift_end", "").strip() or employee.shift_end,
            grace_minutes=int(override.get("grace_minutes", "") or employee.grace_minutes),
        )
    status = "work" if work_date.weekday() in employee.work_days else "off"
    return Shift(status=status, start=employee.shift_start, end=employee.shift_end, grace_minutes=employee.grace_minutes)


def parse_clock(value: str) -> dt_time | None:
    if not value:
        return None
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            pass
    return None


def telegram_request(token: str, method: str, payload: dict) -> dict:
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def send_telegram(config: dict, message: str) -> None:
    try:
        result = telegram_request(
            config["telegram_bot_token"],
            "sendMessage",
            {
                "chat_id": config["telegram_chat_id"],
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
        )
        if not result.get("ok"):
            logging.error("Telegram rejected message: %s", result)
    except Exception:
        logging.exception("Could not send Telegram message")


def open_database() -> sqlite3.Connection:
    DATA_DIR.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS punches (
            employee_id TEXT NOT NULL,
            work_date TEXT NOT NULL,
            event_index INTEGER NOT NULL,
            punch_time TEXT NOT NULL,
            event_type TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            PRIMARY KEY (employee_id, work_date, event_index)
        );
        CREATE TABLE IF NOT EXISTS employee_seen (
            employee_id TEXT PRIMARY KEY,
            first_seen TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alerts (
            employee_id TEXT NOT NULL,
            alert_date TEXT NOT NULL,
            alert_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (employee_id, alert_date, alert_type)
        );
        CREATE TABLE IF NOT EXISTS reports (
            report_date TEXT PRIMARY KEY,
            sent_at TEXT NOT NULL
        );
        """
    )
    db.commit()
    return db


def restore_state(db: sqlite3.Connection, config: dict) -> None:
    redis_url = str(config.get("redis_url", "")).strip()
    if not redis_url:
        return
    if db.execute("SELECT 1 FROM employee_seen LIMIT 1").fetchone():
        return
    try:
        import redis

        raw = redis.from_url(redis_url, socket_timeout=5).get("fah-attendance:state")
        if not raw:
            return
        payload = json.loads(raw)
        for row in payload.get("punches", []):
            db.execute(
                "INSERT OR REPLACE INTO punches VALUES (?, ?, ?, ?, ?, ?)",
                tuple(row),
            )
        for row in payload.get("employee_seen", []):
            db.execute("INSERT OR REPLACE INTO employee_seen VALUES (?, ?)", tuple(row))
        for row in payload.get("alerts", []):
            db.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?, ?)", tuple(row))
        for row in payload.get("reports", []):
            db.execute("INSERT OR REPLACE INTO reports VALUES (?, ?)", tuple(row))
        db.commit()
        logging.info("State restored from Render Key Value")
    except Exception:
        logging.exception("Could not restore state from Render Key Value")


def backup_state(db: sqlite3.Connection, config: dict) -> None:
    redis_url = str(config.get("redis_url", "")).strip()
    if not redis_url:
        return
    try:
        import redis

        payload = {
            "punches": db.execute(
                "SELECT employee_id, work_date, event_index, punch_time, event_type, first_seen FROM punches"
            ).fetchall(),
            "employee_seen": db.execute("SELECT employee_id, first_seen FROM employee_seen").fetchall(),
            "alerts": db.execute(
                "SELECT employee_id, alert_date, alert_type, created_at FROM alerts"
            ).fetchall(),
            "reports": db.execute("SELECT report_date, sent_at FROM reports").fetchall(),
        }
        redis.from_url(redis_url, socket_timeout=5).set(
            "fah-attendance:state",
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
    except Exception:
        logging.exception("Could not back up state to Render Key Value")


def flatten_ranges(ranges: Iterable[str]) -> list[tuple[int, str, str]]:
    events: list[tuple[int, str, str]] = []
    event_index = 0
    for punch_range in ranges:
        parts = [part.strip() for part in punch_range.split("-", 1)]
        if not parts or not re.fullmatch(r"\d{2}:\d{2}:\d{2}", parts[0]):
            continue
        events.append((event_index, parts[0], "in"))
        event_index += 1
        if len(parts) == 2 and re.fullmatch(r"\d{2}:\d{2}:\d{2}", parts[1]):
            events.append((event_index, parts[1], "out"))
            event_index += 1
    return events


def employee_is_initialized(db: sqlite3.Connection, employee_id: str) -> bool:
    return db.execute(
        "SELECT 1 FROM employee_seen WHERE employee_id = ?", (employee_id,)
    ).fetchone() is not None


def mark_employee_initialized(db: sqlite3.Connection, employee_id: str, now: datetime) -> None:
    db.execute(
        "INSERT OR IGNORE INTO employee_seen(employee_id, first_seen) VALUES (?, ?)",
        (employee_id, now.isoformat()),
    )
    db.commit()


def first_punch(db: sqlite3.Connection, employee_id: str, work_date: date) -> str | None:
    row = db.execute(
        """
        SELECT punch_time FROM punches
        WHERE employee_id = ? AND work_date = ? AND event_type = 'in'
        ORDER BY event_index LIMIT 1
        """,
        (employee_id, work_date.isoformat()),
    ).fetchone()
    return row[0] if row else None


def all_punches(db: sqlite3.Connection, employee_id: str, work_date: date) -> list[tuple[str, str]]:
    return db.execute(
        """
        SELECT punch_time, event_type FROM punches
        WHERE employee_id = ? AND work_date = ? ORDER BY event_index
        """,
        (employee_id, work_date.isoformat()),
    ).fetchall()


def calculate_late_minutes(punch: str, shift: Shift) -> int:
    punch_time = parse_clock(punch)
    shift_time = parse_clock(shift.start)
    if not punch_time or not shift_time:
        return 0
    scheduled = datetime.combine(date.today(), shift_time)
    actual = datetime.combine(date.today(), punch_time)
    return max(0, int((actual - scheduled).total_seconds() // 60))


def format_punch_message(employee: Employee, work_date: date, punch_time: str, event_type: str, shift: Shift) -> str:
    safe_name = html.escape(employee.name)
    label = "🟢 دخول" if event_type == "in" else "🔴 خروج"
    lines = [
        f"{label} <b>{safe_name}</b>",
        f"الوقت: <b>{punch_time}</b>",
        f"التاريخ: {work_date.isoformat()}",
    ]
    if event_type == "in" and shift.status == "work" and shift.start:
        late = calculate_late_minutes(punch_time, shift)
        if late > shift.grace_minutes:
            lines.append(f"⚠️ متأخر {late} دقيقة عن بداية الشفت {html.escape(shift.start)}")
        else:
            lines.append("✅ الحضور ضمن الوقت")
    return "\n".join(lines)


async def wait_for_viewing(page: Page, employee_id: str) -> None:
    await page.locator(".ao-header-empid").filter(has_text=employee_id).wait_for(timeout=12_000)


async def select_day(page: Page, target_date: date) -> list[str]:
    month_title = await page.locator(".ao-month-title").inner_text()
    target_month = target_date.strftime("%B").upper()
    if month_title.strip().upper() != target_month:
        if target_date < date.today().replace(day=1):
            await page.locator(".ao-month-header .ao-nav-btn").first.click()
        else:
            await page.locator(".ao-month-header .ao-nav-btn").last.click()
        await page.locator(".ao-month-title").filter(has_text=target_month).wait_for(timeout=5_000)

    days = page.locator(".ao-days-grid .ao-day:not(.ao-day--other)")
    day_count = await days.count()
    target = None
    for index in range(day_count):
        number = (await days.nth(index).locator(".ao-day-num").inner_text()).strip()
        if number == str(target_date.day):
            target = days.nth(index)
            break
    if target is None:
        return []

    await target.click()
    expected = f"{target_month} {target_date.day}, {target_date.year}"
    try:
        await page.locator(".ao-detail-date").filter(has_text=expected).wait_for(timeout=5_000)
    except PlaywrightTimeoutError:
        logging.warning("Detail panel did not settle on %s", target_date)
        return []
    return [value.strip() for value in await page.locator(".ao-punch-range").all_text_contents()]


async def search_employee(page: Page, employee: Employee, today: date) -> dict[date, list[tuple[int, str, str]]]:
    input_box = page.locator(".ao-lookup-input, input[placeholder*='Employee ID' i]")
    search_button = page.locator(".ao-lookup-btn")
    await input_box.fill(employee.employee_id)
    await search_button.wait_for(state="visible", timeout=5_000)
    await search_button.click()
    await wait_for_viewing(page, employee.employee_id)

    results: dict[date, list[tuple[int, str, str]]] = {}
    for target_date in (today - timedelta(days=1), today):
        ranges = await select_day(page, target_date)
        results[target_date] = flatten_ranges(ranges)

    current_month = today.strftime("%B").upper()
    if (await page.locator(".ao-month-title").inner_text()).strip().upper() != current_month:
        await page.locator(".ao-month-header .ao-nav-btn").last.click()
        await page.locator(".ao-month-title").filter(has_text=current_month).wait_for(timeout=5_000)
    return results


def store_events(
    db: sqlite3.Connection,
    config: dict,
    employee: Employee,
    work_date: date,
    events: list[tuple[int, str, str]],
    shift: Shift,
    initialized: bool,
    now: datetime,
) -> int:
    new_count = 0
    for event_index, punch_time, event_type in events:
        cursor = db.execute(
            """
            INSERT OR IGNORE INTO punches
            (employee_id, work_date, event_index, punch_time, event_type, first_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                employee.employee_id,
                work_date.isoformat(),
                event_index,
                punch_time,
                event_type,
                now.isoformat(),
            ),
        )
        if cursor.rowcount and initialized:
            send_telegram(config, format_punch_message(employee, work_date, punch_time, event_type, shift))
            new_count += 1
    db.commit()
    return new_count


def create_alert_once(db: sqlite3.Connection, employee_id: str, alert_date: date, alert_type: str, now: datetime) -> bool:
    cursor = db.execute(
        """
        INSERT OR IGNORE INTO alerts(employee_id, alert_date, alert_type, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (employee_id, alert_date.isoformat(), alert_type, now.isoformat()),
    )
    db.commit()
    return bool(cursor.rowcount)


def check_late_and_absent(
    db: sqlite3.Connection,
    config: dict,
    employees: list[Employee],
    overrides: dict[tuple[str, str], dict],
    now: datetime,
) -> None:
    absence_after = int(config.get("absence_after_minutes", 60))
    for employee in employees:
        shift = get_shift(employee, now.date(), overrides)
        start_time = parse_clock(shift.start)
        if shift.status != "work" or start_time is None:
            continue
        shift_start = datetime.combine(now.date(), start_time, tzinfo=now.tzinfo)
        first = first_punch(db, employee.employee_id, now.date())
        if first:
            continue
        if now >= shift_start + timedelta(minutes=shift.grace_minutes):
            if create_alert_once(db, employee.employee_id, now.date(), "late", now):
                send_telegram(
                    config,
                    f"🟠 <b>{html.escape(employee.name)}</b> متأخر حتى الآن\n"
                    f"بداية الشفت: {html.escape(shift.start)}\n"
                    "لا توجد بصمة دخول مسجلة.",
                )
        if now >= shift_start + timedelta(minutes=absence_after):
            if create_alert_once(db, employee.employee_id, now.date(), "absent", now):
                send_telegram(
                    config,
                    f"⛔️ غياب محتمل: <b>{html.escape(employee.name)}</b>\n"
                    f"مرّ {absence_after} دقيقة على بداية الشفت ولا توجد بصمة دخول.",
                )


def report_work_date(config: dict, now: datetime) -> date:
    """Return the completed workday covered by the scheduled report."""
    report_at = parse_clock(str(config.get("daily_report_time", "00:30")))
    if report_at is not None and report_at < dt_time(6, 0):
        return now.date() - timedelta(days=1)
    return now.date()


def report_due(db: sqlite3.Connection, config: dict, now: datetime) -> bool:
    report_at = parse_clock(str(config.get("daily_report_time", "00:30")))
    if report_at is None or now.time() < report_at:
        return False
    work_date = report_work_date(config, now)
    return db.execute(
        "SELECT 1 FROM reports WHERE report_date = ?", (work_date.isoformat(),)
    ).fetchone() is None


def send_daily_report(
    db: sqlite3.Connection,
    config: dict,
    employees: list[Employee],
    overrides: dict[tuple[str, str], dict],
    now: datetime,
) -> None:
    work_date = report_work_date(config, now)
    present: list[str] = []
    late: list[str] = []
    absent: list[str] = []
    missing_out: list[str] = []
    scheduled = 0

    for employee in employees:
        shift = get_shift(employee, work_date, overrides)
        if shift.status != "work":
            continue
        scheduled += 1
        punches = all_punches(db, employee.employee_id, work_date)
        if not punches:
            absent.append(employee.name)
            continue
        present.append(employee.name)
        first = next((value for value, event_type in punches if event_type == "in"), None)
        if first and calculate_late_minutes(first, shift) > shift.grace_minutes:
            late.append(employee.name)
        if punches[-1][1] == "in":
            missing_out.append(employee.name)

    def names(values: list[str]) -> str:
        return "، ".join(html.escape(value) for value in values) if values else "لا يوجد"

    message = (
        f"📋 <b>تقرير الحضور اليومي — {work_date.isoformat()}</b>\n"
        f"المجدولون: <b>{scheduled}</b>\n"
        f"الحاضرون: <b>{len(present)}</b>\n"
        f"المتأخرون ({len(late)}): {names(late)}\n"
        f"الغائبون ({len(absent)}): {names(absent)}\n"
        f"بدون بصمة خروج ({len(missing_out)}): {names(missing_out)}"
    )
    send_telegram(config, message)
    db.execute(
        "INSERT INTO reports(report_date, sent_at) VALUES (?, ?)",
        (work_date.isoformat(), now.isoformat()),
    )
    db.commit()


async def launch_browser(playwright, config: dict) -> Browser:
    launch_options = {
        "headless": bool(config.get("headless", True)),
        "args": [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--no-zygote",
        ],
    }
    channel = str(config.get("browser_channel", "chrome")).strip()
    if channel:
        try:
            return await playwright.chromium.launch(channel=channel, **launch_options)
        except Exception:
            logging.warning("Installed Chrome unavailable; using bundled Chromium")
    return await playwright.chromium.launch(**launch_options)


async def handle_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=3)
        path = request_line.decode("latin-1", errors="ignore").split(" ")[1] if request_line else "/"
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=3)
            if line in {b"\r\n", b"\n", b""}:
                break
        body = json.dumps(HEALTH_STATE, ensure_ascii=False).encode("utf-8")
        status = "200 OK" if path in {"/", "/health"} else "404 Not Found"
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + body
        )
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()
        await writer.wait_closed()


async def prepare_page(context) -> Page:
    page = await context.new_page()
    await page.goto(ATTENDANCE_URL, wait_until="domcontentloaded", timeout=30_000)
    try:
        await page.locator(".ao-lookup-input, input[placeholder*='Employee ID' i]").wait_for(timeout=60_000)
    except PlaywrightTimeoutError:
        title = await page.title()
        body = (await page.locator("body").inner_text())[:1000]
        logging.error("Attendance page did not initialize. url=%s title=%r body=%r", page.url, title, body)
        raise
    return page


async def monitor_group(
    page: Page,
    group: list[Employee],
    db: sqlite3.Connection,
    config: dict,
    overrides: dict[tuple[str, str], dict],
    now: datetime,
) -> bool:
    group_ok = True
    for employee in group:
        try:
            initialized = employee_is_initialized(db, employee.employee_id)
            records = await search_employee(page, employee, now.date())
            for work_date, events in records.items():
                shift = get_shift(employee, work_date, overrides)
                store_events(db, config, employee, work_date, events, shift, initialized, now)
            if not initialized:
                mark_employee_initialized(db, employee.employee_id, now)
        except Exception:
            group_ok = False
            logging.exception("Failed to read employee %s", employee.employee_id)
            try:
                await page.reload(wait_until="domcontentloaded", timeout=30_000)
                await page.locator(".ao-lookup-input, input[placeholder*='Employee ID' i]").wait_for(timeout=120_000)
            except Exception:
                logging.exception("Could not recover attendance page")
    return group_ok


def ensure_single_instance() -> None:
    if not PID_PATH.exists():
        return
    try:
        existing_pid = int(PID_PATH.read_text(encoding="ascii").strip())
        os.kill(existing_pid, 0)
    except (ValueError, ProcessLookupError, PermissionError):
        PID_PATH.unlink(missing_ok=True)
        return
    raise RuntimeError("برنامج المراقبة شغال بالفعل.")


async def monitor() -> None:
    setup_logging()
    config = read_config()
    employees = load_employees()
    db = open_database()
    restore_state(db, config)
    timezone = ZoneInfo(str(config.get("timezone", "Asia/Riyadh")))
    interval = max(30, min(60, int(config.get("poll_interval_seconds", 60))))
    consecutive_failures = 0

    DATA_DIR.mkdir(exist_ok=True)
    ensure_single_instance()
    PID_PATH.write_text(str(os.getpid()), encoding="ascii")
    HEALTH_STATE.update({"status": "starting", "employees": len(employees)})
    send_telegram(config, f"✅ مراقبة البصمة تعمل الآن\nعدد الموظفين: <b>{len(employees)}</b>\nالتحديث: كل {interval} ثانية")

    port = int(os.environ.get("PORT", "0") or 0)
    server = await asyncio.start_server(handle_http, "0.0.0.0", port) if port else None
    try:
        async with async_playwright() as playwright:
            browser = await launch_browser(playwright, config)
            context = await browser.new_context(
                locale="en-US",
                timezone_id="Asia/Riyadh",
                ignore_https_errors=True,
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            await context.add_init_script("Object.defineProperty(window, 'WebSocket', {value: undefined})")
            worker_count = 1
            pages = await asyncio.gather(*(prepare_page(context) for _ in range(worker_count)))
            groups = [employees[index::worker_count] for index in range(worker_count)]
            HEALTH_STATE["status"] = "running"

            while True:
                cycle_started = time.monotonic()
                now = datetime.now(timezone)
                overrides = load_schedule()
                results = await asyncio.gather(
                    *(
                        monitor_group(page, group, db, config, overrides, now)
                        for page, group in zip(pages, groups)
                    )
                )
                cycle_ok = all(results)

                if cycle_ok:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if consecutive_failures == 3:
                        send_telegram(config, "⚠️ تعذرت قراءة بعض سجلات البصمة لثلاث دورات متتالية. البرنامج سيواصل المحاولة تلقائيًا.")

                check_late_and_absent(db, config, employees, overrides, datetime.now(timezone))
                current = datetime.now(timezone)
                if report_due(db, config, current):
                    send_daily_report(db, config, employees, overrides, current)

                backup_state(db, config)
                HEALTH_STATE["last_cycle"] = current.isoformat()

                elapsed = time.monotonic() - cycle_started
                await asyncio.sleep(max(1, interval - elapsed))
    finally:
        HEALTH_STATE["status"] = "stopped"
        if server:
            server.close()
            await server.wait_closed()
        db.close()
        try:
            PID_PATH.unlink()
        except FileNotFoundError:
            pass


def stop_running_monitor() -> int:
    if not PID_PATH.exists():
        print("البرنامج غير شغال.")
        return 0
    try:
        pid = int(PID_PATH.read_text(encoding="ascii").strip())
        os.kill(pid, signal.SIGTERM)
        print("تم إيقاف المراقبة.")
        return 0
    except (ValueError, ProcessLookupError):
        PID_PATH.unlink(missing_ok=True)
        print("البرنامج غير شغال.")
        return 0
    except PermissionError:
        print("تعذر إيقاف البرنامج. أغلق نافذة المراقبة يدويًا.")
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    if args.stop:
        return stop_running_monitor()
    try:
        asyncio.run(monitor())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        setup_logging()
        logging.exception("Monitor stopped")
        print(f"توقف البرنامج: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
