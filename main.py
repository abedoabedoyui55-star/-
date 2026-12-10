#!/usr/bin/env python3
"""
🌟 بوت استضافة بوتات Telegram - النسخة المصححة والكاملة
المطوّر الأساسي: @banhi5

متطلبات التشغيل: Python 3.10+ ، aiogram 3.7+ ، aiosqlite
    pip install -r requirements.txt   (aiogram, aiosqlite, pymongo[srv], certifi, python-dotenv)
"""

import ast
import asyncio
import datetime as dt
import html
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from collections import defaultdict, deque
from pathlib import Path

import aiosqlite
try:
    from dotenv import load_dotenv
    load_dotenv()
    load_dotenv(Path(__file__).resolve().parent / "config.env")
except ImportError:
    pass

import persistence
import web_panel
import tg_control
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.filters import BaseFilter, Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

# =========================
# الإعدادات الأساسية
# =========================
# التوكن: من متغيرات البيئة إن وُجد، وإلا التوكن القديم نفسه
BOT_TOKEN = os.getenv("BOT_TOKEN", "9008146285:AAGxF23ZbwRbZNJvyNzfaCPtHogYkJDj1Ls").strip()
SUPER_ADMIN_ID = int(os.getenv("SUPER_ADMIN_ID", "8394163581"))

# مع سيرفر Bot API محلي (TELEGRAM_API_SERVER) يصبح حد الملفات 2GB بدل 20MB
TELEGRAM_API_SERVER = os.getenv("TELEGRAM_API_SERVER", "").strip()
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str((2000 if TELEGRAM_API_SERVER else 20) * 1024 * 1024)))
MAX_REQUIREMENTS_BYTES = int(os.getenv("MAX_REQUIREMENTS_BYTES", str(64 * 1024)))
MAX_LOG_BYTES = int(os.getenv("MAX_LOG_BYTES", str(2 * 1024 * 1024)))
MAX_ZIP_UNCOMPRESSED = int(os.getenv("MAX_ZIP_UNCOMPRESSED", str(50 * 1024 * 1024)))
MAX_ZIP_FILES = int(os.getenv("MAX_ZIP_FILES", "500"))
MAX_BOTS_PER_USER = int(os.getenv("MAX_BOTS_PER_USER", "5"))
ENFORCE_MEMORY_LIMIT = os.getenv("ENFORCE_MEMORY_LIMIT", "0") == "1"

# قنوات الاشتراك الإجباري الافتراضية (المعرف، الاسم الظاهر على الزر)
# ملاحظة: يجب أن يكون البوت مشرفاً في القناة ليتمكن من فحص الاشتراك
DEFAULT_FORCE_CHANNELS = [("@vhfd563", "القناة الرسمية")]

MONITOR_INTERVAL = 30          # ثانية بين كل فحص للمراقب
MAX_RESTARTS = 3               # أقصى عدد إعادة تشغيل تلقائي ...
RESTART_WINDOW = 600           # ... خلال هذه المدة (ثانية)
BUY_OPTIONS = [10, 25, 50, 100, 250]

BASE_DIR = Path(__file__).resolve().parent
# مجلد البيانات: على Railway اربط Volume على /data واضبط DATA_DIR=/data حتى لا تضيع الملفات عند كل نشر
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR = DATA_DIR / "uploaded_bots"
DB_PATH = DATA_DIR / "database.db"

# --- الحفظ الدائم في MongoDB Atlas (اختياري: بدون MONGO_URI يعمل البوت محلياً كما كان) ---
MONGO_URI = os.getenv("MONGO_URI", "mongodb+srv://nshr9018_db_user:Bot2026Pass77@cluster0.2l3t0ob.mongodb.net/").strip()
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "hosting_bot").strip() or "hosting_bot"
BACKUP_INTERVAL = max(15, int(os.getenv("BACKUP_INTERVAL", "60")))
_store = None
_backup_pending = False

TOKEN_RE = re.compile(r"^\d{6,15}:[A-Za-z0-9_-]{20,}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

_log_handlers = [logging.StreamHandler()]
try:
    from logging.handlers import RotatingFileHandler
    _log_handlers.append(RotatingFileHandler(DATA_DIR / "host.log", maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8"))
except OSError:
    pass
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=_log_handlers,
)

_running_processes: dict[int, subprocess.Popen] = {}
_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_restart_history: dict[int, deque] = defaultdict(deque)
_renew_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def _renew_lock(bot_id: int) -> asyncio.Lock:
    return _renew_locks[bot_id]
ACTIVE_STATUSES = ("running", "stopped", "approved", "crashed")
_pending_points: dict[int, str] = {}   # كود رابط النقاط المنتظِر انتهاء الاشتراك الإجباري


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def now_iso() -> str:
    return utcnow().isoformat()


def parse_dt(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value)
    except ValueError:
        return None


def is_expired(record) -> bool:
    exp = parse_dt(record["expires_at"])
    return bool(exp and exp <= utcnow())


def safe_filename(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:128]


def valid_main_file(name: str) -> bool:
    if not name or not name.endswith(".py") or name == ".py":
        return False
    return name == safe_filename(name)


def fmt_mb(mb) -> str:
    """عرض الحجم: 0 = بدون حد."""
    mb = int(mb or 0)
    if mb <= 0:
        return "♾️ بدون حد"
    return f"{mb // 1024}GB" if mb >= 1024 and mb % 1024 == 0 else (f"{mb / 1024:.1f}GB" if mb >= 1024 else f"{mb}MB")


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def parse_start_arg(text: str | None) -> str | None:
    parts = (text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else None


def tail_text(path: Path, n: int = 3000) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - n * 4))
            data = f.read()
        return data.decode("utf-8", "ignore")[-n:]
    except OSError:
        return ""


def append_log(path: Path, line: str):
    try:
        with path.open("a", encoding="utf-8", errors="ignore") as f:
            f.write(f"\n{line}\n")
    except OSError:
        pass


def trim_log(path: Path):
    try:
        size = path.stat().st_size
        if size <= MAX_LOG_BYTES:
            return
        keep = max(MAX_LOG_BYTES // 4, 1024)
        with path.open("r+b") as f:
            f.seek(size - keep)
            data = f.read()
            f.seek(0)
            f.write(data)
            f.truncate()
    except OSError:
        pass


# =========================
# قاعدة البيانات
# =========================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    points INTEGER NOT NULL DEFAULT 0,
    vip INTEGER NOT NULL DEFAULT 0,
    referred_by INTEGER,
    last_daily TEXT,
    joined_at TEXT,
    is_banned INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS admins (
    user_id INTEGER PRIMARY KEY,
    added_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS force_channels (
    chat_id TEXT PRIMARY KEY,
    title TEXT
);

CREATE TABLE IF NOT EXISTS bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    file_path TEXT,
    file_name TEXT,
    main_file TEXT,
    bot_name TEXT,
    bot_token TEXT,
    status TEXT DEFAULT 'pending',
    pid INTEGER,
    container_name TEXT,
    package_id INTEGER,
    price_points INTEGER NOT NULL DEFAULT 0,
    duration_days INTEGER NOT NULL DEFAULT 30,
    ram_mb INTEGER NOT NULL DEFAULT 256,
    cpu_percent INTEGER NOT NULL DEFAULT 50,
    disk_mb INTEGER NOT NULL DEFAULT 500,
    expires_at TEXT,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    price_points INTEGER NOT NULL,
    duration_days INTEGER NOT NULL DEFAULT 30,
    ram_mb INTEGER NOT NULL,
    cpu_percent INTEGER NOT NULL,
    disk_mb INTEGER NOT NULL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS points_links (
    code TEXT PRIMARY KEY,
    points INTEGER NOT NULL,
    max_uses INTEGER NOT NULL DEFAULT 1,
    used_count INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    created_by INTEGER,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS points_link_redemptions (
    code TEXT,
    user_id INTEGER,
    redeemed_at TEXT,
    PRIMARY KEY (code, user_id)
);

CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    points INTEGER NOT NULL,
    stars INTEGER NOT NULL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    action TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "daily_reward_enabled": "1",
    "daily_reward_amount": "5",
    "referral_reward": "10",
    "stars_per_point": "1",
    "dev_username": "banhi5",
    "bot_maintenance": "0",
}


def connect():
    return aiosqlite.connect(DB_PATH, timeout=30)


async def init_db():
    async with connect() as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.executescript(SCHEMA)
        await db.execute(
            "INSERT OR IGNORE INTO admins(user_id, added_at) VALUES(?, ?)",
            (SUPER_ADMIN_ID, now_iso()),
        )
        for key, value in DEFAULT_SETTINGS.items():
            await db.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (key, value)
            )
        # قنوات الاشتراك الإجباري الافتراضية: تُضاف مرة واحدة فقط (إذا حذفتها من لوحة الأدمن لا تعود)
        for chat_id, title in DEFAULT_FORCE_CHANNELS:
            flag = f"seeded_channel:{chat_id}"
            seeded = await (await db.execute("SELECT 1 FROM settings WHERE key=?", (flag,))).fetchone()
            if not seeded:
                await db.execute(
                    "INSERT OR IGNORE INTO force_channels(chat_id,title) VALUES(?,?)", (chat_id, title)
                )
                await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (flag, "1"))
        count = (await (await db.execute("SELECT COUNT(*) FROM packages")).fetchone())[0]
        if count == 0:
            await db.execute(
                "INSERT INTO packages(name, price_points, duration_days, ram_mb, cpu_percent, disk_mb, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                ("الباقة العادية", 5, 30, 256, 50, 500, now_iso()),
            )
        # إصلاح مسارات البوتات إذا تغيّر مكان مجلد البيانات (مثلاً بعد ربط Volume على Railway)
        up = str(UPLOADS_DIR.resolve())
        rows = await (await db.execute("SELECT id, file_path FROM bots WHERE file_path IS NOT NULL")).fetchall()
        for bid, fpath in rows:
            if fpath.startswith(up + os.sep):
                continue
            marker = "/uploaded_bots/"
            norm = fpath.replace("\\", "/")
            if marker in norm:
                new_path = UPLOADS_DIR / norm.split(marker, 1)[1]
                await db.execute("UPDATE bots SET file_path=? WHERE id=?", (str(new_path), bid))
        await db.commit()


async def is_admin(user_id: int) -> bool:
    if user_id == SUPER_ADMIN_ID:
        return True
    async with connect() as db:
        row = await (await db.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,))).fetchone()
        return row is not None


async def get_admin_ids() -> list[int]:
    async with connect() as db:
        rows = await (await db.execute("SELECT user_id FROM admins")).fetchall()
    ids = {r[0] for r in rows}
    ids.add(SUPER_ADMIN_ID)
    return list(ids)


class IsAdminFilter(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user_id = event.from_user.id if event.from_user else 0
        return await is_admin(user_id)


async def get_setting(key: str, default: str = "") -> str:
    async with connect() as db:
        row = await (await db.execute("SELECT value FROM settings WHERE key=?", (key,))).fetchone()
        return row[0] if row else default


async def get_int_setting(key: str, default: int) -> int:
    try:
        return int(float(await get_setting(key, str(default))))
    except (TypeError, ValueError):
        return default


async def set_setting(key: str, value: str):
    async with connect() as db:
        await db.execute(
            """INSERT INTO settings(key,value) VALUES(?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, value),
        )
        await db.commit()


async def get_or_create_user(user_id: int, username: str, referred_by: int | None):
    """يرجع (هل_جديد، هل_محظور، آيدي_المحيل_الصالح)"""
    async with connect() as db:
        row = await (await db.execute("SELECT is_banned FROM users WHERE user_id=?", (user_id,))).fetchone()
        if row:
            await db.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
            await db.commit()
            return False, bool(row[0]), None

        if referred_by == user_id:
            referred_by = None
        if referred_by is not None:
            exists = await (await db.execute("SELECT 1 FROM users WHERE user_id=?", (referred_by,))).fetchone()
            if not exists:
                referred_by = None

        cur = await db.execute(
            """INSERT OR IGNORE INTO users(user_id,username,points,vip,referred_by,joined_at,is_banned)
               VALUES(?,?,?,?,?,?,0)""",
            (user_id, username, 0, 0, referred_by, now_iso()),
        )
        await db.commit()
        if cur.rowcount != 1:
            return False, False, None
        return True, False, referred_by


async def get_user(user_id: int):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))).fetchone()


async def update_points(user_id: int, delta: int):
    async with connect() as db:
        await db.execute("UPDATE users SET points=MAX(0, points+?) WHERE user_id=?", (delta, user_id))
        await db.commit()


async def spend_points(user_id: int, amount: int) -> bool:
    """خصم ذري: ينجح فقط إذا كان الرصيد كافياً."""
    if amount <= 0:
        return True
    async with connect() as db:
        cur = await db.execute(
            "UPDATE users SET points=points-? WHERE user_id=? AND points>=?",
            (amount, user_id, amount),
        )
        await db.commit()
        return cur.rowcount == 1


async def claim_daily(user_id: int, amount: int) -> bool:
    today = utcnow().date().isoformat()
    async with connect() as db:
        cur = await db.execute(
            "UPDATE users SET points=points+?, last_daily=? "
            "WHERE user_id=? AND (last_daily IS NULL OR last_daily<>?)",
            (amount, today, user_id, today),
        )
        await db.commit()
        return cur.rowcount == 1


async def get_all_user_ids():
    async with connect() as db:
        rows = await (await db.execute("SELECT user_id FROM users WHERE is_banned=0")).fetchall()
        return [r[0] for r in rows]


async def add_force_channel(chat_id: str, title: str):
    async with connect() as db:
        await db.execute("INSERT OR REPLACE INTO force_channels(chat_id,title) VALUES(?,?)", (chat_id, title))
        await db.commit()


async def remove_force_channel(chat_id: str):
    async with connect() as db:
        await db.execute("DELETE FROM force_channels WHERE chat_id=?", (chat_id,))
        await db.commit()


async def list_force_channels():
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM force_channels ORDER BY title")).fetchall()


async def audit(user_id: int | None, action: str, details: str = ""):
    try:
        async with connect() as db:
            await db.execute(
                "INSERT INTO audit_log(user_id,action,details,created_at) VALUES(?,?,?,?)",
                (user_id, action[:100], details[:1000], now_iso()),
            )
            await db.commit()
    except Exception:
        logging.exception("audit failed")


async def create_bot_upload(user_id, file_path, file_name, main_file, bot_name,
                            bot_token, package_id, price_points, duration_days,
                            ram_mb, cpu_percent, disk_mb):
    async with connect() as db:
        cur = await db.execute(
            """INSERT INTO bots(
                user_id,file_path,file_name,main_file,bot_name,bot_token,status,
                package_id,price_points,duration_days,ram_mb,cpu_percent,disk_mb,created_at
            ) VALUES(?,?,?,?,?,?, 'pending',?,?,?,?,?,?,?)""",
            (user_id, str(file_path), file_name, main_file, bot_name, bot_token,
             package_id, price_points, duration_days, ram_mb, cpu_percent, disk_mb, now_iso()),
        )
        await db.commit()
        return cur.lastrowid


async def get_bot(bot_id: int):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM bots WHERE id=?", (bot_id,))).fetchone()


async def get_user_bots(user_id: int):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM bots WHERE user_id=? ORDER BY id DESC", (user_id,))).fetchall()


async def get_pending_bots():
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM bots WHERE status='pending' ORDER BY id ASC LIMIT 20")).fetchall()


async def get_bots_by_status(statuses):
    marks = ",".join("?" for _ in statuses)
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute(f"SELECT * FROM bots WHERE status IN ({marks})", tuple(statuses))).fetchall()


async def claim_pending_bot(bot_id: int, new_status: str) -> bool:
    """انتقال ذري من pending إلى حالة جديدة، ينجح مرة واحدة فقط (يمنع الضغط المزدوج)."""
    async with connect() as db:
        cur = await db.execute(
            "UPDATE bots SET status=? WHERE id=? AND status='pending'", (new_status, bot_id)
        )
        await db.commit()
        return cur.rowcount == 1


async def set_bot_status(bot_id: int, status: str, pid=None, container_name=None):
    async with connect() as db:
        await db.execute(
            "UPDATE bots SET status=?, pid=?, container_name=? WHERE id=?",
            (status, pid, container_name, bot_id),
        )
        await db.commit()


async def activate_bot(bot_id: int):
    record = await get_bot(bot_id)
    days = int(record["duration_days"] or 30)
    expires = (utcnow() + dt.timedelta(days=days)).isoformat()
    async with connect() as db:
        await db.execute(
            "UPDATE bots SET status='approved', expires_at=?, reminder_sent=0 WHERE id=?",
            (expires, bot_id),
        )
        await db.commit()
    return expires


async def extend_bot(bot_id: int):
    record = await get_bot(bot_id)
    days = int(record["duration_days"] or 30)
    base = max(parse_dt(record["expires_at"]) or utcnow(), utcnow())
    expires = (base + dt.timedelta(days=days)).isoformat()
    async with connect() as db:
        await db.execute(
            "UPDATE bots SET expires_at=?, reminder_sent=0, "
            "status=CASE WHEN status='expired' THEN 'stopped' ELSE status END WHERE id=?",
            (expires, bot_id),
        )
        await db.commit()
    return expires


async def mark_reminder_sent(bot_id: int):
    async with connect() as db:
        await db.execute("UPDATE bots SET reminder_sent=1 WHERE id=?", (bot_id,))
        await db.commit()


async def delete_bot_record(bot_id: int):
    async with connect() as db:
        await db.execute("DELETE FROM bots WHERE id=?", (bot_id,))
        await db.commit()


async def create_package(name, price_points, duration_days, ram_mb, cpu_percent, disk_mb):
    async with connect() as db:
        cur = await db.execute(
            """INSERT INTO packages
               (name,price_points,duration_days,ram_mb,cpu_percent,disk_mb,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (name, price_points, duration_days, ram_mb, cpu_percent, disk_mb, now_iso()),
        )
        await db.commit()
        return cur.lastrowid


async def list_packages():
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM packages ORDER BY price_points ASC")).fetchall()


async def get_package(package_id: int):
    async with connect() as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM packages WHERE id=?", (package_id,))).fetchone()


async def delete_package(package_id: int):
    async with connect() as db:
        await db.execute("DELETE FROM packages WHERE id=?", (package_id,))
        await db.commit()


async def create_points_link(code, points, max_uses, expires_at, created_by):
    async with connect() as db:
        await db.execute(
            """INSERT OR REPLACE INTO points_links
               (code, points, max_uses, used_count, expires_at, created_by, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (code, points, max_uses, 0, expires_at, created_by, now_iso()),
        )
        await db.commit()


async def redeem_points_link(code: str, user_id: int):
    """يرجع (الحالة، النقاط). الحالات: ok / notfound / expired / exhausted / used"""
    async with connect() as db:
        row = await (await db.execute(
            "SELECT points, max_uses, used_count, expires_at FROM points_links WHERE code=?", (code,)
        )).fetchone()
        if not row:
            return "notfound", 0
        points, max_uses, used_count, expires_at = row
        exp = parse_dt(expires_at)
        if exp and exp <= utcnow():
            return "expired", 0
        if max_uses and used_count >= max_uses:
            return "exhausted", 0

        cur = await db.execute(
            "INSERT OR IGNORE INTO points_link_redemptions(code,user_id,redeemed_at) VALUES(?,?,?)",
            (code, user_id, now_iso()),
        )
        if cur.rowcount != 1:
            await db.rollback()
            return "used", 0
        cur = await db.execute(
            "UPDATE points_links SET used_count=used_count+1 "
            "WHERE code=? AND (max_uses=0 OR used_count<max_uses)",
            (code,),
        )
        if cur.rowcount != 1:
            await db.rollback()
            return "exhausted", 0
        await db.execute("UPDATE users SET points=points+? WHERE user_id=?", (points, user_id))
        await db.commit()
        return "ok", points


async def credit_payment(charge_id: str, user_id: int, points: int, stars: int) -> bool:
    async with connect() as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO payments(charge_id,user_id,points,stars,created_at) VALUES(?,?,?,?,?)",
            (charge_id, user_id, points, stars, now_iso()),
        )
        if cur.rowcount != 1:
            await db.rollback()
            return False
        await db.execute("UPDATE users SET points=points+? WHERE user_id=?", (points, user_id))
        await db.commit()
        return True


# =========================
# مسارات الملفات
# =========================
def resolve_in_uploads(path_str) -> Path | None:
    if not path_str:
        return None
    try:
        p = Path(path_str).resolve()
        p.relative_to(UPLOADS_DIR.resolve())
        return p
    except (ValueError, OSError):
        return None


def bot_root_of(file_path: Path) -> Path:
    rel = file_path.resolve().relative_to(UPLOADS_DIR.resolve())
    return UPLOADS_DIR.resolve() / rel.parts[0]


def record_paths(record):
    """يرجع (الملف الرئيسي، مجلد البوت الجذر، ملف السجل) أو None إن كان المسار غير صالح."""
    fp = resolve_in_uploads(record["file_path"])
    if not fp:
        return None
    root = bot_root_of(fp)
    return fp, root, root / "bot.log"


# =========================
# البيئة الافتراضية والتثبيت الذكي للمكتبات
# =========================
LIB_MAP = {
    "telegram": "python-telegram-bot",
    "telebot": "pyTelegramBotAPI",
    "discord": "discord.py",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "PIL": "Pillow",
    "yaml": "PyYAML",
    "dateutil": "python-dateutil",
    "sklearn": "scikit-learn",
    "cv2": "opencv-python-headless",
    "Crypto": "pycryptodome",
    "jwt": "PyJWT",
    "psycopg2": "psycopg2-binary",
    "serial": "pyserial",
    "git": "GitPython",
    "magic": "python-magic",
    "dns": "dnspython",
}

SKIP_DIRS = {"venv", "__pycache__", "site-packages", ".git", "node_modules", "__MACOSX"}

FALLBACK_STDLIB = {
    "__future__", "abc", "argparse", "array", "ast", "asyncio", "base64", "binascii", "bisect",
    "builtins", "calendar", "collections", "configparser", "contextlib", "copy", "csv", "ctypes",
    "dataclasses", "datetime", "decimal", "difflib", "email", "enum", "errno", "fnmatch",
    "fractions", "functools", "gc", "getpass", "glob", "gzip", "hashlib", "heapq", "hmac", "html",
    "http", "importlib", "inspect", "io", "ipaddress", "itertools", "json", "locale", "logging",
    "math", "mimetypes", "multiprocessing", "operator", "os", "pathlib", "pickle", "platform",
    "pprint", "queue", "random", "re", "secrets", "select", "shlex", "shutil", "signal", "socket",
    "sqlite3", "ssl", "statistics", "string", "struct", "subprocess", "sys", "tempfile", "textwrap",
    "threading", "time", "timeit", "traceback", "types", "typing", "unicodedata", "unittest",
    "urllib", "uuid", "warnings", "weakref", "xml", "zipfile", "zlib", "zoneinfo",
}

REQ_LINE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?"
    r"(\s*(==|>=|<=|~=|!=|>|<)\s*[A-Za-z0-9.*+!_-]+"
    r"(\s*,\s*(==|>=|<=|~=|!=|>|<)\s*[A-Za-z0-9.*+!_-]+)*)?$"
)


def stdlib_names() -> set:
    return set(getattr(sys, "stdlib_module_names", FALLBACK_STDLIB))


# رابط مباشر: https://.../pkg.whl  أو  git+https://github.com/user/repo.git  أو  name @ https://...
URL_REQ_RE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9,._-]+\])?\s*@\s*)?(?:git\+)?https?://\S+$"
)


def local_req_path(line: str, base: Path | None, root: Path | None) -> Path | None:
    """مسار نسبي (مثل ./libs/mylib أو libs/pkg.whl) يجب أن يكون موجوداً وداخل مجلد البوت."""
    if base is None or root is None or not line:
        return None
    if line.startswith(("-", "~")) or "://" in line or re.search(r"\s", line):
        return None
    if Path(line).is_absolute():
        return None
    if "/" not in line and not line.endswith((".whl", ".zip", ".tar.gz")):
        return None  # اسم حزمة عادي، لا نخلطه بمجلد محلي بنفس الاسم
    try:
        target = (base / line).resolve()
        target.relative_to(root.resolve())
    except (ValueError, OSError):
        return None
    return target if target.exists() else None


def sanitize_requirements(text: str, base: Path | None = None, root: Path | None = None):
    """يقبل: أسماء الحزم والإصدارات، الروابط (http/https/git+https)، والمسارات النسبية داخل مجلد البوت.
    يرفض الخيارات (-r, --index-url, -e) والمسارات المطلقة أو الخارجة عن مجلد البوت."""
    good, bad = [], []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        ok = bool(REQ_LINE_RE.match(line) or URL_REQ_RE.match(line) or local_req_path(line, base, root))
        (good if ok else bad).append(line)
    return good, bad


def build_env(root: Path, token: str | None = None) -> dict:
    """بيئة نظيفة: لا تمرر أسرار المضيف إلى كود المستخدم."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(root),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        # دعم المتصفحات لبوتات المستخدمين (Selenium / Playwright)
        "PLAYWRIGHT_BROWSERS_PATH": str(DATA_DIR / "ms-playwright"),
        "SE_CACHE_PATH": str(DATA_DIR / "selenium-cache"),
        "CHROME_BIN": shutil.which("chromium") or "/usr/bin/chromium",
        "CHROMEDRIVER_PATH": shutil.which("chromedriver") or "/usr/bin/chromedriver",
    }
    if os.name == "nt":
        for k in ("SYSTEMROOT", "TEMP", "TMP", "COMSPEC", "PATHEXT"):
            if k in os.environ:
                env[k] = os.environ[k]
    if token is not None:
        env["BOT_TOKEN"] = token
    return env


def _run_logged(args, log_path: Path, timeout: int, env):
    with log_path.open("a", encoding="utf-8", errors="ignore") as log:
        try:
            return subprocess.run(
                args, stdout=log, stderr=subprocess.STDOUT,
                timeout=timeout, check=False, env=env,
            ).returncode
        except subprocess.TimeoutExpired:
            log.write("\n[System] انتهت مهلة الأمر.\n")
            return -1
        except Exception as exc:
            log.write(f"\n[System] فشل الأمر: {exc}\n")
            return -1


async def run_logged(args, log_path: Path, timeout: int = 900, env=None) -> int:
    return await asyncio.to_thread(_run_logged, args, log_path, timeout, env)


def collect_imports(run_dir: Path) -> set:
    imports, local = set(), set()
    count = 0
    for dirpath, dirnames, filenames in os.walk(run_dir):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        local.update(dirnames)
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            local.add(fn[:-3])
            count += 1
            if count > 200:
                continue
            p = Path(dirpath) / fn
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        imports.add(a.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imports.add(node.module.split(".")[0])
    return {i for i in imports if i not in local}


def _find_missing(python_bin: Path, modules: list, env) -> list:
    code = (
        "import importlib.util,sys\n"
        "print(' '.join(m for m in sys.argv[1:] if importlib.util.find_spec(m) is None))"
    )
    try:
        r = subprocess.run(
            [str(python_bin), "-c", code, *modules],
            capture_output=True, text=True, timeout=60, env=env,
        )
        return r.stdout.split()
    except Exception:
        return []


def venv_python(root: Path) -> Path:
    venv_dir = root / "venv"
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


async def pip_install(python_bin: Path, pkg: str, log_path: Path, env) -> bool:
    rc = await run_logged(
        [str(python_bin), "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", pkg],
        log_path, 600, env,
    )
    return rc == 0


async def auto_install_missing(python_bin: Path, run_dir: Path, log_path: Path, env):
    imports = await asyncio.to_thread(collect_imports, run_dir)
    stdlib = stdlib_names()
    candidates = sorted(
        i for i in imports if i and i.isidentifier() and not i.startswith("_") and i not in stdlib
    )
    if not candidates:
        return
    missing = await asyncio.to_thread(_find_missing, python_bin, candidates, env)
    if not missing:
        return
    packages = sorted({LIB_MAP.get(m, m) for m in missing})[:30]
    append_log(log_path, f"[System] تثبيت المكتبات المفقودة تلقائياً: {packages}")
    failed = []
    for pkg in packages:
        if not await pip_install(python_bin, pkg, log_path, env):
            failed.append(pkg)
    if failed:
        append_log(log_path, f"[System] فشل تثبيت: {failed} — راجع رسالة pip أعلاه (مثال شائع: مشكلة شهادات SSL أو لا يوجد اتصال إنترنت).")
        raise RuntimeError(f"فشل تثبيت المكتبات تلقائياً: {', '.join(failed)}")


async def ensure_environment(root: Path, run_dir: Path, log_path: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    venv_dir = root / "venv"
    python_bin = venv_python(root)

    if not python_bin.exists():
        if venv_dir.exists():
            await asyncio.to_thread(shutil.rmtree, venv_dir, True)
        append_log(log_path, "[System] إنشاء البيئة الافتراضية (venv)...")
        rc = await run_logged([sys.executable, "-m", "venv", str(venv_dir)], log_path, 300)
        if rc != 0 or not python_bin.exists():
            raise RuntimeError("فشل إنشاء البيئة الافتراضية (على Debian/Ubuntu ثبّت: python3-venv)")

    env = build_env(root)
    req_file = next((p for p in (run_dir / "requirements.txt", root / "requirements.txt") if p.exists()), None)
    marker = root / ".requirements_installed"

    if req_file and not marker.exists():
        if req_file.stat().st_size > MAX_REQUIREMENTS_BYTES:
            append_log(log_path, "[System] ملف requirements.txt كبير جداً وتم تجاهله.")
        else:
            good, bad = sanitize_requirements(
                req_file.read_text(encoding="utf-8", errors="ignore"), req_file.parent, root
            )
            if bad:
                append_log(log_path, f"[System] أسطر مرفوضة في requirements.txt: {bad[:10]}")
            ok = True
            if good:
                safe = root / "requirements.safe.txt"
                pip_lines = [
                    str(local_req_path(l, req_file.parent, root) or l) for l in good
                ]
                safe.write_text("\n".join(pip_lines) + "\n", encoding="utf-8")
                append_log(log_path, "[System] تثبيت requirements.txt داخل venv...")
                rc = await run_logged(
                    [str(python_bin), "-m", "pip", "install", "--no-cache-dir",
                     "--disable-pip-version-check", "-r", str(safe)],
                    log_path, 900, env,
                )
                ok = rc == 0
            if ok:
                try:
                    marker.write_text("ok", encoding="utf-8")
                except OSError:
                    pass
            else:
                append_log(log_path, "[System] فشل تثبيت requirements.txt — راجع رسالة pip أعلاه.")
                raise RuntimeError("فشل تثبيت المكتبات من requirements.txt، راجع سجل الأخطاء.")

    await auto_install_missing(python_bin, run_dir, log_path, env)
    await ensure_browsers(python_bin, log_path, env)
    return python_bin


async def ensure_browsers(python_bin: Path, log_path: Path, env: dict):
    """إذا كان البوت يستخدم Playwright: تنزيل متصفح Chromium المناسب لنسخته (مرة واحدة ومشترك بين كل البوتات)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            str(python_bin), "-c", "import importlib.metadata as m; print(m.version('playwright'))",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
        version = out.decode().strip()
    except Exception:
        return
    if proc.returncode != 0 or not version:
        return
    shared = Path(env["PLAYWRIGHT_BROWSERS_PATH"])
    marker = shared / f".installed_{version}"
    if marker.exists():
        return
    shared.mkdir(parents=True, exist_ok=True)
    append_log(log_path, f"[System] تنزيل متصفح Chromium لـ Playwright {version} (مرة واحدة فقط)...")
    rc = await run_logged([str(python_bin), "-m", "playwright", "install", "chromium"], log_path, 900, env)
    if rc == 0:
        marker.write_text("ok")
        append_log(log_path, "[System] ✅ المتصفح جاهز")


async def install_from_log_errors(record):
    """يقرأ آخر السجل ويثبت المكتبات التي ظهر فيها ModuleNotFoundError."""
    paths = record_paths(record)
    if not paths:
        return
    fp, root, log_path = paths
    python_bin = venv_python(root)
    if not python_bin.exists():
        return
    tail = tail_text(log_path, 6000)
    mods = {m.split(".")[0] for m in re.findall(r"No module named '([^']+)'", tail)}
    stdlib = stdlib_names()
    run_dir = fp.parent
    mods = {
        m for m in mods
        if m.isidentifier() and m not in stdlib
        and not (run_dir / m).exists() and not (run_dir / f"{m}.py").exists()
    }
    env = build_env(root)
    for m in sorted(mods)[:5]:
        append_log(log_path, f"[System] تثبيت مكتبة مفقودة من السجل: {m}")
        await pip_install(python_bin, LIB_MAP.get(m, m), log_path, env)


# =========================
# تشغيل وإيقاف البوتات
# =========================
def pid_matches(pid: int, file_path: str) -> bool:
    if os.name == "nt":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.exists():
        try:
            return file_path in cmdline.read_bytes().decode("utf-8", "ignore")
        except OSError:
            return True
    return True


def _signal_group(pid: int, sig):
    try:
        pgid = os.getpgid(pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


async def terminate_process(bot_id: int, pid, file_path: str):
    process = _running_processes.pop(bot_id, None)
    if os.name == "nt":
        if process and process.poll() is None:
            process.terminate()
            await asyncio.sleep(1)
            if process.poll() is None:
                process.kill()
        return
    target = process.pid if process else pid
    if not target:
        return
    target = int(target)

    def alive() -> bool:
        return process.poll() is None if process else pid_matches(target, file_path)

    if not alive():
        return
    _signal_group(target, signal.SIGTERM)
    for _ in range(10):
        await asyncio.sleep(0.5)
        if not alive():
            return
    _signal_group(target, signal.SIGKILL)
    if process:
        await asyncio.sleep(0.5)
        process.poll()


async def is_bot_alive(record) -> bool:
    process = _running_processes.get(record["id"])
    if process:
        return process.poll() is None
    pid = record["pid"]
    if not pid or not record["file_path"]:
        return False
    return pid_matches(int(pid), str(Path(record["file_path"]).resolve()))


def _limits_preexec(ram_mb: int, disk_mb: int):
    def fn():
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            if int(disk_mb or 0) > 0:
                fsize = max(int(disk_mb), 50) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
            if ENFORCE_MEMORY_LIMIT and int(ram_mb or 0) > 0:
                mem = max(int(ram_mb), 128) * 3 * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        except Exception:
            pass
    return fn


async def start_bot(bot_id: int):
    async with _locks[bot_id]:
        return await _start_bot_locked(bot_id)


async def _start_bot_locked(bot_id: int):
    record = await get_bot(bot_id)
    if not record:
        return False, "❌ البوت غير موجود."
    if record["status"] not in ("approved", "running", "stopped", "crashed"):
        return False, "⚠️ لا يمكن تشغيل البوت في حالته الحالية."
    if is_expired(record):
        return False, "⌛ انتهى اشتراك البوت، جدّد الاشتراك أولاً."
    if await is_bot_alive(record):
        if record["status"] != "running":
            await set_bot_status(bot_id, "running", record["pid"], None)
        return False, "⚠️ البوت يعمل بالفعل."

    paths = record_paths(record)
    if not paths or not paths[0].exists():
        return False, "❌ الملف الرئيسي غير موجود."
    file_path, root, log_path = paths
    run_dir = file_path.parent
    trim_log(log_path)

    try:
        python_bin = await ensure_environment(root, run_dir, log_path)
    except Exception as exc:
        return False, f"❌ خطأ أثناء تجهيز البيئة: {esc(exc)}"

    env = build_env(root, record["bot_token"] or "")
    kwargs = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
        kwargs["preexec_fn"] = _limits_preexec(record["ram_mb"], record["disk_mb"])

    log = open(log_path, "ab")
    try:
        log.write(f"\n[{now_iso()}] Starting bot process\n".encode())
        log.flush()
        process = subprocess.Popen(
            [str(python_bin), str(file_path)],
            cwd=str(run_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
    except Exception as exc:
        return False, f"❌ فشل تشغيل البوت: {esc(exc)}"
    finally:
        log.close()

    _running_processes[bot_id] = process
    await set_bot_status(bot_id, "running", process.pid, None)

    await asyncio.sleep(2)
    if process.poll() is not None:
        _running_processes.pop(bot_id, None)
        await set_bot_status(bot_id, "crashed", None, None)
        return False, "❌ توقف البوت فور تشغيله، راجع سجل الأخطاء."
    return True, "✅ تم تشغيل البوت بنجاح."


async def stop_bot(bot_id: int, new_status: str = "stopped"):
    async with _locks[bot_id]:
        record = await get_bot(bot_id)
        if not record:
            return False
        fpath = str(Path(record["file_path"]).resolve()) if record["file_path"] else ""
        await terminate_process(bot_id, record["pid"], fpath)
        await set_bot_status(bot_id, new_status, None, None)
        return True


async def remove_bot_dir(record):
    fp = resolve_in_uploads(record["file_path"])
    if not fp:
        logging.error("Refusing to delete path outside uploads: %s", record["file_path"])
        return
    root = bot_root_of(fp)
    if root == UPLOADS_DIR.resolve():
        return
    if root.exists():
        await asyncio.to_thread(shutil.rmtree, root, True)


async def delete_bot_files(bot_id: int):
    record = await get_bot(bot_id)
    if not record:
        return
    async with _locks[bot_id]:
        fpath = str(Path(record["file_path"]).resolve()) if record["file_path"] else ""
        await terminate_process(bot_id, record["pid"], fpath)
    await remove_bot_dir(record)


async def notify(bot: Bot, user_id: int, text: str, markup=None):
    try:
        await bot.send_message(user_id, text, reply_markup=markup)
    except Exception:
        pass


async def handle_crash(bot: Bot, record):
    bot_id = record["id"]
    history = _restart_history[bot_id]
    now_ts = time.monotonic()
    while history and now_ts - history[0] > RESTART_WINDOW:
        history.popleft()
    if len(history) >= MAX_RESTARTS:
        _running_processes.pop(bot_id, None)
        await set_bot_status(bot_id, "crashed", None, None)
        history.clear()
        await notify(
            bot, record["user_id"],
            f"⚠️ توقف بوتك «{esc(record['bot_name'])}» عدة مرات متتالية، "
            f"تم إيقافه تلقائياً. راجع سجل الأخطاء ثم شغّله يدوياً.",
        )
        return
    history.append(now_ts)
    await install_from_log_errors(record)
    ok, msg = await start_bot(bot_id)
    if not ok:
        current = await get_bot(bot_id)
        if current and current["status"] == "running":
            await set_bot_status(bot_id, "crashed", None, None)
        await notify(
            bot, record["user_id"],
            f"⚠️ فشلت إعادة التشغيل التلقائية لبوتك «{esc(record['bot_name'])}».\n{msg}\n"
            f"راجع سجل الأخطاء ثم شغّله يدوياً.",
        )


async def monitor_tick(bot: Bot):
    records = await get_bots_by_status(ACTIVE_STATUSES)
    now = utcnow()
    for r in records:
        exp = parse_dt(r["expires_at"])
        if exp and exp <= now:
            await stop_bot(r["id"], "expired")
            await notify(
                bot, r["user_id"],
                f"⌛ انتهى اشتراك بوتك «{esc(r['bot_name'])}» وتم إيقافه. "
                f"يمكنك تجديده من «بوتاتي المرفوعة».",
            )
            continue
        if exp and not r["reminder_sent"] and exp - now <= dt.timedelta(hours=24):
            await mark_reminder_sent(r["id"])
            await notify(bot, r["user_id"], f"⏰ تنبيه: سينتهي اشتراك بوتك «{esc(r['bot_name'])}» خلال 24 ساعة.")
        if r["status"] == "running":
            if not await is_bot_alive(r):
                await handle_crash(bot, r)
            else:
                paths = record_paths(r)
                if paths:
                    trim_log(paths[2])


async def process_monitor_worker(bot: Bot):
    while True:
        await asyncio.sleep(MONITOR_INTERVAL)
        try:
            await monitor_tick(bot)
        except Exception:
            logging.exception("monitor error")


async def resume_running_bots():
    """بعد إعادة تشغيل المدير: أعد تشغيل البوتات التي كانت تعمل."""
    for r in await get_bots_by_status(("running",)):
        try:
            if not await is_bot_alive(r):
                ok, msg = await start_bot(r["id"])
                logging.info("resume bot %s: %s", r["id"], msg)
        except Exception:
            logging.exception("resume failed")


# =========================
# واجهة الأزرار
# =========================
def kb(rows):
    markup = []
    for row in rows:
        line = []
        for text, data in row:
            if data.startswith(("http://", "https://")):
                line.append(InlineKeyboardButton(text=text, url=data))
            else:
                line.append(InlineKeyboardButton(text=text, callback_data=data))
        markup.append(line)
    return InlineKeyboardMarkup(inline_keyboard=markup)


def user_menu(dev_username: str, admin: bool = False):
    rows = [
        [("🟢 رفع بوت (.py)", "user_upload_bot"), ("📦 رفع ملف مضغوط (.zip)", "user_upload_zip")],
        [("🔵 بوتاتي المرفوعة", "user_my_bots"), ("🎁 الهدية اليومية", "user_daily")],
        [("ℹ️ معلومات الحساب", "user_profile"), ("👥 نظام الإحالة", "user_referral")],
        [("🟢 شحن النقاط", "user_buy_points")],
        [("🌐 لوحة التحكم (المتصفح)", "web_panel")],
    ]
    if dev_username:
        rows.append([("🔴 تواصل مع المطور", f"https://t.me/{dev_username}")])
    if admin:
        rows.append([("🛠 لوحة الإدارة", "admin_menu")])
    return kb(rows)


def back_user():
    return kb([[("🔙 العودة للقائمة الرئيسية", "user_menu")]])


def admin_menu(maintenance: bool = False):
    maint = "🔧 الصيانة: مفعّلة ✅" if maintenance else "🔧 الصيانة: متوقفة ⛔"
    return kb([
        [("📢 إذاعة عامة", "admin_broadcast"), ("📥 الطلبات المعلقة", "admin_pending_bots")],
        [("📦 إدارة الباقات", "admin_packages"), ("👑 إدارة المشرفين", "admin_manage_admins")],
        [("📌 إضافة قناة إجبارية", "admin_add_channel"), ("🗑 إزالة قناة إجبارية", "admin_remove_channel")],
        [("🎁 إعدادات الهدية اليومية", "admin_daily_settings"), ("👥 مكافأة الإحالة", "admin_set_referral_price")],
        [("⭐ سعر النقاط (Stars)", "admin_set_points_price"), ("🔗 رابط هدية نقاط", "admin_create_points_link")],
        [("➕ منح نقاط", "admin_give_points"), ("➖ خصم نقاط مستخدم", "admin_deduct_points")],
        [("🚫 حظر / فك حظر مستخدم", "admin_ban_user"), ("⚙️ تعديل المطور", "admin_set_dev")],
        [("📊 إحصائيات السيرفر", "admin_stats"), (maint, "admin_toggle_maint")],
        [("🔙 العودة للقائمة الرئيسية", "user_menu")],
    ])


def back_admin():
    return kb([[("🔙 العودة لوحة التحكم", "admin_menu")]])


async def admin_menu_markup():
    return admin_menu(await get_setting("bot_maintenance", "0") == "1")


def package_select(packages):
    rows = [
        [(f"📦 {p['name']} | 💰 {p['price_points']} نقطة | ⏳ {p['duration_days']} يوم | 💾 {fmt_mb(p['disk_mb'])}", f"select_package:{p['id']}")]
        for p in packages
    ]
    rows.append([("🔙 رجوع", "user_menu")])
    return kb(rows)


STATUS_EMOJI = {"running": "🟢", "stopped": "🔴", "approved": "🟡", "pending": "⏳",
                "crashed": "⚠️", "expired": "⌛", "rejected": "❌"}
STATUS_LABELS = {
    "pending": "⏳ بانتظار الموافقة",
    "approved": "🟡 جاهز للتشغيل",
    "running": "🟢 يعمل",
    "stopped": "🔴 متوقف",
    "crashed": "⚠️ متوقف بسبب خطأ",
    "expired": "⌛ منتهي الاشتراك",
    "rejected": "❌ مرفوض",
}


def my_bots_kb(bots):
    rows = [
        [(f"{STATUS_EMOJI.get(b['status'], '❔')} {b['bot_name']}", f"bot_manage:{b['id']}")]
        for b in bots
    ]
    rows.append([("🔙 رجوع", "user_menu")])
    return kb(rows)


def bot_manage_kb(record):
    s, i = record["status"], record["id"]
    rows = []
    if s == "running":
        rows.append([("🔴 إيقاف التشغيل", f"bot_stop:{i}"), ("🔄 إعادة تشغيل", f"bot_restart:{i}")])
    elif s in ("stopped", "approved", "crashed"):
        rows.append([("🟢 تشغيل البوت", f"bot_start:{i}")])
    if s in ACTIVE_STATUSES:
        rows.append([("✏️ تعديل الكود", f"bot_edit_code:{i}"), ("📦 تعديل المكتبات", f"bot_edit_req:{i}")])
        rows.append([("📄 سجل الأخطاء", f"bot_log:{i}"), ("🌐 إدارة من المتصفح", "web_panel")])
    if s in ACTIVE_STATUSES or s == "expired":
        rows.append([("♻️ تجديد الاشتراك", f"bot_renew:{i}")])
    rows.append([("🗑 حذف نهائي", f"bot_delete:{i}")])
    rows.append([("🔙 بوتاتي", "user_my_bots")])
    return kb(rows)


def bot_panel_text(record, note: str = "") -> str:
    lines = [
        f"🤖 <b>{esc(record['bot_name'])}</b>",
        f"الحالة: {STATUS_LABELS.get(record['status'], esc(record['status']))}",
    ]
    exp = parse_dt(record["expires_at"])
    if exp:
        left = exp - utcnow()
        if left.total_seconds() > 0:
            lines.append(f"⏳ المتبقي: {left.days} يوم و {left.seconds // 3600} ساعة")
        else:
            lines.append("⌛ الاشتراك منتهي")
    lines.append(f"📊 الموارد: RAM {record['ram_mb']}MB | CPU {record['cpu_percent']}% | قرص {fmt_mb(record['disk_mb'])}")
    if note:
        lines.append("\n" + note)
    return "\n".join(lines)


def approval_kb(bot_id):
    return kb([
        [("✅ قبول الموافقة", f"approve_bot:{bot_id}"), ("❌ رفض الطلب", f"reject_bot:{bot_id}")],
        [("📄 عرض الملف", f"view_bot_file:{bot_id}")],
    ])


def package_admin_kb(packages):
    rows = [
        [(f"📦 {p['name']} ({p['price_points']} نقطة - {p['duration_days']} يوم - 💾 {fmt_mb(p['disk_mb'])})", f"package_view:{p['id']}")]
        for p in packages
    ]
    rows.append([("➕ إضافة باقة جديدة", "admin_add_package")])
    rows.append([("🔙 العودة لوحة التحكم", "admin_menu")])
    return kb(rows)


async def safe_edit(callback: CallbackQuery, text: str, markup=None):
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            try:
                await callback.message.answer(text, reply_markup=markup)
            except Exception:
                pass
    except Exception:
        pass
    try:
        await callback.answer()
    except Exception:
        pass


def cb_id(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        return None


async def owned_bot(callback: CallbackQuery):
    bot_id = cb_id(callback)
    rec = await get_bot(bot_id) if bot_id is not None else None
    if not rec or rec["user_id"] != callback.from_user.id:
        await callback.answer("❌ غير متاح.", show_alert=True)
        return None
    return rec


# =========================
# حالات المحادثة
# =========================
class AdminStates(StatesGroup):
    waiting_broadcast = State()
    waiting_channel_add = State()
    waiting_daily_amount = State()
    waiting_referral_price = State()
    waiting_points_price = State()
    waiting_link_points = State()
    waiting_link_uses = State()
    waiting_link_days = State()
    waiting_package_name = State()
    waiting_package_price = State()
    waiting_package_days = State()
    waiting_package_limits = State()
    waiting_give_user = State()
    waiting_give_amount = State()
    waiting_deduct_user = State()
    waiting_deduct_amount = State()
    waiting_ban_user = State()
    waiting_dev_username = State()
    waiting_add_admin_id = State()
    waiting_remove_admin_id = State()
    waiting_import_users = State()


class UserStates(StatesGroup):
    waiting_package = State()
    waiting_bot_name = State()
    waiting_bot_token = State()
    waiting_main_filename = State()
    waiting_bot_file = State()
    waiting_zip_file = State()
    waiting_edit_code_content = State()
    waiting_edit_req_content = State()


# =========================
# وسيط الصلاحيات: تسجيل المستخدم، الحظر، الصيانة، الاشتراك الإجباري، الإحالة
# =========================
async def unjoined_channels(bot: Bot, uid: int):
    result = []
    for ch in await list_force_channels():
        try:
            member = await bot.get_chat_member(ch["chat_id"], uid)
            if member.status in ("left", "kicked"):
                result.append(ch)
            elif member.status == "restricted" and not getattr(member, "is_member", True):
                result.append(ch)
        except Exception as exc:
            logging.warning("تعذر فحص القناة %s: %s", ch["chat_id"], exc)
    return result


async def channel_url(bot: Bot, chat_id: str) -> str | None:
    if chat_id.startswith("@"):
        return f"https://t.me/{chat_id[1:]}"
    try:
        chat = await bot.get_chat(chat_id)
        if chat.username:
            return f"https://t.me/{chat.username}"
        if chat.invite_link:
            return chat.invite_link
    except Exception:
        pass
    return None


class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        tg_user = event.from_user
        if tg_user is None:
            return await handler(event, data)
        if isinstance(event, Message) and event.chat.type != "private":
            return None

        bot: Bot = data["bot"]
        uid = tg_user.id

        referred_by = None
        if isinstance(event, Message) and event.text and event.text.startswith("/start"):
            arg = parse_start_arg(event.text)
            if arg and arg.startswith("ref_") and arg[4:].isdigit():
                referred_by = int(arg[4:])

        is_new, is_banned, referrer = await get_or_create_user(
            uid, tg_user.username or tg_user.full_name, referred_by
        )
        if is_new and referrer:
            reward = await get_int_setting("referral_reward", 10)
            if reward > 0:
                await update_points(referrer, reward)
                await notify(bot, referrer, f"🎉 انضم صديق عبر رابطك! حصلت على {reward} نقطة.")

        # لا نعطل تأكيد الدفع أبداً حتى لا تضيع نقاط من دفع
        if isinstance(event, Message) and event.successful_payment:
            return await handler(event, data)
        if await is_admin(uid):
            return await handler(event, data)

        if is_banned:
            if isinstance(event, CallbackQuery):
                await event.answer("🚫 تم حظرك.", show_alert=True)
            else:
                await event.answer("🚫 تم حظرك.")
            return None

        if await get_setting("bot_maintenance", "0") == "1":
            text = "🛠 البوت في وضع الصيانة حالياً، حاول لاحقاً."
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            else:
                await event.answer(text)
            return None

        missing = await unjoined_channels(bot, uid)
        if missing:
            if isinstance(event, Message) and event.text and event.text.startswith("/start"):
                pend = parse_start_arg(event.text)
                if pend and pend.startswith("points_"):
                    _pending_points[uid] = pend[len("points_"):]
            rows = []
            for ch in missing:
                url = await channel_url(bot, ch["chat_id"])
                if url:
                    rows.append([(f"📢 {ch['title'] or ch['chat_id']}", url)])
            rows.append([("✅ تحققت من الاشتراك", "check_sub")])
            if isinstance(event, CallbackQuery):
                await event.answer()
            await bot.send_message(
                uid, "📌 يجب الاشتراك في القنوات التالية لاستخدام البوت، ثم اضغط «تحققت من الاشتراك»:",
                reply_markup=kb(rows),
            )
            return None

        return await handler(event, data)


# =========================
# راوتر الأدمن
# =========================
admin_router = Router()
admin_router.message.filter(IsAdminFilter())
admin_router.callback_query.filter(IsAdminFilter())


def parse_positive_int(text: str | None) -> int | None:
    t = (text or "").strip()
    return int(t) if t.isdigit() else None


@admin_router.message(Command("admin"))
async def admin_cmd(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🛠 <b>لوحة التحكم الاحترافية للإدارة العليا:</b>", reply_markup=await admin_menu_markup())


@admin_router.message(StateFilter(AdminStates), F.text.startswith("/"))
async def admin_cancel_on_command(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("✅ أُلغيت العملية الحالية. أرسل /admin أو /start.")


@admin_router.callback_query(F.data == "admin_menu")
async def admin_menu_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(callback, "🛠 <b>لوحة التحكم الاحترافية للإدارة العليا:</b>", await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_toggle_maint")
async def admin_toggle_maint(callback: CallbackQuery):
    new = "0" if await get_setting("bot_maintenance", "0") == "1" else "1"
    await set_setting("bot_maintenance", new)
    await audit(callback.from_user.id, "maintenance", new)
    await safe_edit(callback, "🛠 <b>لوحة التحكم الاحترافية للإدارة العليا:</b>", await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_stats")
async def admin_stats_cb(callback: CallbackQuery):
    async with connect() as db:
        users_count = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        bots_count = (await (await db.execute("SELECT COUNT(*) FROM bots")).fetchone())[0]
        running_bots = (await (await db.execute("SELECT COUNT(*) FROM bots WHERE status='running'")).fetchone())[0]
        pending_bots = (await (await db.execute("SELECT COUNT(*) FROM bots WHERE status='pending'")).fetchone())[0]
        admins_count = (await (await db.execute("SELECT COUNT(*) FROM admins")).fetchone())[0]
    await safe_edit(
        callback,
        f"📊 <b>إحصائيات السيرفر:</b>\n👥 المستخدمون: <code>{users_count}</code>\n"
        f"👑 المشرفون: <code>{admins_count}</code>\n🤖 إجمالي البوتات: <code>{bots_count}</code>\n"
        f"🟢 البوتات العاملة: <code>{running_bots}</code>\n⏳ طلبات معلقة: <code>{pending_bots}</code>",
        back_admin(),
    )


async def daily_settings_view():
    enabled = await get_setting("daily_reward_enabled", "1") == "1"
    amount = await get_setting("daily_reward_amount", "5")
    text = (
        f"🎁 الهدية اليومية: {'مفعّلة ✅' if enabled else 'معطّلة ⛔'}\n"
        f"المبلغ الحالي: <b>{esc(amount)}</b> نقطة\n\n"
        "أرسل عدد النقاط الجديد (أكبر من صفر)، أو استخدم الزر لتفعيل/تعطيل الهدية:"
    )
    markup = kb([
        [("⛔ تعطيل الهدية اليومية" if enabled else "✅ تفعيل الهدية اليومية", "admin_toggle_daily")],
        [("🔙 العودة لوحة التحكم", "admin_menu")],
    ])
    return text, markup


@admin_router.callback_query(F.data == "admin_daily_settings")
async def admin_daily_settings_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_daily_amount)
    text, markup = await daily_settings_view()
    await safe_edit(callback, text, markup)


@admin_router.callback_query(F.data == "admin_toggle_daily")
async def admin_toggle_daily(callback: CallbackQuery, state: FSMContext):
    new = "0" if await get_setting("daily_reward_enabled", "1") == "1" else "1"
    await set_setting("daily_reward_enabled", new)
    await audit(callback.from_user.id, "toggle_daily", new)
    await state.set_state(AdminStates.waiting_daily_amount)
    text, markup = await daily_settings_view()
    await safe_edit(callback, text, markup)


@admin_router.message(AdminStates.waiting_daily_amount, F.text)
async def admin_daily_amount_save(message: Message, state: FSMContext):
    value = parse_positive_int(message.text)
    if not value:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من صفر (لإيقاف الهدية استخدم زر التعطيل).")
        return
    await set_setting("daily_reward_amount", str(value))
    await state.clear()
    await message.answer("✅ تم التحديث بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_set_referral_price")
async def admin_set_referral_price_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_referral_price)
    current = await get_setting("referral_reward", "10")
    await safe_edit(callback, f"👥 مكافأة الإحالة الحالية: <b>{esc(current)}</b> نقطة\nأرسل القيمة الجديدة:", back_admin())


@admin_router.message(AdminStates.waiting_referral_price, F.text)
async def admin_referral_price_save(message: Message, state: FSMContext):
    value = parse_positive_int(message.text)
    if value is None:
        await message.answer("⚠️ أدخل رقماً صحيحاً.")
        return
    await set_setting("referral_reward", str(value))
    await state.clear()
    await message.answer("✅ تم التحديث بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_set_points_price")
async def admin_set_points_price_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_points_price)
    current = await get_setting("stars_per_point", "1")
    await safe_edit(callback, f"⭐ سعر النقطة الحالي (نجوم لكل نقطة): <b>{esc(current)}</b>\nأرسل السعر الجديد:", back_admin())


@admin_router.message(AdminStates.waiting_points_price, F.text)
async def admin_points_price_save(message: Message, state: FSMContext):
    try:
        rate = float(message.text.strip())
        if rate <= 0 or not math.isfinite(rate):
            raise ValueError()
    except ValueError:
        await message.answer("⚠️ أدخل رقماً صحيحاً أو عشرياً أكبر من صفر.")
        return
    await set_setting("stars_per_point", str(rate))
    await state.clear()
    await message.answer("✅ تم التحديث بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_manage_admins")
async def admin_manage_admins_cb(callback: CallbackQuery):
    ids = await get_admin_ids()
    txt = "👑 <b>قائمة المشرفين المعتمدين:</b>\n" + "".join(f"• <code>{i}</code>\n" for i in ids)
    await safe_edit(callback, txt, kb([
        [("➕ إضافة مشرف", "admin_add_admin")],
        [("🗑 إزالة مشرف", "admin_remove_admin")],
        [("🔙 العودة", "admin_menu")],
    ]))


@admin_router.callback_query(F.data == "admin_add_admin")
async def admin_add_admin_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_add_admin_id)
    await safe_edit(callback, "👑 أرسل آيدي (ID) المشرف الجديد:", back_admin())


@admin_router.message(AdminStates.waiting_add_admin_id, F.text)
async def admin_add_admin_save(message: Message, state: FSMContext):
    uid = parse_positive_int(message.text)
    if uid is None:
        await message.answer("⚠️ أدخل آيدي صحيح.")
        return
    async with connect() as db:
        await db.execute("INSERT OR IGNORE INTO admins(user_id, added_at) VALUES(?, ?)", (uid, now_iso()))
        await db.commit()
    await audit(message.from_user.id, "add_admin", str(uid))
    await state.clear()
    await message.answer("✅ تمت إضافة المشرف بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_remove_admin")
async def admin_remove_admin_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_remove_admin_id)
    await safe_edit(callback, "🗑 أرسل آيدي المشرف المراد إزالته:", back_admin())


@admin_router.message(AdminStates.waiting_remove_admin_id, F.text)
async def admin_remove_admin_save(message: Message, state: FSMContext):
    uid = parse_positive_int(message.text)
    if uid is None:
        await message.answer("⚠️ أدخل آيدي صحيح.")
        return
    if uid == SUPER_ADMIN_ID:
        await message.answer("⚠️ لا يمكنك إزالة السوبر أدمن الأساسي.")
        return
    async with connect() as db:
        await db.execute("DELETE FROM admins WHERE user_id=?", (uid,))
        await db.commit()
    await audit(message.from_user.id, "remove_admin", str(uid))
    await state.clear()
    await message.answer("✅ تمت الإزالة بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_create_points_link")
async def admin_points_link_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_link_points)
    await safe_edit(callback, "🎁 أرسل عدد النقاط للرابط:", back_admin())


@admin_router.message(AdminStates.waiting_link_points, F.text)
async def admin_link_points(message: Message, state: FSMContext):
    value = parse_positive_int(message.text)
    if not value:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من صفر.")
        return
    await state.update_data(points=value)
    await state.set_state(AdminStates.waiting_link_uses)
    await message.answer("👥 أرسل أقصى عدد استخدامات (أو 0 لغير محدود):")


@admin_router.message(AdminStates.waiting_link_uses, F.text)
async def admin_link_uses(message: Message, state: FSMContext):
    value = parse_positive_int(message.text)
    if value is None:
        await message.answer("⚠️ أدخل رقماً صحيحاً.")
        return
    await state.update_data(max_uses=value)
    await state.set_state(AdminStates.waiting_link_days)
    await message.answer("⏳ أرسل الصلاحية بالأيام (أو 0 لدائم):")


@admin_router.message(AdminStates.waiting_link_days, F.text)
async def admin_link_days(message: Message, state: FSMContext, bot: Bot):
    days = parse_positive_int(message.text)
    if days is None:
        await message.answer("⚠️ أدخل رقماً صحيحاً.")
        return
    data = await state.get_data()
    expires_at = (utcnow() + dt.timedelta(days=days)).isoformat() if days > 0 else None
    code = uuid.uuid4().hex[:12]
    await create_points_link(code, data["points"], data["max_uses"], expires_at, message.from_user.id)
    await audit(message.from_user.id, "create_link", f"{code}:{data['points']}")
    me = await bot.get_me()
    await state.clear()
    await message.answer(
        f"✅ <b>تم إنشاء الرابط:</b>\n<code>https://t.me/{me.username}?start=points_{code}</code>",
        reply_markup=await admin_menu_markup(),
    )


@admin_router.callback_query(F.data == "admin_set_dev")
async def admin_set_dev_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_dev_username)
    await safe_edit(callback, "⚙️ أرسل معرف المطور الجديد (بدون @):", back_admin())


@admin_router.message(AdminStates.waiting_dev_username, F.text)
async def admin_set_dev_save(message: Message, state: FSMContext):
    username = message.text.strip().lstrip("@")
    if not USERNAME_RE.match(username):
        await message.answer("⚠️ معرف غير صالح (حروف إنجليزية وأرقام و _ فقط).")
        return
    await set_setting("dev_username", username)
    await state.clear()
    await message.answer(f"✅ تم التحديث إلى @{esc(username)}", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_add_channel")
async def admin_add_channel_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_channel_add)
    await safe_edit(
        callback,
        "📌 أرسل معرف القناة الإجبارية أو رابطها.\n"
        "الأمثلة: <code>@channel</code> أو <code>t.me/channel</code> أو <code>-100123456789</code>\n"
        "⚠️ يجب أن يكون البوت مشرفاً في القناة ليتمكن من فحص الاشتراك.",
        back_admin(),
    )


def normalize_channel(text: str) -> str:
    """يقبل: @name أو name أو رابط t.me/name أو آيدي رقمي (-100...)."""
    t = text.strip()
    m = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})/?$", t)
    if m:
        return "@" + m.group(1)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", t):
        return "@" + t
    return t


@admin_router.message(AdminStates.waiting_channel_add, F.text)
async def admin_add_channel(message: Message, state: FSMContext, bot: Bot):
    cid = normalize_channel(message.text)
    try:
        chat = await bot.get_chat(cid)
        member = await bot.get_chat_member(chat.id, bot.id)
    except Exception:
        await message.answer(
            "❌ تعذر الوصول للقناة. تأكد من المعرف وأن البوت مشرف فيها، ثم أعد المحاولة.\n"
            "للقنوات الخاصة (رابط يبدأ بـ +) أرسل الآيدي الرقمي مثل <code>-1001234567890</code>."
        )
        return
    if member.status not in ("administrator", "creator"):
        await message.answer(
            "⚠️ البوت موجود في القناة لكنه <b>ليس مشرفاً</b>، ولا يستطيع فحص اشتراك الأعضاء.\n"
            "ارفعه مشرفاً في القناة ثم أرسل المعرف مرة أخرى."
        )
        return
    stored_id = cid if cid.startswith("@") else str(chat.id)
    await add_force_channel(stored_id, chat.title or cid)
    await state.clear()
    await message.answer("✅ تمت إضافة القناة بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_remove_channel")
async def admin_remove_channel_cb(callback: CallbackQuery):
    channels = await list_force_channels()
    if not channels:
        await callback.answer("لا توجد قنوات.", show_alert=True)
        return
    rows = [[(f"🗑 {c['title'] or c['chat_id']}", f"admin_rmch:{c['chat_id']}")] for c in channels]
    rows.append([("🔙 العودة لوحة التحكم", "admin_menu")])
    await safe_edit(callback, "🗑 اختر القناة المراد حذفها:", kb(rows))


@admin_router.callback_query(F.data.startswith("admin_rmch:"))
async def admin_remove_channel_do(callback: CallbackQuery):
    await remove_force_channel(callback.data.split(":", 1)[1])
    channels = await list_force_channels()
    if not channels:
        await safe_edit(callback, "✅ تم الحذف. لا توجد قنوات إجبارية الآن.", back_admin())
        return
    rows = [[(f"🗑 {c['title'] or c['chat_id']}", f"admin_rmch:{c['chat_id']}")] for c in channels]
    rows.append([("🔙 العودة لوحة التحكم", "admin_menu")])
    await safe_edit(callback, "✅ تم الحذف.\n🗑 اختر قناة أخرى للحذف:", kb(rows))


@admin_router.callback_query(F.data == "admin_packages")
async def admin_packages_cb(callback: CallbackQuery):
    packages = await list_packages()
    await safe_edit(callback, "📦 إدارة باقات الاستضافة:", package_admin_kb(packages))


@admin_router.callback_query(F.data == "admin_add_package")
async def admin_add_package_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_package_name)
    await safe_edit(callback, "📦 أرسل اسم الباقة الجديدة:", back_admin())


@admin_router.message(AdminStates.waiting_package_name, F.text)
async def admin_pkg_name(message: Message, state: FSMContext):
    await state.update_data(name=message.text.strip()[:40])
    await state.set_state(AdminStates.waiting_package_price)
    await message.answer("💰 أرسل سعر الباقة بالنقاط:")


@admin_router.message(AdminStates.waiting_package_price, F.text)
async def admin_pkg_price(message: Message, state: FSMContext):
    value = parse_positive_int(message.text)
    if value is None:
        await message.answer("⚠️ أدخل رقماً صحيحاً.")
        return
    await state.update_data(price=value)
    await state.set_state(AdminStates.waiting_package_days)
    await message.answer("📅 أرسل مدة الباقة بالأيام:")


@admin_router.message(AdminStates.waiting_package_days, F.text)
async def admin_pkg_days(message: Message, state: FSMContext):
    value = parse_positive_int(message.text)
    if not value:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من صفر.")
        return
    await state.update_data(days=value)
    await state.set_state(None)  # نُبقي البيانات، والاختيار يكمل بالأزرار
    await message.answer("🧠 اختر حد الرام (RAM) للباقة:", reply_markup=pkg_choice_kb("ram", RAM_CHOICES))


RAM_CHOICES = [256, 512, 1024, 2048, 4096, 8192, 0]
CPU_CHOICES = [25, 50, 100, 200, 400, 0]
DISK_CHOICES = [500, 1024, 2048, 5120, 10240, 20480, 51200, 102400, 0]


def pkg_choice_kb(kind: str, values, prefix: str = "pkgnew"):
    label = (lambda v: "♾️ بدون حد" if v == 0 else f"{v}%") if kind == "cpu" else fmt_mb
    btns = [(label(v), f"{prefix}_{kind}:{v}") for v in values]
    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    if kind == "disk":
        rows.append([("✏️ رقم مخصص (MB)", f"{prefix}_{kind}:custom")])
    rows.append([("❌ إلغاء", "admin_packages")])
    return kb(rows)


@admin_router.callback_query(F.data.startswith("pkgnew_ram:"))
async def admin_pkg_ram(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "days" not in data:
        await callback.answer("⚠️ ابدأ من جديد: إضافة باقة", show_alert=True)
        return
    await state.update_data(ram=int(callback.data.split(":")[1]))
    await safe_edit(callback, "⚙️ اختر حد المعالج (CPU) للباقة:", pkg_choice_kb("cpu", CPU_CHOICES))


@admin_router.callback_query(F.data.startswith("pkgnew_cpu:"))
async def admin_pkg_cpu(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "ram" not in data:
        await callback.answer("⚠️ ابدأ من جديد: إضافة باقة", show_alert=True)
        return
    await state.update_data(cpu=int(callback.data.split(":")[1]))
    await safe_edit(
        callback,
        "💾 اختر <b>الحجم الأقصى</b> للباقة (مساحة ملفات البوت وأكبر ملف يمكن رفعه):",
        pkg_choice_kb("disk", DISK_CHOICES),
    )


async def _finish_package(state: FSMContext, disk: int):
    data = await state.get_data()
    await create_package(data["name"], data["price"], data["days"], data["ram"], data["cpu"] or 100, disk)
    await state.clear()
    return (
        f"✅ تمت إضافة الباقة <b>{esc(data['name'])}</b>\n"
        f"💰 {data['price']} نقطة · ⏳ {data['days']} يوم\n"
        f"🧠 RAM {fmt_mb(data['ram'])} · ⚙️ CPU {'بدون حد' if not data['cpu'] else str(data['cpu']) + '%'} · 💾 {fmt_mb(disk)}"
    )


@admin_router.callback_query(F.data.startswith("pkgnew_disk:"))
async def admin_pkg_disk(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "cpu" not in data:
        await callback.answer("⚠️ ابدأ من جديد: إضافة باقة", show_alert=True)
        return
    value = callback.data.split(":")[1]
    if value == "custom":
        await state.set_state(AdminStates.waiting_package_limits)
        await safe_edit(callback, "✏️ أرسل الحجم الأقصى بالميغابايت (مثال: <code>3072</code> = 3GB، أو <code>0</code> بدون حد):", back_admin())
        return
    text = await _finish_package(state, int(value))
    await safe_edit(callback, text, await admin_menu_markup())


@admin_router.message(AdminStates.waiting_package_limits, F.text)
async def admin_pkg_limits(message: Message, state: FSMContext):
    data = await state.get_data()
    raw = message.text.strip()
    pkg_id = data.get("edit_pkg_disk")
    if not raw.isdigit():
        await message.answer("⚠️ أرسل رقماً بالميغابايت (0 = بدون حد).")
        return
    if pkg_id:
        await set_package_disk(pkg_id, int(raw))
        await state.clear()
        await message.answer(f"✅ الحجم الأقصى للباقة الآن: {fmt_mb(int(raw))}", reply_markup=await admin_menu_markup())
        return
    if "cpu" not in data:
        await state.clear()
        await message.answer("⚠️ ابدأ من جديد: إضافة باقة", reply_markup=await admin_menu_markup())
        return
    await message.answer(await _finish_package(state, int(raw)), reply_markup=await admin_menu_markup())


async def set_package_disk(pid: int, disk: int, apply_bots: bool = False):
    async with connect() as db:
        await db.execute("UPDATE packages SET disk_mb=? WHERE id=?", (disk, pid))
        if apply_bots:
            await db.execute("UPDATE bots SET disk_mb=? WHERE package_id=?", (disk, pid))
        await db.commit()
    schedule_backup()


@admin_router.callback_query(F.data.startswith("package_view:"))
async def package_view(callback: CallbackQuery):
    pid = cb_id(callback)
    pkg = await get_package(pid) if pid is not None else None
    if not pkg:
        await callback.answer("❌ غير موجودة.", show_alert=True)
        return
    await safe_edit(
        callback,
        f"📦 <b>{esc(pkg['name'])}</b>\nالسعر: {pkg['price_points']} نقطة | المدة: {pkg['duration_days']} يوم\n"
        f"RAM {fmt_mb(pkg['ram_mb'])} | CPU {pkg['cpu_percent']}% | 💾 الحجم الأقصى: {fmt_mb(pkg['disk_mb'])}",
        kb([
            [("💾 تغيير الحجم الأقصى", f"pkgdisk:{pid}")],
            [("🗑 حذف الباقة", f"package_delete:{pid}")],
            [("🔙 رجوع", "admin_packages")],
        ]),
    )


@admin_router.callback_query(F.data.startswith("pkgdisk:"))
async def package_disk_menu(callback: CallbackQuery, state: FSMContext):
    pid = cb_id(callback)
    await state.update_data(edit_pkg_disk=pid)
    rows = [[(fmt_mb(v), f"pkgdiskset:{pid}:{v}") for v in DISK_CHOICES[i:i + 3]] for i in range(0, len(DISK_CHOICES), 3)]
    rows.append([("✏️ رقم مخصص (MB)", f"pkgdiskcustom:{pid}")])
    rows.append([("🔙 رجوع", f"package_view:{pid}")])
    await safe_edit(callback, "💾 اختر الحجم الأقصى الجديد للباقة:", kb(rows))


@admin_router.callback_query(F.data.startswith("pkgdiskcustom:"))
async def package_disk_custom(callback: CallbackQuery, state: FSMContext):
    pid = cb_id(callback)
    await state.set_state(AdminStates.waiting_package_limits)
    await state.update_data(edit_pkg_disk=pid)
    await safe_edit(callback, "✏️ أرسل الحجم بالميغابايت (0 = بدون حد):", back_admin())


@admin_router.callback_query(F.data.startswith("pkgdiskset:"))
async def package_disk_set(callback: CallbackQuery):
    _, pid, disk = callback.data.split(":")
    pid, disk = int(pid), int(disk)
    await set_package_disk(pid, disk)
    await safe_edit(
        callback,
        f"✅ الحجم الأقصى للباقة الآن: {fmt_mb(disk)}\n\nهل تريد تطبيقه أيضاً على البوتات الحالية المشتركة بهذه الباقة؟",
        kb([[("✅ نعم، طبّقه عليها", f"pkgdiskapply:{pid}:{disk}")], [("🔙 لا، رجوع", f"package_view:{pid}")]]),
    )


@admin_router.callback_query(F.data.startswith("pkgdiskapply:"))
async def package_disk_apply(callback: CallbackQuery):
    _, pid, disk = callback.data.split(":")
    await set_package_disk(int(pid), int(disk), apply_bots=True)
    await safe_edit(
        callback,
        f"✅ تم تطبيق الحجم {fmt_mb(int(disk))} على الباقة وكل البوتات المشتركة بها.",
        kb([[("🔙 رجوع للباقة", f"package_view:{pid}")]]),
    )


@admin_router.callback_query(F.data.startswith("package_delete:"))
async def package_delete(callback: CallbackQuery):
    pid = cb_id(callback)
    if pid is not None:
        await delete_package(pid)
    await callback.answer("🗑 تم الحذف.")
    await admin_packages_cb(callback)


@admin_router.callback_query(F.data == "admin_give_points")
async def admin_give_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_give_user)
    await safe_edit(callback, "➕ أرسل آيدي (ID) المستخدم المراد منحه النقاط:", back_admin())


@admin_router.message(AdminStates.waiting_give_user, F.text)
async def admin_give_user(message: Message, state: FSMContext):
    uid = parse_positive_int(message.text)
    if uid is None:
        await message.answer("⚠️ أدخل آيدي صحيح.")
        return
    if not await get_user(uid):
        await message.answer("❌ المستخدم غير مسجل في البوت.")
        return
    await state.update_data(target_user=uid)
    await state.set_state(AdminStates.waiting_give_amount)
    await message.answer("⭐ أرسل عدد النقاط المراد إضافتها:")


@admin_router.message(AdminStates.waiting_give_amount, F.text)
async def admin_give_amount(message: Message, state: FSMContext, bot: Bot):
    amount = parse_positive_int(message.text)
    if not amount:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من صفر.")
        return
    data = await state.get_data()
    await update_points(data["target_user"], amount)
    await audit(message.from_user.id, "give_points", f"{data['target_user']}:{amount}")
    await notify(bot, data["target_user"], f"🎁 تمت إضافة {amount} نقطة إلى رصيدك.")
    await state.clear()
    await message.answer("✅ تمت إضافة النقاط بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_deduct_points")
async def admin_deduct_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_deduct_user)
    await safe_edit(callback, "➖ أرسل آيدي (ID) المستخدم المراد خصم النقاط منه:", back_admin())


@admin_router.message(AdminStates.waiting_deduct_user, F.text)
async def admin_deduct_user(message: Message, state: FSMContext):
    uid = parse_positive_int(message.text)
    if uid is None:
        await message.answer("⚠️ أدخل آيدي صحيح.")
        return
    if not await get_user(uid):
        await message.answer("❌ المستخدم غير مسجل في البوت.")
        return
    await state.update_data(target_user=uid)
    await state.set_state(AdminStates.waiting_deduct_amount)
    await message.answer("⭐ أرسل عدد النقاط المراد خصمها:")


@admin_router.message(AdminStates.waiting_deduct_amount, F.text)
async def admin_deduct_amount(message: Message, state: FSMContext):
    amount = parse_positive_int(message.text)
    if not amount:
        await message.answer("⚠️ أدخل رقماً صحيحاً أكبر من صفر.")
        return
    data = await state.get_data()
    await update_points(data["target_user"], -amount)
    await audit(message.from_user.id, "deduct_points", f"{data['target_user']}:{amount}")
    await state.clear()
    await message.answer("✅ تم خصم النقاط بنجاح.", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_ban_user")
async def admin_ban_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_ban_user)
    await safe_edit(callback, "🚫 أرسل آيدي (ID) المستخدم للحظر / فك الحظر:", back_admin())


@admin_router.message(AdminStates.waiting_ban_user, F.text)
async def admin_ban_save(message: Message, state: FSMContext):
    uid = parse_positive_int(message.text)
    if uid is None:
        await message.answer("⚠️ أدخل آيدي صحيح.")
        return
    if await is_admin(uid):
        await message.answer("⚠️ لا يمكن حظر مشرف.")
        return
    user = await get_user(uid)
    if not user:
        await message.answer("❌ المستخدم غير مسجل.", reply_markup=await admin_menu_markup())
        await state.clear()
        return
    new_status = 0 if user["is_banned"] else 1
    async with connect() as db:
        await db.execute("UPDATE users SET is_banned=? WHERE user_id=?", (new_status, uid))
        await db.commit()
    if new_status == 1:
        for b in await get_user_bots(uid):
            if b["status"] == "running":
                await stop_bot(b["id"])
    await audit(message.from_user.id, "ban_toggle", f"{uid}:{new_status}")
    await state.clear()
    await message.answer(
        "🚫 تم حظر المستخدم وإيقاف بوتاته." if new_status else "✅ تم فك الحظر.",
        reply_markup=await admin_menu_markup(),
    )


@admin_router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_broadcast)
    await safe_edit(callback, "📢 أرسل رسالة الإذاعة (نص، صورة، فيديو):", back_admin())


@admin_router.message(AdminStates.waiting_broadcast)
async def admin_broadcast(message: Message, state: FSMContext):
    await state.clear()
    sent = failed = 0
    for uid in await get_all_user_ids():
        for attempt in range(2):
            try:
                await message.copy_to(uid)
                sent += 1
                break
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except (TelegramForbiddenError, TelegramBadRequest):
                failed += 1
                break
            except Exception:
                failed += 1
                break
        await asyncio.sleep(0.04)
    await message.answer(f"✅ تم الإرسال إلى {sent} مستخدم (فشل: {failed}).", reply_markup=await admin_menu_markup())


@admin_router.callback_query(F.data == "admin_pending_bots")
async def admin_pending(callback: CallbackQuery):
    records = await get_pending_bots()
    if not records:
        await callback.answer("لا توجد طلبات معلقة.", show_alert=True)
        return
    await callback.answer()
    for r in records:
        await callback.message.answer(
            f"📥 طلب #{r['id']}\n👤 المستخدم: <code>{r['user_id']}</code>\n🤖 البوت: {esc(r['bot_name'])}\n"
            f"📄 ملف التشغيل: <code>{esc(r['main_file'])}</code>\n"
            f"💰 السعر: {r['price_points']} نقطة | ⏳ {r['duration_days']} يوم",
            reply_markup=approval_kb(r["id"]),
        )


@admin_router.callback_query(F.data.startswith("view_bot_file:"))
async def view_bot_file(callback: CallbackQuery):
    bot_id = cb_id(callback)
    rec = await get_bot(bot_id) if bot_id is not None else None
    fp = resolve_in_uploads(rec["file_path"]) if rec else None
    if not fp or not fp.exists():
        await callback.answer("❌ الملف غير موجود.", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer_document(FSInputFile(fp, filename=fp.name), caption=f"📄 ملف الطلب #{bot_id}")


@admin_router.callback_query(F.data.startswith("approve_bot:"))
async def approve_bot(callback: CallbackQuery, bot: Bot):
    bot_id = cb_id(callback)
    record = await get_bot(bot_id) if bot_id is not None else None
    if not record or record["status"] != "pending":
        await callback.answer("❌ الطلب غير متاح أو تمت معالجته مسبقاً.", show_alert=True)
        return
    if not await claim_pending_bot(bot_id, "approving"):
        await callback.answer("❌ الطلب غير متاح أو تمت معالجته مسبقاً.", show_alert=True)
        return
    await activate_bot(bot_id)
    await audit(callback.from_user.id, "approve_bot", str(bot_id))
    await safe_edit(callback, f"✅ تمت الموافقة على البوت #{bot_id}")
    await notify(bot, record["user_id"], f"🎉 تمت الموافقة على بوتك «{esc(record['bot_name'])}»! يمكنك تشغيله من «بوتاتي المرفوعة».")


@admin_router.callback_query(F.data.startswith("reject_bot:"))
async def reject_bot(callback: CallbackQuery, bot: Bot):
    bot_id = cb_id(callback)
    record = await get_bot(bot_id) if bot_id is not None else None
    if not record or record["status"] != "pending":
        await callback.answer("❌ الطلب غير متاح أو تمت معالجته مسبقاً.", show_alert=True)
        return
    if not await claim_pending_bot(bot_id, "rejected"):
        await callback.answer("❌ الطلب غير متاح أو تمت معالجته مسبقاً.", show_alert=True)
        return
    if record["price_points"]:
        await update_points(record["user_id"], record["price_points"])
    await remove_bot_dir(record)
    await audit(callback.from_user.id, "reject_bot", str(bot_id))
    await safe_edit(callback, f"❌ تم رفض الطلب #{bot_id} وإرجاع النقاط للمستخدم.")
    await notify(bot, record["user_id"], f"❌ تم رفض بوتك «{esc(record['bot_name'])}» وأُعيدت إليك {record['price_points']} نقطة.")


@admin_router.message(Command("backup"))
async def admin_backup_cmd(message: Message):
    if _store is None:
        await message.answer("⚠️ MongoDB غير مفعّل. أضف <code>MONGO_URI</code> في ملف .env ثم أعد التشغيل.")
        return
    try:
        r = await backup_now()
    except Exception as exc:
        await message.answer(f"❌ فشل النسخ: {esc(exc)}")
        return
    await message.answer(
        "☁️ <b>تم حفظ نسخة في MongoDB</b>\n"
        f"• قاعدة البيانات: {esc(r['db'])}\n"
        f"• بوتات رُفعت: {r['bots_uploaded']}\n"
        f"• نسخ قديمة نُظّفت: {r['bots_pruned']}"
    )


@admin_router.message(Command("import_users"))
async def admin_import_users_cmd(message: Message, state: FSMContext):
    parts = (message.text or "").split()
    mode = parts[1].lower() if len(parts) > 1 else "skip"
    if mode not in ("skip", "update", "add"):
        await message.answer("⚠️ الوضع غير صحيح. استخدم: <code>/import_users</code> أو <code>/import_users update</code> أو <code>/import_users add</code>")
        return
    await state.set_state(AdminStates.waiting_import_users)
    await state.update_data(import_mode=mode)
    desc = {
        "skip": "إضافة المستخدمين الجدد فقط (لا يُمس الموجودون)",
        "update": "إضافة الجدد + استبدال نقاط الموجودين بقيم الملف",
        "add": "إضافة الجدد + جمع نقاط الملف إلى نقاط الموجودين",
    }[mode]
    await message.answer(
        f"📥 <b>استيراد مستخدمين</b>\nالوضع: {desc}\n\n"
        "أرسل الملف الآن: <code>.csv</code> / <code>.txt</code> / <code>.json</code> / <code>.db</code> / <code>.zip</code>\n"
        "الصيغة: سطر لكل مستخدم <code>user_id,points</code> أو ملف بعناوين أعمدة.\n"
        "🔒 لا يُحذف أي مستخدم في أي وضع. أرسل /admin للإلغاء."
    )


@admin_router.message(AdminStates.waiting_import_users, F.document)
async def admin_import_users_file(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    if (doc.file_size or 0) > MAX_UPLOAD_BYTES:
        await message.answer("⚠️ حجم الملف يتجاوز الحد المسموح.")
        return
    mode = (await state.get_data()).get("import_mode", "skip")
    try:
        buf = await bot.download(doc)
        stats = await asyncio.to_thread(persistence.import_users, DB_PATH, buf.read(), doc.file_name or "", mode)
    except Exception as exc:
        await message.answer(f"❌ تعذّر الاستيراد، لم يتغير شيء: {esc(exc)}")
        return
    await state.clear()
    await audit(message.from_user.id, "import_users", str(stats))
    schedule_backup()
    await message.answer(
        "✅ <b>تم الاستيراد</b>\n"
        f"• مقروء: {stats['read']} (فريد: {stats['unique']})\n"
        f"• أُضيف: {stats['added']}\n"
        f"• عُدّل: {stats['updated']}\n"
        f"• تُرك كما هو: {stats['skipped']}"
    )


@admin_router.message(AdminStates.waiting_import_users)
async def admin_import_users_wrong(message: Message):
    await message.answer("⚠️ أرسل الملف كمستند (Document)، أو /admin للإلغاء.")


@admin_router.message(StateFilter(AdminStates))
async def admin_state_fallback(message: Message):
    await message.answer("⚠️ إدخال غير صالح، أرسل ما هو مطلوب أو أرسل /admin للإلغاء.")


# =========================
# راوتر المستخدم
# =========================
user_router = Router()


async def home_payload(uid: int):
    user = await get_user(uid)
    points = user["points"] if user else 0
    dev = await get_setting("dev_username", "banhi5")
    return points, user_menu(dev, await is_admin(uid))


async def redeem_note(code: str, uid: int) -> str:
    status, pts = await redeem_points_link(code, uid)
    return {
        "ok": f"🎁 تمت إضافة {pts} نقطة إلى رصيدك!\n\n",
        "notfound": "⚠️ رابط النقاط غير صحيح.\n\n",
        "expired": "⌛ انتهت صلاحية رابط النقاط.\n\n",
        "exhausted": "⚠️ تم استهلاك رابط النقاط بالكامل.\n\n",
        "used": "⚠️ استخدمت هذا الرابط من قبل.\n\n",
    }.get(status, "")


def panel_link_payload(uid: int):
    link = web_panel.make_login_link(uid)
    text = (
        "🌐 <b>لوحة التحكم عبر المتصفح</b>\n\n"
        "منها تقدر: تعدّل ملفات بوتك بمحرر أكواد، ترفع ملفات كبيرة (مئات الميغابايت)، "
        "تشوف السجل مباشرة، تثبّت مكتبات، وتشغّل/توقف بوتاتك.\n\n"
        "⏳ الرابط صالح لمدة 15 دقيقة ولمرة واحدة فقط — لا تشاركه مع أحد."
    )
    if link.startswith("https://"):
        return text, kb([[("🚀 فتح لوحة التحكم", link)], [("🔙 القائمة الرئيسية", "user_menu")]])
    return text + f"\n\n<code>{esc(link)}</code>", back_user()


@user_router.message(Command("panel"))
async def panel_cmd(message: Message, state: FSMContext):
    await state.clear()
    text, markup = panel_link_payload(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@user_router.callback_query(F.data == "web_panel")
async def panel_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    text, markup = panel_link_payload(callback.from_user.id)
    await callback.answer()
    await callback.message.answer(text, reply_markup=markup)


@user_router.message(CommandStart())
async def start_cmd(message: Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    note = ""
    arg = parse_start_arg(message.text)
    if arg and arg.startswith("points_"):
        note = await redeem_note(arg[len("points_"):], uid)
    points, markup = await home_payload(uid)
    await message.answer(
        f"{note}👋 أهلاً بك يا <b>{esc(message.from_user.full_name)}</b> في استضافة بوتات تيليجرام! 🚀\n\n"
        f"⭐ نقاطك: <b>{points}</b> نقطة\n\n👇 اختر الخدمة المطلوبة:",
        reply_markup=markup,
    )


@user_router.callback_query(F.data.in_({"user_menu", "check_sub"}))
async def user_menu_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    note = ""
    if callback.data == "check_sub":
        code = _pending_points.pop(callback.from_user.id, None)
        if code:
            note = await redeem_note(code, callback.from_user.id)
    points, markup = await home_payload(callback.from_user.id)
    await safe_edit(callback, f"{note}👋 القائمة الرئيسية 🌟\n⭐ رصيد نقاطك: <b>{points}</b> نقطة\n\nاختر الخدمة المطلوبة:", markup)


@user_router.callback_query(F.data == "user_profile")
async def user_profile_cb(callback: CallbackQuery):
    user = await get_user(callback.from_user.id)
    bots = await get_user_bots(callback.from_user.id)
    await safe_edit(
        callback,
        f"ℹ️ معلومات حسابك:\n🆔 الآيدي: <code>{user['user_id']}</code>\n⭐ النقاط: {user['points']}\n🤖 بوتاتك: {len(bots)}",
        back_user(),
    )


@user_router.callback_query(F.data == "user_daily")
async def user_daily(callback: CallbackQuery):
    if await get_setting("daily_reward_enabled", "1") != "1":
        await callback.answer("⚠️ الهدية اليومية معطلة.", show_alert=True)
        return
    amount = await get_int_setting("daily_reward_amount", 5)
    if amount <= 0:
        await callback.answer("⚠️ الهدية اليومية معطلة.", show_alert=True)
        return
    if await claim_daily(callback.from_user.id, amount):
        await callback.answer(f"🎁 حصلت على {amount} نقطة!", show_alert=True)
    else:
        await callback.answer("⏳ استلمت هديتك اليومية مسبقاً، عد غداً.", show_alert=True)


@user_router.callback_query(F.data == "user_referral")
async def user_referral(callback: CallbackQuery, bot: Bot):
    me = await bot.get_me()
    reward = await get_setting("referral_reward", "10")
    link = f"https://t.me/{me.username}?start=ref_{callback.from_user.id}"
    await safe_edit(callback, f"👥 رابط الإحالة الخاص بك (تكسب {esc(reward)} نقطة لكل صديق جديد):\n<code>{link}</code>", back_user())


# ----- شحن النقاط بنجوم تيليجرام -----
async def stars_for(points: int) -> int:
    try:
        rate = float(await get_setting("stars_per_point", "1"))
    except ValueError:
        rate = 1.0
    return max(1, math.ceil(round(points * rate, 6)))


@user_router.callback_query(F.data == "user_buy_points")
async def user_buy_points(callback: CallbackQuery):
    rows = []
    for p in BUY_OPTIONS:
        rows.append([(f"⭐ {p} نقطة = {await stars_for(p)} نجمة", f"buy:{p}")])
    rows.append([("🔙 رجوع", "user_menu")])
    await safe_edit(callback, "🟢 اختر كمية النقاط التي تريد شراءها (الدفع بنجوم تيليجرام):", kb(rows))


@user_router.callback_query(F.data.startswith("buy:"))
async def user_buy_invoice(callback: CallbackQuery, bot: Bot):
    points = cb_id(callback)
    if points not in BUY_OPTIONS:
        await callback.answer("❌ خيار غير صالح.", show_alert=True)
        return
    stars = await stars_for(points)
    await callback.answer()
    try:
        await bot.send_invoice(
            chat_id=callback.from_user.id,
            title=f"شحن {points} نقطة",
            description=f"شراء {points} نقطة لاستخدامها في الاستضافة",
            payload=f"points:{points}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{points} نقطة", amount=stars)],
        )
    except Exception as exc:
        logging.exception("invoice failed")
        await callback.message.answer(f"❌ تعذر إنشاء فاتورة الدفع: {esc(exc)}")


@user_router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    ok = bool(re.fullmatch(r"points:\d+", query.invoice_payload or ""))
    await query.answer(ok=ok, error_message=None if ok else "طلب غير صالح")


@user_router.message(F.successful_payment)
async def successful_payment(message: Message):
    payment = message.successful_payment
    m = re.fullmatch(r"points:(\d+)", payment.invoice_payload or "")
    if not m:
        logging.error("دفعة بحمولة غير معروفة: %s", payment.invoice_payload)
        return
    points = int(m.group(1))
    ok = await credit_payment(payment.telegram_payment_charge_id, message.from_user.id, points, payment.total_amount)
    if ok:
        await audit(message.from_user.id, "payment", f"{points} pts / {payment.total_amount} stars")
        await message.answer(f"✅ تم الدفع بنجاح! أُضيفت {points} نقطة إلى رصيدك.", reply_markup=back_user())
    else:
        await message.answer("ℹ️ هذه العملية سُجلت مسبقاً.")


# ----- إدارة البوتات -----
@user_router.callback_query(F.data == "user_my_bots")
async def user_my_bots(callback: CallbackQuery):
    bots = await get_user_bots(callback.from_user.id)
    if not bots:
        await safe_edit(callback, "📂 ليس لديك أي بوتات مرفوعة.", back_user())
        return
    await safe_edit(callback, "📂 بوتاتك المرفوعة:", my_bots_kb(bots))


async def show_panel(callback: CallbackQuery, bot_id: int, note: str = ""):
    rec = await get_bot(bot_id)
    if not rec:
        await safe_edit(callback, "❌ البوت غير موجود.", back_user())
        return
    await safe_edit(callback, bot_panel_text(rec, note), bot_manage_kb(rec))


@user_router.callback_query(F.data.startswith("bot_manage:"))
async def bot_manage(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    rec = await owned_bot(callback)
    if rec:
        await show_panel(callback, rec["id"])


@user_router.callback_query(F.data.startswith("bot_start:"))
async def bot_start_cb(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    await callback.answer("⏳ جاري التشغيل، قد يستغرق بعض الوقت...")
    _restart_history[rec["id"]].clear()
    ok, msg = await start_bot(rec["id"])
    await show_panel(callback, rec["id"], msg)


@user_router.callback_query(F.data.startswith("bot_stop:"))
async def bot_stop_cb(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    await stop_bot(rec["id"])
    await callback.answer("⏹ تم إيقاف البوت.")
    await show_panel(callback, rec["id"], "⏹ تم إيقاف البوت.")


@user_router.callback_query(F.data.startswith("bot_restart:"))
async def bot_restart_cb(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    await callback.answer("⏳ جاري إعادة التشغيل...")
    await stop_bot(rec["id"])
    _restart_history[rec["id"]].clear()
    ok, msg = await start_bot(rec["id"])
    await show_panel(callback, rec["id"], msg)


@user_router.callback_query(F.data.startswith("bot_delete:"))
async def bot_delete_cb(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    warn = "\n💰 سيتم إرجاع نقاط الطلب لأنه لم تتم الموافقة عليه بعد." if rec["status"] == "pending" else ""
    await safe_edit(
        callback,
        f"⚠️ هل أنت متأكد من حذف «{esc(rec['bot_name'])}» نهائياً؟ لا يمكن التراجع.{warn}",
        kb([[("✅ نعم، احذف", f"bot_delete_yes:{rec['id']}")], [("🔙 إلغاء", f"bot_manage:{rec['id']}")]]),
    )


@user_router.callback_query(F.data.startswith("bot_delete_yes:"))
async def bot_delete_yes(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    refund = False
    if rec["status"] == "pending":
        refund = await claim_pending_bot(rec["id"], "deleting")
    await delete_bot_files(rec["id"])
    await delete_bot_record(rec["id"])
    if refund and rec["price_points"]:
        await update_points(rec["user_id"], rec["price_points"])
    await callback.answer("🗑 تم الحذف.")
    await safe_edit(callback, "🗑 تم حذف البوت نهائياً.", back_user())


@user_router.callback_query(F.data.startswith("bot_renew:"))
async def bot_renew_cb(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    if rec["status"] not in ACTIVE_STATUSES and rec["status"] != "expired":
        await callback.answer("⚠️ لا يمكن تجديد هذا البوت.", show_alert=True)
        return
    await safe_edit(
        callback,
        f"♻️ تجديد «{esc(rec['bot_name'])}» لمدة {rec['duration_days']} يوم مقابل {rec['price_points']} نقطة.\nهل تريد المتابعة؟",
        kb([[("✅ تأكيد التجديد", f"bot_renew_yes:{rec['id']}")], [("🔙 إلغاء", f"bot_manage:{rec['id']}")]]),
    )


@user_router.callback_query(F.data.startswith("bot_renew_yes:"))
async def bot_renew_yes(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    if rec["status"] not in ACTIVE_STATUSES and rec["status"] != "expired":
        await callback.answer("⚠️ لا يمكن تجديد هذا البوت.", show_alert=True)
        return
    async with _renew_lock(rec["id"]):
        if not await spend_points(callback.from_user.id, rec["price_points"]):
            await callback.answer(f"❌ رصيدك غير كافٍ (المطلوب {rec['price_points']} نقطة).", show_alert=True)
            return
        await extend_bot(rec["id"])
    await audit(callback.from_user.id, "renew_bot", str(rec["id"]))
    await show_panel(callback, rec["id"], "✅ تم تجديد الاشتراك بنجاح.")


@user_router.callback_query(F.data.startswith("bot_log:"))
async def bot_log_cb(callback: CallbackQuery):
    rec = await owned_bot(callback)
    if not rec:
        return
    paths = record_paths(rec)
    content = tail_text(paths[2], 2500) if paths else ""
    if not content.strip():
        await callback.answer("📄 السجل فارغ.", show_alert=True)
        return
    escaped = html.escape(content, quote=False)
    while len(escaped) > 3800:
        content = content[len(content) // 10:]
        escaped = html.escape(content, quote=False)
    await callback.answer()
    await callback.message.answer(f"📄 <b>آخر أسطر السجل:</b>\n<pre>{escaped}</pre>")


# ----- تعديل الكود والمكتبات -----
def cancel_edit_kb(bot_id: int):
    return kb([[("🔙 إلغاء", f"bot_manage:{bot_id}")]])


@user_router.callback_query(F.data.startswith("bot_edit_code:"))
async def bot_edit_code_cb(callback: CallbackQuery, state: FSMContext):
    rec = await owned_bot(callback)
    if not rec:
        return
    if rec["status"] not in ACTIVE_STATUSES:
        await callback.answer("⚠️ لا يمكن تعديل هذا البوت الآن.", show_alert=True)
        return
    await state.set_state(UserStates.waiting_edit_code_content)
    await state.update_data(edit_bot_id=rec["id"])
    await safe_edit(
        callback,
        "✏️ أرسل ملف <b>.py</b> الجديد (يستبدل الملف الرئيسي)، أو الصق الكود كنص،\n"
        "أو أرسل ملف <b>.zip</b> لتحديث كل ملفات البوت دفعة واحدة "
        "(تُفحص كل الملفات أولاً، ولا تُستبدل ملفات البيانات مثل .db و .env).",
        cancel_edit_kb(rec["id"]),
    )


async def apply_code_update(message: Message, state: FSMContext, code_bytes: bytes):
    data = await state.get_data()
    rec = await get_bot(data.get("edit_bot_id", 0))
    if not rec or rec["user_id"] != message.from_user.id or rec["status"] not in ACTIVE_STATUSES:
        await state.clear()
        await message.answer("❌ البوت غير متاح.", reply_markup=back_user())
        return
    if len(code_bytes) > MAX_UPLOAD_BYTES:
        await message.answer("⚠️ حجم الملف كبير جداً.")
        return
    try:
        ast.parse(code_bytes.decode("utf-8", errors="replace"))
    except SyntaxError as exc:
        await message.answer(f"⚠️ الكود يحتوي خطأ برمجياً في السطر {exc.lineno}: {esc(exc.msg)}\nصححه وأعد الإرسال.")
        return
    fp = resolve_in_uploads(rec["file_path"])
    if not fp:
        await state.clear()
        await message.answer("❌ مسار الملف غير صالح.", reply_markup=back_user())
        return
    await asyncio.to_thread(fp.write_bytes, code_bytes)
    await state.clear()
    schedule_backup()
    await message.answer(
        "✅ تم تحديث الكود. أعد تشغيل البوت لتطبيق التعديل.",
        reply_markup=kb([[("🔄 فتح لوحة البوت", f"bot_manage:{rec['id']}")]]),
    )


async def apply_zip_update(message: Message, state: FSMContext, bot: Bot, doc):
    data = await state.get_data()
    rec = await get_bot(data.get("edit_bot_id", 0))
    if not rec or rec["user_id"] != message.from_user.id or rec["status"] not in ACTIVE_STATUSES:
        await state.clear()
        await message.answer("❌ البوت غير متاح.", reply_markup=back_user())
        return
    paths = record_paths(rec)
    if not paths:
        await state.clear()
        await message.answer("❌ مسار الملف غير صالح.", reply_markup=back_user())
        return
    fp, root, _ = paths
    work = Path(tempfile.mkdtemp(prefix="zipupd_"))
    zip_path = work / "update.zip"
    try:
        await bot.download(doc, destination=str(zip_path))
        current_rel = fp.relative_to(root).as_posix()
        result = await asyncio.to_thread(
            persistence.merge_zip_into_bot, zip_path, root, current_rel,
            max_files=MAX_ZIP_FILES, max_uncompressed=MAX_ZIP_UNCOMPRESSED, find_main=find_main_py,
        )
    except zipfile.BadZipFile:
        await message.answer("❌ الملف المضغوط تالف أو غير صالح. لم يتغير شيء في بوتك.")
        return
    except Exception as exc:
        await message.answer(f"❌ لم يُطبَّق التحديث ولم يتغير شيء في بوتك:\n{esc(exc)}")
        return
    finally:
        shutil.rmtree(work, ignore_errors=True)

    new_main = root / result["main_rel"]
    if result["main_rel"] != current_rel:
        async with connect() as db:
            await db.execute(
                "UPDATE bots SET file_path=?, main_file=? WHERE id=?",
                (str(new_main), result["main_rel"], rec["id"]),
            )
            await db.commit()
    (root / ".requirements_installed").unlink(missing_ok=True)  # لتُثبَّت المكتبات الجديدة عند التشغيل
    await state.clear()
    schedule_backup()
    kept = result["kept_data"]
    note = f"\n🔒 لم تُستبدل ملفات بياناتك: <code>{esc(', '.join(kept[:5]))}</code>" if kept else ""
    await message.answer(
        f"✅ تم تحديث البوت من الملف المضغوط ({result['written']} ملف).\n"
        f"📄 ملف التشغيل: <code>{esc(result['main_rel'])}</code>{note}\n"
        "أعد تشغيل البوت لتطبيق التعديل.",
        reply_markup=kb([[("🔄 فتح لوحة البوت", f"bot_manage:{rec['id']}")]]),
    )


@user_router.message(UserStates.waiting_edit_code_content, F.document)
async def edit_code_doc(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    lower_name = (doc.file_name or "").lower()
    if lower_name.endswith(".zip"):
        if (doc.file_size or 0) > MAX_UPLOAD_BYTES:
            await message.answer("⚠️ حجم الملف كبير جداً.")
            return
        await apply_zip_update(message, state, bot, doc)
        return
    if not lower_name.endswith(".py"):
        await message.answer("⚠️ أرسل ملف <code>.py</code> أو <code>.zip</code> فقط.")
        return
    if (doc.file_size or 0) > MAX_UPLOAD_BYTES:
        await message.answer("⚠️ حجم الملف كبير جداً.")
        return
    buf = await bot.download(doc)
    await apply_code_update(message, state, buf.read())


@user_router.message(UserStates.waiting_edit_code_content, F.text)
async def edit_code_text(message: Message, state: FSMContext):
    await apply_code_update(message, state, message.text.encode("utf-8"))


@user_router.callback_query(F.data.startswith("bot_edit_req:"))
async def bot_edit_req_cb(callback: CallbackQuery, state: FSMContext):
    rec = await owned_bot(callback)
    if not rec:
        return
    if rec["status"] not in ACTIVE_STATUSES:
        await callback.answer("⚠️ لا يمكن تعديل هذا البوت الآن.", show_alert=True)
        return
    await state.set_state(UserStates.waiting_edit_req_content)
    await state.update_data(edit_bot_id=rec["id"])
    await safe_edit(
        callback,
        "📦 أرسل محتوى <code>requirements.txt</code> كنص (مكتبة في كل سطر)، أو ملف .txt.\n"
        "المسموح: أسماء الحزم والإصدارات (مثل <code>aiohttp==3.9.5</code>)، الروابط "
        "(<code>https://...whl</code> أو <code>git+https://github.com/user/repo.git</code>)، "
        "أو مسار نسبي لملف داخل بوتك (مثل <code>./libs/mylib</code>).",
        cancel_edit_kb(rec["id"]),
    )


async def apply_req_update(message: Message, state: FSMContext, text: str):
    data = await state.get_data()
    rec = await get_bot(data.get("edit_bot_id", 0))
    if not rec or rec["user_id"] != message.from_user.id or rec["status"] not in ACTIVE_STATUSES:
        await state.clear()
        await message.answer("❌ البوت غير متاح.", reply_markup=back_user())
        return
    paths = record_paths(rec)
    if not paths:
        await state.clear()
        await message.answer("❌ مسار الملف غير صالح.", reply_markup=back_user())
        return
    fp, root, _ = paths
    good, bad = sanitize_requirements(text, fp.parent, root)
    if bad:
        shown = "\n".join(esc(b) for b in bad[:5])
        await message.answer(
            f"⚠️ أسطر غير مسموحة:\n<pre>{shown}</pre>\n"
            "المسموح: أسماء الحزم، الروابط (https أو git+https)، أو مسار نسبي موجود داخل ملفات بوتك.\n"
            "صححها وأعد الإرسال."
        )
        return
    (fp.parent / "requirements.txt").write_text("\n".join(good) + "\n", encoding="utf-8")
    (root / ".requirements_installed").unlink(missing_ok=True)
    await state.clear()
    schedule_backup()
    await message.answer(
        f"✅ تم حفظ {len(good)} مكتبة. ستُثبَّت عند التشغيل القادم للبوت.",
        reply_markup=kb([[("🔄 فتح لوحة البوت", f"bot_manage:{rec['id']}")]]),
    )


@user_router.message(UserStates.waiting_edit_req_content, F.document)
async def edit_req_doc(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    if not (doc.file_name or "").lower().endswith(".txt"):
        await message.answer("⚠️ أرسل ملف .txt أو الصق النص مباشرة.")
        return
    if (doc.file_size or 0) > MAX_REQUIREMENTS_BYTES:
        await message.answer("⚠️ الملف كبير جداً.")
        return
    buf = await bot.download(doc)
    await apply_req_update(message, state, buf.read().decode("utf-8", errors="ignore"))


@user_router.message(UserStates.waiting_edit_req_content, F.text)
async def edit_req_text(message: Message, state: FSMContext):
    if len(message.text.encode("utf-8")) > MAX_REQUIREMENTS_BYTES:
        await message.answer("⚠️ النص كبير جداً.")
        return
    await apply_req_update(message, state, message.text)


# ----- رفع بوت جديد -----
async def begin_upload(callback: CallbackQuery, state: FSMContext, upload_type: str):
    bots = await get_user_bots(callback.from_user.id)
    if len([b for b in bots if b["status"] != "rejected"]) >= MAX_BOTS_PER_USER:
        await callback.answer(f"⚠️ وصلت للحد الأقصى ({MAX_BOTS_PER_USER} بوتات).", show_alert=True)
        return
    packages = await list_packages()
    if not packages:
        await callback.answer("⚠️ لا توجد باقات متاحة حالياً.", show_alert=True)
        return
    await state.set_state(UserStates.waiting_package)
    await state.update_data(upload_type=upload_type)
    title = "📦 اختر باقة الاستضافة:" if upload_type == "py" else "📦 اختر باقة الاستضافة لملف الـ Zip:"
    await safe_edit(callback, title, package_select(packages))


@user_router.callback_query(F.data == "user_upload_bot")
async def user_upload_cb(callback: CallbackQuery, state: FSMContext):
    await begin_upload(callback, state, "py")


@user_router.callback_query(F.data == "user_upload_zip")
async def user_upload_zip_cb(callback: CallbackQuery, state: FSMContext):
    await begin_upload(callback, state, "zip")


@user_router.callback_query(UserStates.waiting_package, F.data.startswith("select_package:"))
async def select_package_cb(callback: CallbackQuery, state: FSMContext):
    pid = cb_id(callback)
    package = await get_package(pid) if pid is not None else None
    if not package:
        await callback.answer("❌ هذه الباقة لم تعد متاحة.", show_alert=True)
        return
    user = await get_user(callback.from_user.id)
    if user["points"] < package["price_points"]:
        await callback.answer(f"❌ رصيدك غير كافٍ. تحتاج {package['price_points']} نقطة.", show_alert=True)
        return
    await state.update_data(pkg=dict(package))
    await state.set_state(UserStates.waiting_bot_name)
    await safe_edit(callback, "🏷 أرسل اسماً مميزاً لبوتك:", back_user())


@user_router.message(UserStates.waiting_bot_name, F.text)
async def user_bot_name(message: Message, state: FSMContext):
    name = message.text.strip()[:64]
    if not name:
        await message.answer("⚠️ أرسل اسماً صالحاً.")
        return
    if name.startswith("/") or "http://" in name or "https://" in name or "t.me/" in name:
        await message.answer(
            "⚠️ هذا النص ليس اسماً صالحاً للبوت (أوامر أو روابط غير مقبولة).\n"
            "أرسل اسماً مميزاً لبوتك فقط، ثم أرسل الأمر أو الرابط لاحقاً في القائمة الرئيسية."
        )
        return
    await state.update_data(name=name)
    await state.set_state(UserStates.waiting_bot_token)
    await message.answer("🔑 أرسل توكن البوت الخاص بك (من @BotFather):")


async def validate_token(token: str) -> bool:
    tmp = None
    try:
        tmp = Bot(token=token)
        await tmp.get_me()
        return True
    except TelegramUnauthorizedError:
        return False
    except Exception:
        return True  # تعذر التحقق (شبكة مثلاً) - لا نمنع المستخدم
    finally:
        if tmp:
            await tmp.session.close()


@user_router.message(UserStates.waiting_bot_token, F.text)
async def user_bot_token(message: Message, state: FSMContext):
    token = message.text.strip()
    try:
        await message.delete()  # حماية التوكن من البقاء في المحادثة
    except Exception:
        pass
    if not TOKEN_RE.match(token):
        await message.answer("⚠️ صيغة التوكن غير صحيحة، أعد الإرسال:")
        return
    if token == BOT_TOKEN:
        await message.answer("⚠️ لا يمكن استخدام توكن بوت الاستضافة نفسه.")
        return
    if not await validate_token(token):
        await message.answer("⚠️ التوكن غير صالح أو تم إلغاؤه، أرسل توكناً صحيحاً:")
        return
    await state.update_data(token=token)
    data = await state.get_data()
    if data.get("upload_type") == "zip":
        await state.set_state(UserStates.waiting_zip_file)
        await message.answer("📦 أرسل الآن الملف المضغوط (.zip):\n💡 إذا كان كبيراً (أكثر من 20MB) أرسل <b>رابطاً مباشراً</b> له بدل الملف.")
    else:
        await state.set_state(UserStates.waiting_main_filename)
        await message.answer("📄 أرسل اسم ملف التشغيل الرئيسي (مثال: <code>main.py</code>):")


@user_router.message(UserStates.waiting_main_filename, F.text)
async def user_main_filename(message: Message, state: FSMContext):
    fn = message.text.strip()
    if not valid_main_file(fn):
        await message.answer("⚠️ اسم غير صالح، يجب أن ينتهي بـ <code>.py</code> ويحوي حروفاً إنجليزية وأرقاماً فقط:")
        return
    await state.update_data(main_file=fn)
    await state.set_state(UserStates.waiting_bot_file)
    await message.answer("📁 أرسل الآن ملف البوت بصيغة <b>(.py)</b>:")


async def finalize_upload(message: Message, state: FSMContext, bot: Bot, folder: Path,
                          main_py: Path, file_name: str, data: dict) -> bool:
    pkg = data["pkg"]
    uid = message.from_user.id
    if not await spend_points(uid, pkg["price_points"]):
        shutil.rmtree(folder, ignore_errors=True)
        await state.clear()
        await message.answer(f"❌ رصيدك غير كافٍ. تحتاج {pkg['price_points']} نقطة.", reply_markup=back_user())
        return False
    try:
        main_rel = main_py.relative_to(folder).as_posix()
        bot_id = await create_bot_upload(
            uid, main_py, safe_filename(file_name), main_rel, data["name"], data["token"],
            pkg["id"], pkg["price_points"], pkg["duration_days"], pkg["ram_mb"],
            pkg["cpu_percent"], pkg["disk_mb"],
        )
    except Exception:
        await update_points(uid, pkg["price_points"])
        shutil.rmtree(folder, ignore_errors=True)
        raise
    await state.clear()
    schedule_backup()
    for aid in await get_admin_ids():
        await notify(
            bot, aid,
            f"📥 طلب جديد #{bot_id}\n👤 المستخدم: <code>{uid}</code>\n🤖 البوت: {esc(data['name'])}",
            approval_kb(bot_id),
        )
    return True


@user_router.message(UserStates.waiting_bot_file, F.document)
async def user_bot_file_doc(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    file_name = doc.file_name or ""
    if not file_name.lower().endswith(".py"):
        await message.answer("⚠️ يرجى إرسال ملف بايثون يمتلك اللاحقة <code>.py</code> فقط.")
        return
    if (doc.file_size or 0) > MAX_UPLOAD_BYTES:
        await message.answer("⚠️ حجم الملف يتجاوز الحد المسموح.")
        return
    data = await state.get_data()
    folder = UPLOADS_DIR / uuid.uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    main_py = folder / data["main_file"]
    try:
        await bot.download(doc, destination=str(main_py))
        try:
            ast.parse(main_py.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise ValueError(f"الملف يحتوي خطأ برمجياً في السطر {exc.lineno}: {exc.msg}")
        if await finalize_upload(message, state, bot, folder, main_py, file_name, data):
            await message.answer("✅ تم رفع بوتك بنجاح وبانتظار موافقة الإدارة!", reply_markup=back_user())
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        await message.answer(f"❌ حدث خطأ: {esc(exc)}", reply_markup=back_user())


def safe_extract_zip(zip_path: Path, dest: Path):
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_FILES:
            raise ValueError("عدد الملفات داخل الأرشيف كبير جداً")
        if sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
            raise ValueError("حجم الملفات بعد فك الضغط كبير جداً")
        for info in infos:
            target = (dest / info.filename).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError("الأرشيف يحتوي مسارات غير آمنة")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError("الأرشيف يحتوي روابط رمزية غير مسموحة")
        written = 0
        for info in infos:
            target = dest / info.filename
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_ZIP_UNCOMPRESSED:
                        raise ValueError("حجم الملفات بعد فك الضغط كبير جداً")
                    out.write(chunk)


def find_main_py(folder: Path) -> Path | None:
    preferred = {"main.py": 0, "bot.py": 1, "app.py": 1, "run.py": 1, "start.py": 1, "index.py": 1}
    cands = []
    for p in folder.rglob("*.py"):
        rel = p.relative_to(folder)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        cands.append((preferred.get(p.name, 2), len(rel.parts), str(rel), p))
    if not cands:
        return None
    cands.sort(key=lambda c: c[:3])
    return cands[0][3]


def pkg_limit_bytes(pkg) -> int | None:
    """حد الباقة بالبايت، أو None إذا كانت بدون حد."""
    mb = int(pkg["disk_mb"] or 0) if pkg else 0
    return mb * 1024 * 1024 if mb > 0 else None


def big_file_kb(uid: int):
    link = web_panel.make_login_link(uid)
    rows = []
    if link.startswith("https://"):
        rows.append([("🌐 ارفع الملف من المتصفح (بدون حد)", link)])
    rows.append([("🔙 العودة للقائمة الرئيسية", "user_menu")])
    return kb(rows)


async def process_uploaded_zip(message: Message, state: FSMContext, bot: Bot, folder: Path,
                               zip_path: Path, file_name: str, data: dict, admin: bool):
    try:
        limit = None if admin else pkg_limit_bytes(data.get("pkg"))
        _, total = await asyncio.to_thread(web_panel.zip_info, zip_path)
        if limit is not None and total > limit:
            raise ValueError(
                f"حجم الملفات بعد فك الضغط ({fmt_mb(total // (1024 * 1024))}) أكبر من مساحة الباقة "
                f"({fmt_mb(data['pkg']['disk_mb'])}). اختر باقة أكبر."
            )
        note = await message.answer(f"📦 جاري فك الضغط ({fmt_mb(max(1, total // (1024 * 1024)))})...")
        await asyncio.to_thread(web_panel.extract_zip, zip_path, folder, limit)
        zip_path.unlink(missing_ok=True)
        main_py = find_main_py(folder)
        if not main_py:
            raise ValueError("لم يتم العثور على أي ملف بايثون (.py) داخل الملف المضغوط!")
        try:
            ast.parse(main_py.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise ValueError(f"الملف {main_py.name} يحتوي خطأ برمجياً في السطر {exc.lineno}: {exc.msg}")
        try:
            await note.delete()
        except Exception:
            pass
        if await finalize_upload(message, state, bot, folder, main_py, file_name, data):
            await message.answer(
                f"✅ تم رفع وفك الملف المضغوط بنجاح.\n📄 ملف التشغيل: <code>{esc(main_py.relative_to(folder).as_posix())}</code>\n"
                f"بانتظار موافقة الإدارة!",
                reply_markup=back_user(),
            )
    except zipfile.BadZipFile:
        shutil.rmtree(folder, ignore_errors=True)
        await message.answer("❌ الملف المضغوط تالف أو غير صالح.", reply_markup=back_user())
    except web_panel.ApiError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        await message.answer(f"❌ {esc(exc.message)}", reply_markup=back_user())
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        await message.answer(f"❌ حدث خطأ أثناء فك الملف المضغوط: {esc(exc)}", reply_markup=back_user())


@user_router.message(UserStates.waiting_zip_file, F.document)
async def user_zip_file_doc(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    file_name = doc.file_name or ""
    if not file_name.lower().endswith(".zip"):
        await message.answer("⚠️ يرجى إرسال ملف مضغوط يمتلك اللاحقة <code>.zip</code> فقط.")
        return
    data = await state.get_data()
    admin = await is_admin(message.from_user.id)
    size = doc.file_size or 0
    limit = None if admin else pkg_limit_bytes(data.get("pkg"))
    if limit is not None and size > limit:
        await message.answer(
            f"⚠️ الملف ({fmt_mb(size // (1024 * 1024))}) أكبر من مساحة الباقة ({fmt_mb(data['pkg']['disk_mb'])}).\n"
            "اختر باقة أكبر من /start.",
            reply_markup=back_user(),
        )
        return
    if size > tg_control.TG_DOWNLOAD_LIMIT:
        await message.answer(
            f"📦 الملف كبير ({fmt_mb(size // (1024 * 1024))}) وتيليجرام لا يسمح للبوتات باستلام ملفات أكبر من "
            f"{fmt_mb(tg_control.TG_DOWNLOAD_LIMIT // (1024 * 1024))}.\n\n"
            "✅ <b>الحل — اختر طريقة:</b>\n"
            "1️⃣ أرسل هنا <b>رابطاً مباشراً</b> للملف (يبدأ بـ https) وسأنزله أنا مباشرة.\n"
            "2️⃣ أو اضغط الزر لرفعه من المتصفح بدون أي حد.\n\n"
            "💡 للحصول على رابط مباشر: ارفع الملف على موقع مثل catbox.moe أو tmpfiles.org وانسخ رابط التحميل.",
            reply_markup=big_file_kb(message.from_user.id),
        )
        return
    folder = UPLOADS_DIR / uuid.uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    zip_path = folder / "bot.zip"
    try:
        await bot.download(doc, destination=str(zip_path), timeout=3600)
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        await message.answer(f"❌ تعذر استلام الملف: {esc(exc)}", reply_markup=back_user())
        return
    await process_uploaded_zip(message, state, bot, folder, zip_path, file_name, data, admin)


@user_router.message(UserStates.waiting_zip_file, F.text.regexp(r"^https?://"))
async def user_zip_file_url(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    admin = await is_admin(message.from_user.id)
    limit = None if admin else pkg_limit_bytes(data.get("pkg"))
    folder = UPLOADS_DIR / uuid.uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    note = await message.answer("⬇️ بدأ تنزيل الملف من الرابط...")
    t0 = time.time()

    async def progress(got, total):
        sp = got / max(1, time.time() - t0)
        pct = f" {got * 100 // total}%" if total else ""
        try:
            await note.edit_text(
                f"⬇️ جاري التنزيل{pct}\n{fmt_mb(got // (1024 * 1024))}"
                f"{' / ' + fmt_mb(total // (1024 * 1024)) if total else ''} — {fmt_mb(int(sp // (1024 * 1024)))}/s"
            )
        except Exception:
            pass

    try:
        path = await tg_control.download_url(message.text.strip(), folder, limit, not admin, progress)
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        await note.edit_text(f"❌ فشل التنزيل: {exc}\nتأكد أن الرابط مباشر (يحمّل الملف فوراً) ثم أرسله مرة أخرى.")
        return
    if not zipfile.is_zipfile(path):
        shutil.rmtree(folder, ignore_errors=True)
        await note.edit_text("❌ الملف الذي تم تنزيله ليس ZIP صالحاً. تأكد أن الرابط مباشر للملف وليس صفحة موقع.")
        return
    try:
        await note.delete()
    except Exception:
        pass
    zip_path = folder / "bot.zip"
    path.rename(zip_path)
    await process_uploaded_zip(message, state, bot, folder, zip_path, path.name, data, admin)


@user_router.message(StateFilter(UserStates))
async def user_state_fallback(message: Message):
    await message.answer("⚠️ إدخال غير صالح، أرسل ما هو مطلوب أو أرسل /start للإلغاء.")


@user_router.callback_query()
async def stale_callback(callback: CallbackQuery):
    await callback.answer("⚠️ هذا الزر لم يعد صالحاً، أرسل /start.", show_alert=True)


# =========================
# الحفظ الدائم في MongoDB
# =========================
async def _run_sync_up() -> dict:
    return await asyncio.to_thread(persistence.sync_up, _store, DATA_DIR, DB_PATH, UPLOADS_DIR)


async def backup_now() -> dict | None:
    """رفع لقطة الآن. يرجع None إن لم يكن MongoDB مفعّلاً."""
    if _store is None:
        return None
    return await _run_sync_up()


def schedule_backup():
    """نسخة سريعة بعد حدث مهم (رفع بوت، تعديل ملف...) دون تعطيل المستخدم."""
    global _backup_pending
    if _store is None or _backup_pending:
        return
    _backup_pending = True

    async def _go():
        global _backup_pending
        try:
            await asyncio.sleep(3)
            await _run_sync_up()
        except Exception:
            logging.exception("backup failed")
        finally:
            _backup_pending = False

    asyncio.create_task(_go())


async def backup_worker():
    while True:
        await asyncio.sleep(BACKUP_INTERVAL)
        try:
            rep_ = await _run_sync_up()
            if rep_["db"] == "uploaded" or rep_["bots_uploaded"] or rep_["bots_pruned"]:
                logging.info("☁️ MongoDB backup: %s", rep_)
        except Exception:
            logging.exception("periodic backup failed")


# =========================
# التشغيل العام
# =========================
async def on_error(event: ErrorEvent):
    logging.error("Unhandled error", exc_info=event.exception)
    upd = event.update
    try:
        if upd.callback_query:
            await upd.callback_query.answer("⚠️ حدث خطأ غير متوقع.", show_alert=True)
        elif upd.message:
            await upd.message.answer("⚠️ حدث خطأ غير متوقع، حاول مرة أخرى.")
    except Exception:
        pass
    return True


async def on_shutdown():
    # نوقف العمليات دون تغيير حالتها في القاعدة، ليُعاد تشغيلها تلقائياً عند الإقلاع القادم
    for bot_id, proc in list(_running_processes.items()):
        try:
            rec = await get_bot(bot_id)
            fpath = str(Path(rec["file_path"]).resolve()) if rec and rec["file_path"] else ""
            await terminate_process(bot_id, proc.pid, fpath)
        except Exception:
            logging.exception("shutdown error")


async def main():
    global _store
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN غير مضبوط.")
    if MONGO_URI:
        try:
            _store = await asyncio.to_thread(persistence.MongoStore, MONGO_URI, MONGO_DB_NAME)
            rep_ = await asyncio.to_thread(persistence.sync_down, _store, DATA_DIR, DB_PATH, UPLOADS_DIR)
            logging.info("☁️ MongoDB متصل. استرجاع: %s", rep_)
        except Exception:
            _store = None
            logging.exception(
                "❌ تعذّر الاتصال بـ MongoDB — سيعمل البوت محلياً فقط وبياناته قد تضيع عند إعادة تشغيل الاستضافة. "
                "تأكد من MONGO_URI وأن Network Access يسمح بـ 0.0.0.0/0."
            )
    else:
        logging.warning("⚠️ MONGO_URI غير مضبوط: البيانات محلية فقط وقد تضيع عند إعادة تشغيل الاستضافة.")
    await init_db()
    session = None
    if TELEGRAM_API_SERVER:
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import TelegramAPIServer
        session = AiohttpSession(api=TelegramAPIServer.from_base(TELEGRAM_API_SERVER, is_local=True))
        logging.info("📡 استخدام سيرفر Bot API محلي: %s (حد الملفات 2GB)", TELEGRAM_API_SERVER)
    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp = Dispatcher()

    mw = AccessMiddleware()
    dp.message.outer_middleware(mw)
    dp.callback_query.outer_middleware(mw)
    # أوامر التحكم الكامل تأتي أولاً حتى تعمل في أي حالة
    dp.include_router(tg_control.setup(sys.modules[__name__], dp))
    dp.include_router(admin_router)
    dp.include_router(user_router)
    dp.errors.register(on_error)

    # تحذير مبكر إذا كان البوت غير مشرف في إحدى قنوات الاشتراك الإجباري
    for ch in await list_force_channels():
        try:
            member = await bot.get_chat_member(ch["chat_id"], bot.id)
            if member.status not in ("administrator", "creator"):
                logging.warning("⚠️ البوت ليس مشرفاً في %s، لن يعمل الاشتراك الإجباري لها.", ch["chat_id"])
        except Exception as exc:
            logging.warning("⚠️ تعذر الوصول للقناة %s: %s", ch["chat_id"], exc)

    tasks = [
        asyncio.create_task(process_monitor_worker(bot)),
        asyncio.create_task(resume_running_bots()),
    ]
    if _store is not None:
        tasks.append(asyncio.create_task(backup_worker()))
        schedule_backup()
    # لوحة التحكم عبر المتصفح (تعمل على المنفذ PORT الذي تعطيه Railway)
    web_runner = None
    if os.getenv("WEB_PANEL", "1") != "0":
        try:
            web_runner = await web_panel.start(sys.modules[__name__], bot)
        except Exception:
            logging.exception("❌ تعذر تشغيل لوحة التحكم عبر المتصفح")
    await tg_control.on_startup(bot)
    # لا نحذف التحديثات المعلقة حتى لا تضيع مدفوعات لم تُعالج
    await bot.delete_webhook(drop_pending_updates=False)
    try:
        await dp.start_polling(bot)
    finally:
        for t in tasks:
            t.cancel()
        if web_runner is not None:
            await web_runner.cleanup()
        await on_shutdown()
        if _store is not None:
            try:
                await asyncio.wait_for(_run_sync_up(), timeout=60)
                logging.info("☁️ تم حفظ نسخة أخيرة في MongoDB قبل الإغلاق.")
            except Exception:
                logging.exception("final backup failed")
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    if tg_control.REBOOT:
        # إعادة تشغيل الاستضافة من داخل البوت (/reboot) — تُطبق تحديثات /update
        boot = BASE_DIR / "boot.py"
        target = boot if boot.exists() else BASE_DIR / "main.py"
        os.execv(sys.executable, [sys.executable, str(target)])
