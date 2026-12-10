# -*- coding: utf-8 -*-
"""
التحكم الكامل من داخل تيليجرام بالأوامر — بدون فتح Railway أو الموقع.

أوامر المستخدم (لبوتاته فقط):
  /help /bots /info /run /stop /restart /logs /ls /cat /get /edit /put /putzip
  /unzip /url /rm /mkdir /mv /setmain /pip /sh /cancel

أوامر الأدمن:
  /allbots /approve /reject /limits /addpts /ban /unban
  /host /hostlog /x /update /reboot /rollback /rw
"""
import asyncio
import ast
import inspect
import ipaddress
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import aiohttp
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import web_panel as wp

m = None          # موديول البوت الرئيسي
_dp = None        # Dispatcher (لإعادة التشغيل)
REBOOT = False    # يقرأه main.py بعد إيقاف البوت لإعادة تشغيل العملية

MB = 1024 * 1024
LOCAL_API = bool(os.getenv("TELEGRAM_API_SERVER", "").strip())
TG_DOWNLOAD_LIMIT = (2000 if LOCAL_API else 20) * MB   # حد تيليجرام لتنزيل الملفات من المحادثة
TG_SEND_LIMIT = (2000 if LOCAL_API else 50) * MB       # حد تيليجرام لإرسال الملفات
URL_MAX_USER = int(os.getenv("URL_MAX_MB", "2048")) * MB

router = Router(name="tg_control")


class Ctl(StatesGroup):
    edit = State()
    put = State()


class CtlError(Exception):
    pass


# =========================
# أدوات
# =========================
def esc(s) -> str:
    return m.esc(s)


def args_of(message: Message, maxsplit: int = -1) -> list[str]:
    text = message.text or message.caption or ""
    parts = text.split(maxsplit=maxsplit if maxsplit > 0 else -1)
    if maxsplit > 0:
        return parts[1:]
    try:
        return shlex.split(text)[1:]
    except ValueError:
        return text.split()[1:]


def guard(func):
    wanted = set(inspect.signature(func).parameters) - {"message"}

    async def wrapper(message: Message, **kw):
        kw = {k: v for k, v in kw.items() if k in wanted}
        try:
            return await func(message, **kw)
        except CtlError as e:
            await message.answer(f"⚠️ {e}")   # رسائلنا الداخلية (القيم داخلها مهرّبة مسبقاً)
        except wp.ApiError as e:
            await message.answer(f"⚠️ {esc(e.message)}")
        except Exception as e:
            logging.exception("tg_control")
            await message.answer(f"❌ خطأ: <code>{esc(e)}</code>")
    wrapper.__name__ = func.__name__
    return wrapper


async def is_admin(uid: int) -> bool:
    return await m.is_admin(uid)


async def get_own_bot(message: Message, bid, edit: bool = False):
    try:
        bid = int(str(bid).lstrip("#"))
    except (TypeError, ValueError):
        raise CtlError("اكتب رقم البوت. شاهد أرقام بوتاتك بالأمر /bots")
    rec = await m.get_bot(bid)
    uid = message.from_user.id
    admin = await is_admin(uid)
    if not rec or (rec["user_id"] != uid and not admin):
        raise CtlError(f"البوت #{bid} غير موجود أو ليس لك")
    if edit and not admin and rec["status"] not in m.ACTIVE_STATUSES:
        raise CtlError("لا يمكن تعديل هذا البوت في حالته الحالية")
    paths = m.record_paths(rec)
    if not paths:
        raise CtlError("مسار البوت غير صالح")
    fp, root, log = paths
    root.mkdir(parents=True, exist_ok=True)
    return rec, admin, fp, root, log


async def quota(rec, root: Path, adding: int, admin: bool):
    if admin:
        return
    limit = int(rec["disk_mb"] or 0) * MB
    if limit <= 0:
        return
    used = await asyncio.to_thread(wp.dir_size, root)
    if used + adding > limit:
        raise CtlError(f"المساحة لا تكفي: مستخدم {wp.human(used)} + {wp.human(adding)} > {wp.human(limit)}")


def rel(root: Path, p: Path) -> str:
    r = wp.rel_of(root, p)
    return r if r != "." else ""


async def send_out(message: Message, title: str, text: str, fname: str = "output.txt"):
    text = text if text is not None else ""
    if len(text) <= 3600:
        await message.answer(f"{title}\n<pre>{esc(text) if text.strip() else '(لا يوجد ناتج)'}</pre>")
    else:
        await message.answer_document(BufferedInputFile(text.encode("utf-8", "replace"), fname), caption=title[:1000])


async def fetch_document(message: Message, bot: Bot, dest: Path):
    doc = message.document or (message.reply_to_message.document if message.reply_to_message else None)
    if not doc:
        raise CtlError("أرسل ملفاً مع الأمر في التعليق (Caption)، أو رد على ملف بالأمر")
    if (doc.file_size or 0) > TG_DOWNLOAD_LIMIT:
        raise CtlError(
            f"الملف {wp.human(doc.file_size)} أكبر من حد تيليجرام ({wp.human(TG_DOWNLOAD_LIMIT)}).\n"
            "ارفعه بأحد الطرق التالية:\n• <code>/url رقم_البوت الرابط_المباشر</code>\n• أو لوحة المتصفح /panel"
            + ("" if LOCAL_API else "\n• أو فعّل سيرفر Bot API المحلي (حد 2GB) — انظر README")
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    await bot.download(doc, destination=str(dest), timeout=3600)
    return doc


def bot_line(b) -> str:
    st = {"running": "🟢", "stopped": "🔴", "crashed": "💥", "pending": "⏳", "approved": "🟡",
          "expired": "⌛", "rejected": "⛔"}.get(b["status"], "⚪")
    return f"{st} <code>#{b['id']}</code> {esc(b['bot_name'])} — {esc(b['status'])}"


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=c) for t, c in r] for r in rows])


# =========================
# المساعدة
# =========================
HELP_USER = """🧭 <b>التحكم الكامل بالأوامر</b>
(ID = رقم البوت، تراه بالأمر /bots)

<b>📋 عام</b>
/bots — بوتاتي وأرقامها
/info ID — تفاصيل ومساحة البوت
/panel — رابط لوحة التحكم في المتصفح

<b>▶️ التشغيل</b>
/run ID · /stop ID · /restart ID
/logs ID [عدد_الأسطر] — السجل

<b>📁 الملفات</b>
/ls ID [مجلد] — عرض الملفات
/cat ID ملف — قراءة ملف
/get ID [ملف/مجلد] — تحميل (المجلد يصلك ZIP)
/edit ID ملف — تعديل ملف (أرسل المحتوى الجديد نصاً أو ملفاً)
/put ID [مجلد] — رفع ملف (أرسل الملف مع الأمر في التعليق)
/putzip ID [مجلد] — رفع ZIP وفكه مباشرة
/unzip ID ملف.zip [مجلد] — فك ملف مضغوط موجود
/url ID رابط [مجلد] [unzip] — تنزيل ملف من رابط مباشر (بدون حد تيليجرام)
/rm ID مسار · /mkdir ID مجلد · /mv ID من إلى
/setmain ID ملف.py — تغيير ملف التشغيل

<b>📦 المكتبات والطرفية</b>
/pip ID مكتبة1 مكتبة2 — تثبيت مكتبات
/sh ID أمر — تنفيذ أمر في مجلد البوت
/cancel — إلغاء العملية الحالية

💡 أمثلة:
<code>/edit 3 main.py</code>
<code>/put 3 handlers</code> ← مع إرفاق الملف
<code>/url 3 https://example.com/bot.zip . unzip</code>"""

HELP_ADMIN = """

👑 <b>أوامر الأدمن</b>
/allbots — كل البوتات
/approve ID · /reject ID
/limits ID disk=2048 ram=512 cpu=100 days=30 — تكبير موارد بوت
/addpts UID عدد (سالب للخصم) · /ban UID · /unban UID
/host — حالة السيرفر · /hostlog — سجل الاستضافة
/x أمر — طرفية السيرفر (المالك)
/update [مسار] — تحديث كود الاستضافة: أرسل ملف .py/.zip مع الأمر (المالك)
/reboot — إعادة تشغيل الاستضافة · /rollback — إلغاء التحديثات
/rw status|vars|set K V|del K|redeploy — التحكم في Railway

🔓 الأدمن بدون حد مساحة. للملفات الأكبر من حد تيليجرام استخدم /url أو /panel."""


@router.message(Command("help", "commands", "cmd"))
async def cmd_help(message: Message):
    text = HELP_USER + (HELP_ADMIN if await is_admin(message.from_user.id) else "")
    await message.answer(text)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("✅ تم الإلغاء.")


# =========================
# البوتات والتشغيل
# =========================
@router.message(Command("bots", "mybots"))
@guard
async def cmd_bots(message: Message):
    bots = await m.get_user_bots(message.from_user.id)
    if not bots:
        await message.answer("لا توجد لديك بوتات بعد. ارفع بوتاً من /start أو /panel")
        return
    await message.answer("🤖 <b>بوتاتك</b>\n\n" + "\n".join(bot_line(b) for b in bots) + "\n\nℹ️ /help لكل الأوامر")


@router.message(Command("info"))
@guard
async def cmd_info(message: Message):
    a = args_of(message)
    rec, admin, fp, root, _ = await get_own_bot(message, a[0] if a else None)
    used = await asyncio.to_thread(wp.dir_size, root)
    alive = await m.is_bot_alive(rec)
    await message.answer(
        f"🤖 <b>{esc(rec['bot_name'])}</b> <code>#{rec['id']}</code>\n"
        f"الحالة: {esc(rec['status'])} {'🟢 العملية تعمل' if alive else ''}\n"
        f"📄 ملف التشغيل: <code>{esc(rel(root, fp) if fp.exists() else rec['main_file'])}</code>\n"
        f"💾 المساحة: {wp.human(used)} / {m.fmt_mb(rec['disk_mb'])}\n"
        f"🧠 RAM {rec['ram_mb']}MB · CPU {rec['cpu_percent']}%\n"
        f"⏳ ينتهي: {esc((rec['expires_at'] or '—').replace('T', ' ')[:16])}\n"
        f"👤 المالك: <code>{rec['user_id']}</code>"
    )


async def _action(message: Message, action: str):
    a = args_of(message)
    rec, admin, *_ = await get_own_bot(message, a[0] if a else None)
    bid = rec["id"]
    if action == "stop":
        await m.stop_bot(bid)
        await message.answer(f"⏹ تم إيقاف #{bid}")
        return
    msg = await message.answer("⏳ جاري التشغيل وتجهيز المكتبات...")
    if action == "restart":
        await m.stop_bot(bid)
    m._restart_history[bid].clear()
    ok, text = await m.start_bot(bid)
    await msg.edit_text(text + ("" if ok else f"\n\nشاهد السجل: <code>/logs {bid}</code>"))


@router.message(Command("run", "start_bot"))
@guard
async def cmd_run(message: Message):
    await _action(message, "start")


@router.message(Command("stop"))
@guard
async def cmd_stop(message: Message):
    await _action(message, "stop")


@router.message(Command("restart"))
@guard
async def cmd_restart(message: Message):
    await _action(message, "restart")


@router.message(Command("logs", "log"))
@guard
async def cmd_logs(message: Message):
    a = args_of(message)
    rec, admin, fp, root, log = await get_own_bot(message, a[0] if a else None)
    n = 60
    if len(a) > 1 and a[1].isdigit():
        n = min(int(a[1]), 5000)
    text = m.tail_text(log, 400_000)
    lines = text.splitlines()[-n:]
    await send_out(message, f"📄 سجل #{rec['id']} (آخر {len(lines)} سطر)", "\n".join(lines) or "السجل فارغ", "bot.log")


# =========================
# الملفات
# =========================
ICON = {"py": "🐍", "zip": "📦", "json": "🧾", "txt": "📄", "log": "📋", "db": "🗄", "env": "🔐", "md": "📝"}


@router.message(Command("ls", "files"))
@guard
async def cmd_ls(message: Message):
    a = args_of(message)
    rec, admin, fp, root, _ = await get_own_bot(message, a[0] if a else None)
    d = wp.safe_join(root, a[1] if len(a) > 1 else "")
    if not d.is_dir():
        raise CtlError("المجلد غير موجود")
    items = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    lines = []
    for p in items[:150]:
        try:
            if p.is_dir():
                lines.append(f"📁 {p.name}/")
            else:
                mark = " ⭐" if p.resolve() == fp.resolve() else ""
                lines.append(f"{ICON.get(p.suffix.lstrip('.').lower(), '📄')} {p.name}  ({wp.human(p.stat().st_size)}){mark}")
        except OSError:
            pass
    more = f"\n… و {len(items) - 150} عنصر آخر" if len(items) > 150 else ""
    path = rel(root, d) or "/"
    await send_out(message, f"📂 <b>#{rec['id']}</b> <code>{esc(path)}</code> — {len(items)} عنصر",
                   ("\n".join(lines) or "(فارغ)") + more)


@router.message(Command("cat"))
@guard
async def cmd_cat(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/cat ID ملف</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0])
    p = wp.safe_join(root, a[1])
    if not p.is_file():
        raise CtlError("الملف غير موجود")
    size = p.stat().st_size
    raw = p.read_bytes()[: 4 * MB]
    if b"\x00" in raw[:8192] or size > 4 * MB:
        await _send_file(message, p, f"📄 {rel(root, p)}")
        return
    await send_out(message, f"📄 <code>{esc(rel(root, p))}</code> ({wp.human(size)})", raw.decode("utf-8", "replace"), p.name)


async def _send_file(message: Message, p: Path, caption: str):
    size = p.stat().st_size
    if size > TG_SEND_LIMIT:
        raise CtlError(f"الملف {wp.human(size)} أكبر من حد إرسال تيليجرام ({wp.human(TG_SEND_LIMIT)}). حمّله من /panel")
    await message.answer_document(FSInputFile(p, filename=p.name), caption=caption[:1000],
                                  request_timeout=3600)


@router.message(Command("get", "download"))
@guard
async def cmd_get(message: Message):
    a = args_of(message)
    rec, admin, fp, root, _ = await get_own_bot(message, a[0] if a else None)
    p = wp.safe_join(root, a[1] if len(a) > 1 else "")
    if not p.exists():
        raise CtlError("غير موجود")
    if p.is_file():
        await _send_file(message, p, f"📄 {rel(root, p)}")
        return
    note = await message.answer("⏳ جاري ضغط المجلد...")
    out = wp.tmp_dir() / f"{(rec['bot_name'] if p == root.resolve() else p.name) or 'bot'}_{secrets.token_hex(3)}.zip"
    out = out.with_name(m.safe_filename(out.name) or "bot.zip")
    try:
        await asyncio.to_thread(wp.make_zip, p, out)
        await _send_file(message, out, f"📦 {rel(root, p) or rec['bot_name']} (بدون venv)")
        await note.delete()
    finally:
        out.unlink(missing_ok=True)


@router.message(Command("rm", "del"))
@guard
async def cmd_rm(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/rm ID مسار</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    p = wp.safe_join(root, a[1])
    if p == root.resolve():
        raise CtlError("لا يمكن حذف المجلد الرئيسي")
    if p.resolve() == fp.resolve():
        raise CtlError("لا يمكن حذف ملف التشغيل. غيّره أولاً بـ /setmain")
    if not p.exists() and not p.is_symlink():
        raise CtlError("غير موجود")
    if p.is_dir() and not p.is_symlink():
        await asyncio.to_thread(shutil.rmtree, p, True)
    else:
        p.unlink()
    m.schedule_backup()
    await message.answer(f"🗑 تم حذف <code>{esc(a[1])}</code>")


@router.message(Command("mkdir"))
@guard
async def cmd_mkdir(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/mkdir ID مجلد</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    p = wp.safe_join(root, a[1])
    p.mkdir(parents=True, exist_ok=True)
    await message.answer(f"📁 تم إنشاء <code>{esc(rel(root, p))}</code>")


@router.message(Command("mv", "rename"))
@guard
async def cmd_mv(message: Message):
    a = args_of(message)
    if len(a) < 3:
        raise CtlError("الاستخدام: <code>/mv ID المصدر الوجهة</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    src, dst = wp.safe_join(root, a[1]), wp.safe_join(root, a[2])
    if src == root.resolve() or not src.exists():
        raise CtlError("المصدر غير موجود")
    if dst.is_dir():
        dst = wp.child_of(root, dst, src.name)
    if dst.exists():
        raise CtlError("الوجهة موجودة مسبقاً")
    if src.is_dir() and (dst == src or src in dst.parents):
        raise CtlError("لا يمكن نقل مجلد داخل نفسه")
    if src.resolve() == fp.resolve():
        raise CtlError("لا يمكن نقل ملف التشغيل. غيّره أولاً بـ /setmain")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    m.schedule_backup()
    await message.answer(f"✅ <code>{esc(rel(root, src))}</code> ← <code>{esc(rel(root, dst))}</code>")


@router.message(Command("setmain"))
@guard
async def cmd_setmain(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/setmain ID ملف.py</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    p = wp.safe_join(root, a[1])
    if not p.is_file() or p.suffix != ".py":
        raise CtlError("اختر ملف .py موجود")
    async with m.connect() as db:
        await db.execute("UPDATE bots SET file_path=?, main_file=? WHERE id=?", (str(p), rel(root, p), rec["id"]))
        await db.commit()
    m.schedule_backup()
    await message.answer(f"⭐ ملف التشغيل الآن: <code>{esc(rel(root, p))}</code>\nأعد التشغيل: <code>/restart {rec['id']}</code>")


# ----- التعديل -----
@router.message(Command("edit", "write"))
@guard
async def cmd_edit(message: Message, state: FSMContext):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/edit ID ملف</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    p = wp.safe_join(root, a[1])
    if p == root.resolve() or p.is_dir():
        raise CtlError("اختر ملفاً وليس مجلداً")
    await state.set_state(Ctl.edit)
    await state.update_data(bid=rec["id"], path=rel(root, p))
    exists = p.exists()
    if exists and p.stat().st_size <= TG_SEND_LIMIT:
        await message.answer_document(FSInputFile(p, filename=p.name), caption="📄 المحتوى الحالي")
    await message.answer(
        f"✏️ {'تعديل' if exists else 'إنشاء'} <code>{esc(rel(root, p))}</code> في #{rec['id']}\n\n"
        "أرسل الآن <b>المحتوى الجديد كاملاً</b>:\n• كرسالة نصية (للملفات الصغيرة)\n• أو كملف (لأي حجم)\n\n/cancel للإلغاء"
    )


@router.message(Ctl.edit, F.text & ~F.text.startswith("/"))
@router.message(Ctl.edit, F.document)
@guard
async def on_edit_content(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    rec, admin, fp, root, _ = await get_own_bot(message, data.get("bid"), edit=True)
    p = wp.safe_join(root, data.get("path"))
    tmp = wp.tmp_dir() / f"edit_{secrets.token_hex(6)}"
    try:
        if message.document:
            await fetch_document(message, bot, tmp)
        else:
            tmp.write_text(message.text, encoding="utf-8")
        size = tmp.stat().st_size
        old = p.stat().st_size if p.exists() else 0
        await quota(rec, root, max(0, size - old), admin)
        warn = ""
        if p.suffix == ".py":
            try:
                ast.parse(tmp.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError as exc:
                warn = f"\n⚠️ تنبيه: خطأ برمجي في السطر {exc.lineno}: {esc(exc.msg)}"
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp), str(p))
    finally:
        tmp.unlink(missing_ok=True)
    if p.name == "requirements.txt":
        (root / ".requirements_installed").unlink(missing_ok=True)
    await state.clear()
    m.schedule_backup()
    await message.answer(
        f"💾 تم حفظ <code>{esc(rel(root, p))}</code> ({wp.human(size)}){warn}",
        reply_markup=kb([[("⟳ إعادة تشغيل البوت", f"ctl_restart:{rec['id']}")]]),
    )


@router.callback_query(F.data.startswith("ctl_restart:"))
async def cb_restart(callback: CallbackQuery):
    bid = int(callback.data.split(":")[1])
    rec = await m.get_bot(bid)
    if not rec or (rec["user_id"] != callback.from_user.id and not await is_admin(callback.from_user.id)):
        await callback.answer("غير مسموح", show_alert=True)
        return
    await callback.answer("⏳ جاري إعادة التشغيل...")
    await m.stop_bot(bid)
    m._restart_history[bid].clear()
    ok, text = await m.start_bot(bid)
    await callback.message.answer(text)


# ----- الرفع -----
async def _save_upload(message: Message, bot: Bot, bid, dir_arg: str, extract: bool):
    rec, admin, fp, root, _ = await get_own_bot(message, bid, edit=True)
    dest_dir = wp.safe_join(root, dir_arg or "")
    doc = message.document or (message.reply_to_message.document if message.reply_to_message else None)
    if not doc:
        raise CtlError("أرفق الملف")
    name = wp.valid_name(Path(doc.file_name or "file.bin").name)
    if not admin:
        await quota(rec, root, doc.file_size or 0, admin)
    note = await message.answer(f"⏳ جاري استلام {esc(name)} ({wp.human(doc.file_size or 0)})...")
    tmp = wp.tmp_dir() / f"tg_{secrets.token_hex(8)}"
    try:
        await fetch_document(message, bot, tmp)
        if extract:
            if not zipfile.is_zipfile(tmp):
                raise CtlError("الملف ليس ZIP صالحاً")
            _, total = await asyncio.to_thread(wp.zip_info, tmp)
            await quota(rec, root, total, admin)
            await asyncio.to_thread(wp.extract_zip, tmp, dest_dir, None if admin or int(rec["disk_mb"] or 0) <= 0 else int(rec["disk_mb"]) * MB)
            text = f"📦 تم فك <code>{esc(name)}</code> ({wp.human(total)}) في <code>/{esc(rel(root, dest_dir))}</code>"
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = wp.child_of(root, dest_dir, name)
            if target.is_dir():
                raise CtlError("يوجد مجلد بنفس الاسم")
            shutil.move(str(tmp), str(target))
            if target.name == "requirements.txt":
                (root / ".requirements_installed").unlink(missing_ok=True)
            text = f"✅ تم رفع <code>{esc(rel(root, target))}</code> ({wp.human(target.stat().st_size)})"
    finally:
        tmp.unlink(missing_ok=True)
    m.schedule_backup()
    await note.edit_text(text, reply_markup=kb([[("⟳ إعادة تشغيل البوت", f"ctl_restart:{rec['id']}")]]))


@router.message(Command("put", "upload", "putzip"))
@guard
async def cmd_put(message: Message, state: FSMContext, bot: Bot):
    a = args_of(message)
    cmd = (message.text or message.caption or "").split()[0].lower()
    extract = "putzip" in cmd
    if not a:
        raise CtlError("الاستخدام: أرسل ملفاً واكتب في التعليق <code>/put ID [مجلد]</code>")
    if message.document or (message.reply_to_message and message.reply_to_message.document):
        await _save_upload(message, bot, a[0], a[1] if len(a) > 1 else "", extract)
        return
    await get_own_bot(message, a[0], edit=True)
    await state.set_state(Ctl.put)
    await state.update_data(bid=a[0], dir=a[1] if len(a) > 1 else "", extract=extract)
    await message.answer(f"📤 أرسل الآن الملف{' المضغوط (.zip)' if extract else ''} — حد تيليجرام {wp.human(TG_DOWNLOAD_LIMIT)}.\n/cancel للإلغاء")


@router.message(Ctl.put, F.document)
@guard
async def on_put_doc(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    await _save_upload(message, bot, data.get("bid"), data.get("dir", ""), data.get("extract", False))


@router.message(Command("unzip", "extract"))
@guard
async def cmd_unzip(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/unzip ID ملف.zip [مجلد]</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    src = wp.safe_join(root, a[1])
    if not src.is_file() or not zipfile.is_zipfile(src):
        raise CtlError("ليس ملف ZIP صالحاً")
    dest = wp.safe_join(root, a[2]) if len(a) > 2 else src.parent
    _, total = await asyncio.to_thread(wp.zip_info, src)
    await quota(rec, root, total, admin)
    note = await message.answer("⏳ جاري فك الضغط...")
    await asyncio.to_thread(wp.extract_zip, src, dest, None if admin or int(rec["disk_mb"] or 0) <= 0 else int(rec["disk_mb"]) * MB)
    m.schedule_backup()
    await note.edit_text(f"📦 تم فك {esc(src.name)} ({wp.human(total)}) في <code>/{esc(rel(root, dest))}</code>")


# ----- التنزيل من رابط -----
async def _check_public(host: str):
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None)
    except socket.gaierror:
        raise CtlError("تعذر الوصول إلى الرابط")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise CtlError("هذا الرابط غير مسموح")


def _name_from(resp, url: str) -> str:
    cd = resp.headers.get("Content-Disposition", "")
    mt = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
    name = unquote(mt.group(1)) if mt else unquote(Path(urlparse(url).path).name)
    name = Path(name).name.strip()
    return re.sub(r"[\\/\x00]", "_", name)[:200] or "download.bin"


async def download_url(url: str, dest_dir: Path, max_bytes: int | None, check_ip: bool, progress) -> Path:
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0 HostingBot"}) as s:
        for _ in range(8):
            u = urlparse(url)
            if u.scheme not in ("http", "https") or not u.hostname:
                raise CtlError("الرابط يجب أن يبدأ بـ http أو https")
            if check_ip:
                await _check_public(u.hostname)
            async with s.get(url, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                    url = urljoin(url, resp.headers["Location"])
                    continue
                if resp.status != 200:
                    raise CtlError(f"السيرفر رد بالحالة {resp.status}")
                total = resp.content_length
                if max_bytes is not None and total and total > max_bytes:
                    raise CtlError(f"الملف {wp.human(total)} أكبر من المساحة المتاحة {wp.human(max_bytes)}")
                name = _name_from(resp, url)
                tmp = dest_dir / f".dl_{secrets.token_hex(6)}"
                got, last = 0, 0.0
                try:
                    with open(tmp, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1 << 20):
                            got += len(chunk)
                            if max_bytes is not None and got > max_bytes:
                                raise CtlError("تجاوز الملف المساحة المتاحة")
                            await asyncio.to_thread(f.write, chunk)
                            if time.time() - last > 4:
                                last = time.time()
                                await progress(got, total)
                    target = dest_dir / name
                    if target.exists() and target.is_dir():
                        target = dest_dir / (name + ".download")
                    os.replace(tmp, target)
                    return target
                finally:
                    if tmp.exists():
                        tmp.unlink(missing_ok=True)
        raise CtlError("تحويلات كثيرة في الرابط")


@router.message(Command("url", "wget"))
@guard
async def cmd_url(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/url ID الرابط [مجلد] [unzip]</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    rest = a[2:]
    do_unzip = any(x.lower() in ("unzip", "--unzip", "فك") for x in rest)
    rest = [x for x in rest if x.lower() not in ("unzip", "--unzip", "فك")]
    dest = wp.safe_join(root, rest[0] if rest else "")
    dest.mkdir(parents=True, exist_ok=True)
    max_bytes = None
    if not admin:
        limit = int(rec["disk_mb"] or 0) * MB
        used = await asyncio.to_thread(wp.dir_size, root)
        max_bytes = min(URL_MAX_USER, max(0, limit - used)) if limit > 0 else URL_MAX_USER
    note = await message.answer("⏳ بدأ التنزيل...")
    t0 = time.time()

    async def progress(got, total):
        sp = got / max(1, time.time() - t0)
        pct = f" {got * 100 // total}%" if total else ""
        try:
            await note.edit_text(f"⬇️ جاري التنزيل{pct}\n{wp.human(got)}{' / ' + wp.human(total) if total else ''} — {wp.human(sp)}/s")
        except Exception:
            pass

    target = await download_url(a[1], dest, max_bytes, not admin, progress)
    text = f"✅ تم التنزيل: <code>{esc(rel(root, target))}</code> ({wp.human(target.stat().st_size)})"
    if do_unzip:
        if not zipfile.is_zipfile(target):
            raise CtlError("الملف الذي تم تنزيله ليس ZIP")
        _, total = await asyncio.to_thread(wp.zip_info, target)
        try:
            await quota(rec, root, total, admin)
            await note.edit_text(text + "\n⏳ جاري فك الضغط...")
            await asyncio.to_thread(wp.extract_zip, target, dest, None if admin or int(rec["disk_mb"] or 0) <= 0 else int(rec["disk_mb"]) * MB)
        finally:
            target.unlink(missing_ok=True)
        text = f"📦 تم التنزيل وفك الضغط ({wp.human(total)}) في <code>/{esc(rel(root, dest))}</code>"
    m.schedule_backup()
    await note.edit_text(text, reply_markup=kb([[("⟳ إعادة تشغيل البوت", f"ctl_restart:{rec['id']}")]]))


# ----- المكتبات والطرفية -----
@router.message(Command("pip"))
@guard
async def cmd_pip(message: Message):
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/pip ID مكتبة1 مكتبة2</code>\nأو <code>/pip ID reinstall</code> لإعادة تثبيت requirements.txt")
    rec, admin, fp, root, log = await get_own_bot(message, a[0], edit=True)
    pkgs = a[1:]
    reinstall = pkgs == ["reinstall"]
    if reinstall:
        (root / ".requirements_installed").unlink(missing_ok=True)
        pkgs = []
    elif len(pkgs) > 30 or not all(wp.PIP_ARG_RE.match(p) and not p.startswith("-") for p in pkgs):
        raise CtlError("أسماء مكتبات غير صالحة")
    note = await message.answer("⏳ جاري التثبيت... قد يأخذ دقائق")
    py = await m.ensure_environment(root, fp.parent, log)
    rc = 0
    if pkgs:
        rc = await m.run_logged(
            [str(py), "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", *pkgs],
            log, 900, m.build_env(root),
        )
    tail = "\n".join(m.tail_text(log, 6000).splitlines()[-25:])
    await note.edit_text(
        f"{'✅ تم التثبيت' if rc == 0 else '❌ فشل التثبيت'} {esc(' '.join(pkgs) or 'requirements.txt')}\n<pre>{esc(tail[-3500:])}</pre>"
    )


@router.message(Command("sh", "term", "bash"))
@guard
async def cmd_sh(message: Message):
    a = args_of(message, maxsplit=2)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/sh ID الأمر</code>\nمثال: <code>/sh 3 ls -la</code>")
    rec, admin, fp, root, _ = await get_own_bot(message, a[0], edit=True)
    if not admin and await m.get_setting("web_user_terminal", "0") != "1":
        raise CtlError("الطرفية غير مفعّلة للمستخدمين من الإدارة")
    env = m.build_env(root, rec["bot_token"] or "")
    vb = m.venv_python(root).parent
    if vb.exists():
        env["PATH"] = f"{vb}:{env['PATH']}"
        env["VIRTUAL_ENV"] = str(root / "venv")
    note = await message.answer("⏳ ...")
    rc, out = await wp._run_shell(a[1], root, env, 300 if admin else 120)
    await m.audit(message.from_user.id, "tg_sh", f"{rec['id']}: {a[1][:200]}")
    await note.delete()
    await send_out(message, f"⌨️ <code>{esc(a[1][:200])}</code>{'' if rc == 0 else f' [exit {rc}]'}", out)


# =========================
# أوامر الأدمن
# =========================
async def need_admin(message: Message, super_only: bool = False):
    uid = message.from_user.id
    if super_only and uid != m.SUPER_ADMIN_ID:
        raise CtlError("هذا الأمر للمالك فقط")
    if not await is_admin(uid):
        raise CtlError("هذا الأمر للمشرفين فقط")


@router.message(Command("allbots"))
@guard
async def cmd_allbots(message: Message):
    await need_admin(message)
    async with m.connect() as db:
        db.row_factory = m.aiosqlite.Row
        rows = await (await db.execute("SELECT * FROM bots ORDER BY id DESC LIMIT 300")).fetchall()
    text = "\n".join(f"{bot_line(b)} · 👤<code>{b['user_id']}</code>" for b in rows) or "لا توجد بوتات"
    if len(text) > 3800:
        await message.answer_document(BufferedInputFile(re.sub(r"<[^>]+>", "", text).encode(), "bots.txt"), caption="🤖 كل البوتات")
    else:
        await message.answer("🤖 <b>كل البوتات</b>\n\n" + text)


@router.message(Command("approve", "reject"))
@guard
async def cmd_approve(message: Message, bot: Bot):
    await need_admin(message)
    a = args_of(message)
    cmd = (message.text or "").split()[0].lstrip("/").split("@")[0]
    rec = await m.get_bot(int(a[0])) if a and a[0].isdigit() else None
    if not rec or rec["status"] != "pending":
        raise CtlError("الطلب غير موجود أو تمت معالجته")
    bid = rec["id"]
    if cmd == "approve":
        if not await m.claim_pending_bot(bid, "approving"):
            raise CtlError("تمت معالجته")
        await m.activate_bot(bid)
        await m.notify(bot, rec["user_id"], f"🎉 تمت الموافقة على بوتك «{esc(rec['bot_name'])}»! شغّله: <code>/run {bid}</code>")
        await message.answer(f"✅ تمت الموافقة على #{bid}")
    else:
        if not await m.claim_pending_bot(bid, "rejected"):
            raise CtlError("تمت معالجته")
        if rec["price_points"]:
            await m.update_points(rec["user_id"], rec["price_points"])
        await m.remove_bot_dir(rec)
        await m.notify(bot, rec["user_id"], f"❌ تم رفض بوتك «{esc(rec['bot_name'])}» وأُعيدت نقاطك.")
        await message.answer(f"❌ تم رفض #{bid}")
    await m.audit(message.from_user.id, cmd + "_bot", str(bid))
    m.schedule_backup()


@router.message(Command("limits", "resize"))
@guard
async def cmd_limits(message: Message):
    await need_admin(message)
    a = args_of(message)
    if len(a) < 2:
        raise CtlError("الاستخدام: <code>/limits ID disk=4096 ram=1024 cpu=200 days=30</code>")
    rec = await m.get_bot(int(a[0])) if a[0].isdigit() else None
    if not rec:
        raise CtlError("البوت غير موجود")
    keys = {"disk": "disk_mb", "ram": "ram_mb", "cpu": "cpu_percent"}
    fields, days = {}, 0
    for kv in a[1:]:
        k, _, v = kv.partition("=")
        if not v.lstrip("-").isdigit():
            raise CtlError(f"قيمة غير صالحة: {esc(kv)}")
        if k == "days":
            days = int(v)
        elif k in keys:
            fields[keys[k]] = max(1, int(v))
        else:
            raise CtlError(f"مفتاح غير معروف: {esc(k)}")
    if fields:
        async with m.connect() as db:
            await db.execute(f"UPDATE bots SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), rec["id"]))
            await db.commit()
    if days:
        base = max(m.parse_dt(rec["expires_at"]) or m.utcnow(), m.utcnow())
        exp = (base + m.dt.timedelta(days=days)).isoformat()
        async with m.connect() as db:
            await db.execute("UPDATE bots SET expires_at=?, reminder_sent=0, "
                             "status=CASE WHEN status='expired' THEN 'stopped' ELSE status END WHERE id=?", (exp, rec["id"]))
            await db.commit()
    await m.audit(message.from_user.id, "tg_limits", f"{rec['id']}:{fields}:+{days}")
    m.schedule_backup()
    await message.answer(f"✅ تم تحديث #{rec['id']}: {esc(fields)} {f'+{days} يوم' if days else ''}\nأعد تشغيله لتطبيق الحدود: <code>/restart {rec['id']}</code>")


@router.message(Command("addpts", "ban", "unban"))
@guard
async def cmd_user_admin(message: Message, bot: Bot):
    await need_admin(message)
    a = args_of(message)
    cmd = (message.text or "").split()[0].lstrip("/").split("@")[0]
    if not a or not a[0].lstrip("-").isdigit():
        raise CtlError("اكتب آيدي المستخدم")
    uid = int(a[0])
    user = await m.get_user(uid)
    if not user:
        raise CtlError("المستخدم غير مسجل")
    if cmd == "addpts":
        n = int(a[1]) if len(a) > 1 and a[1].lstrip("-").isdigit() else 0
        if not n:
            raise CtlError("اكتب عدد النقاط")
        if n < 0 and user["points"] + n < 0:
            n = -user["points"]
        await m.update_points(uid, n)
        if n > 0:
            await m.notify(bot, uid, f"🎁 تمت إضافة {n} نقطة إلى رصيدك.")
        await message.answer(f"✅ رصيد {uid}: {user['points'] + n}")
    else:
        if cmd == "ban" and await is_admin(uid):
            raise CtlError("لا يمكن حظر مشرف")
        async with m.connect() as db:
            await db.execute("UPDATE users SET is_banned=? WHERE user_id=?", (1 if cmd == "ban" else 0, uid))
            await db.commit()
        if cmd == "ban":
            for b in await m.get_user_bots(uid):
                if b["status"] == "running":
                    await m.stop_bot(b["id"])
        await message.answer("🚫 تم الحظر" if cmd == "ban" else "✅ تم فك الحظر")
    await m.audit(message.from_user.id, "tg_" + cmd, " ".join(a))
    m.schedule_backup()


@router.message(Command("host", "server"))
@guard
async def cmd_host(message: Message):
    await need_admin(message)
    mem = wp._meminfo()
    mt = mem.get("CgroupLimit") or mem.get("MemTotal", 0)
    mu = mem.get("CgroupUsage") or (mem.get("MemTotal", 0) - mem.get("MemAvailable", 0))
    du = shutil.disk_usage(m.DATA_DIR)
    try:
        load = " · ".join(f"{x:.2f}" for x in os.getloadavg())
    except OSError:
        load = "?"
    async with m.connect() as db:
        users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        st = dict(await (await db.execute("SELECT status, COUNT(*) FROM bots GROUP BY status")).fetchall())
    running = len([p for p in m._running_processes.values() if p.poll() is None])
    up = int(time.time() - wp._started_at)
    await message.answer(
        "🖥 <b>حالة السيرفر</b>\n\n"
        f"🧠 الرام: {wp.human(mu)} / {wp.human(mt)}\n"
        f"💾 القرص: {wp.human(du.used)} / {wp.human(du.total)} (فارغ {wp.human(du.free)})\n"
        f"🔥 الحِمل: {load} ({os.cpu_count()} أنوية)\n"
        f"⚙️ بوتات تعمل: {running}\n"
        f"🤖 البوتات: {esc(st)}\n👥 المستخدمون: {users}\n"
        f"⏱ مدة التشغيل: {up // 86400}ي {up % 86400 // 3600}س {up % 3600 // 60}د\n"
        f"📁 البيانات: <code>{esc(m.DATA_DIR)}</code>\n"
        f"📡 Bot API: {'محلي (حتى 2GB) ✅' if LOCAL_API else 'سحابي (20MB تنزيل / 50MB إرسال)'}\n"
        f"🌐 اللوحة: {esc(wp.public_url())}"
    )


@router.message(Command("hostlog"))
@guard
async def cmd_hostlog(message: Message):
    await need_admin(message)
    a = args_of(message)
    n = int(a[0]) if a and a[0].isdigit() else 80
    text = m.tail_text(m.DATA_DIR / "host.log", 500_000)
    await send_out(message, "🧾 سجل الاستضافة", "\n".join(text.splitlines()[-n:]), "host.log")


@router.message(Command("x", "shell"))
@guard
async def cmd_x(message: Message):
    await need_admin(message, super_only=True)
    a = args_of(message, maxsplit=1)
    if not a:
        raise CtlError("الاستخدام: <code>/x الأمر</code>\nمثال: <code>/x df -h && free -m</code>")
    note = await message.answer("⏳ ...")
    rc, out = await wp._run_shell(a[0], m.BASE_DIR, dict(os.environ), 600)
    await m.audit(message.from_user.id, "tg_x", a[0][:200])
    await note.delete()
    await send_out(message, f"🖥 <code>{esc(a[0][:200])}</code>{'' if rc == 0 else f' [exit {rc}]'}", out)


# ----- تحديث كود الاستضافة نفسه -----
HOST_CODE_SUFFIXES = {".py", ".html", ".js", ".css", ".json", ".txt", ".md", ".toml", ".cfg", ".ini"}


def host_code_dir() -> Path:
    return m.DATA_DIR / "host_code"


def _install_host_file(src: Path, relpath: str):
    relpath = relpath.replace("\\", "/").lstrip("/")
    if not relpath or ".." in Path(relpath).parts:
        raise CtlError("مسار غير صالح")
    if Path(relpath).suffix not in HOST_CODE_SUFFIXES:
        raise CtlError(f"نوع ملف غير مسموح: {esc(relpath)}")
    if relpath.endswith(".py"):
        try:
            ast.parse(src.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise CtlError(f"خطأ برمجي في {esc(relpath)} سطر {exc.lineno}: {esc(exc.msg)} — لم يتم التحديث")
    for base in (host_code_dir(), m.BASE_DIR):
        dst = base / relpath
        orig = m.BASE_DIR / ".orig_code" / relpath
        if base == m.BASE_DIR and dst.exists() and not orig.exists():
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, orig)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.resolve() != src.resolve():
            shutil.copy2(src, dst)


@router.message(Command("update"))
@guard
async def cmd_update(message: Message, bot: Bot):
    await need_admin(message, super_only=True)
    doc = message.document or (message.reply_to_message.document if message.reply_to_message else None)
    if not doc:
        raise CtlError(
            "أرسل ملف الكود مع الأمر في التعليق:\n"
            "• <code>/update</code> مع main.py أو web_panel.py أو tg_control.py\n"
            "• <code>/update web_static/index.html</code> لتحديد المسار\n"
            "• <code>/update</code> مع ملف zip لتحديث عدة ملفات\n"
            "الملفات تُحفظ في مجلد البيانات وتبقى بعد إعادة التشغيل."
        )
    a = args_of(message)
    name = Path(doc.file_name or "file").name
    tmp = wp.tmp_dir() / f"upd_{secrets.token_hex(6)}"
    try:
        await fetch_document(message, bot, tmp / name)
        installed = []
        if name.lower().endswith(".zip"):
            ex = tmp / "x"
            await asyncio.to_thread(wp.extract_zip, tmp / name, ex, None)
            await asyncio.to_thread(wp.flatten_single_dir, ex)
            files = [p for p in ex.rglob("*") if p.is_file() and p.suffix in HOST_CODE_SUFFIXES
                     and "__pycache__" not in p.parts and not p.name.startswith(".")]
            for p in files:   # فحص الكل قبل التثبيت
                if p.suffix == ".py":
                    try:
                        ast.parse(p.read_text(encoding="utf-8", errors="replace"))
                    except SyntaxError as exc:
                        raise CtlError(f"خطأ برمجي في {esc(p.relative_to(ex))} سطر {exc.lineno} — لم يتم التحديث")
            for p in files:
                r = p.relative_to(ex).as_posix()
                _install_host_file(p, r)
                installed.append(r)
        else:
            r = a[0] if a else name
            _install_host_file(tmp / name, r)
            installed.append(r)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    await m.audit(message.from_user.id, "host_update", ",".join(installed)[:400])
    await message.answer(
        f"✅ تم تحديث {len(installed)} ملف:\n<code>{esc(chr(10).join(installed[:40]))}</code>\n\n"
        "اضغط لإعادة تشغيل الاستضافة وتطبيق التحديث (البوتات تعود للعمل تلقائياً):",
        reply_markup=kb([[("🔄 إعادة التشغيل الآن", "ctl_reboot")]]),
    )


async def do_reboot(chat_message: Message):
    global REBOOT
    REBOOT = True
    await chat_message.answer("🔄 جاري إعادة تشغيل الاستضافة... انتظر 10-30 ثانية ثم أرسل /host")
    try:
        (m.DATA_DIR / ".reboot_notify").write_text(str(chat_message.chat.id))
    except OSError:
        pass
    asyncio.get_running_loop().call_later(1, lambda: asyncio.ensure_future(_dp.stop_polling()))


@router.message(Command("reboot"))
@guard
async def cmd_reboot(message: Message):
    await need_admin(message, super_only=True)
    await do_reboot(message)


@router.callback_query(F.data == "ctl_reboot")
async def cb_reboot(callback: CallbackQuery):
    if callback.from_user.id != m.SUPER_ADMIN_ID:
        await callback.answer("للمالك فقط", show_alert=True)
        return
    await callback.answer()
    await do_reboot(callback.message)


@router.message(Command("rollback"))
@guard
async def cmd_rollback(message: Message):
    await need_admin(message, super_only=True)
    hc = host_code_dir()
    orig = m.BASE_DIR / ".orig_code"
    restored = 0
    if orig.is_dir():
        for p in orig.rglob("*"):
            if p.is_file():
                dst = m.BASE_DIR / p.relative_to(orig)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst)
                restored += 1
    shutil.rmtree(hc, ignore_errors=True)
    await message.answer(f"↩️ تم حذف التحديثات واسترجاع {restored} ملف أصلي.",
                         reply_markup=kb([[("🔄 إعادة التشغيل الآن", "ctl_reboot")]]))


# ----- Railway -----
RAILWAY_API = os.getenv("RAILWAY_API_URL", "https://backboard.railway.com/graphql/v2")


async def railway_gql(query: str, variables: dict):
    acct = os.getenv("RAILWAY_API_TOKEN", "").strip()
    proj = os.getenv("RAILWAY_PROJECT_TOKEN", "").strip()
    if not acct and not proj:
        raise CtlError(
            "أضف توكن Railway مرة واحدة في Variables:\n"
            "<code>RAILWAY_API_TOKEN</code> (من Account Settings → Tokens)\n"
            "أو <code>RAILWAY_PROJECT_TOKEN</code> (من Project Settings → Tokens)"
        )
    headers = {"Content-Type": "application/json"}
    if acct:
        headers["Authorization"] = f"Bearer {acct}"
    else:
        headers["Project-Access-Token"] = proj
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.post(RAILWAY_API, json={"query": query, "variables": variables}, headers=headers) as r:
            try:
                j = await r.json(content_type=None)
            except Exception:
                raise CtlError(f"Railway رد بالحالة {r.status}")
    if j.get("errors"):
        raise CtlError("Railway: " + esc("; ".join(e.get("message", "") for e in j["errors"])))
    return j.get("data") or {}


def railway_ids():
    ids = {k: os.getenv(f"RAILWAY_{k.upper()}_ID", "") for k in ("project", "environment", "service")}
    if not all(ids.values()):
        raise CtlError("متغيرات RAILWAY_PROJECT_ID / ENVIRONMENT_ID / SERVICE_ID غير موجودة (تتوفر تلقائياً على Railway)")
    return ids


SECRET_HINTS = ("TOKEN", "SECRET", "PASSWORD", "KEY", "URI", "HASH", "PASS")


@router.message(Command("rw", "railway"))
@guard
async def cmd_rw(message: Message):
    await need_admin(message, super_only=True)
    a = args_of(message, maxsplit=3)
    sub = (a[0].lower() if a else "help")
    if sub in ("help", "?"):
        await message.answer(
            "🚂 <b>التحكم في Railway</b>\n"
            "<code>/rw status</code> — آخر عمليات النشر\n"
            "<code>/rw vars</code> — المتغيرات (القيم السرية مخفية)\n"
            "<code>/rw set KEY VALUE</code> — إضافة/تعديل متغير (يعيد النشر)\n"
            "<code>/rw del KEY</code> — حذف متغير\n"
            "<code>/rw redeploy</code> — إعادة نشر الخدمة"
        )
        return
    ids = railway_ids()
    if sub == "status":
        d = await railway_gql(
            "query($p:String!,$e:String!,$s:String!){deployments(first:5,input:{projectId:$p,environmentId:$e,serviceId:$s})"
            "{edges{node{id status createdAt staticUrl}}}}",
            {"p": ids["project"], "e": ids["environment"], "s": ids["service"]},
        )
        rows = [e["node"] for e in d.get("deployments", {}).get("edges", [])]
        text = "\n".join(f"• {esc(n['status'])} — {esc((n.get('createdAt') or '')[:19].replace('T', ' '))}" for n in rows) or "لا يوجد"
        await message.answer(f"🚂 <b>آخر عمليات النشر</b>\n{text}\n\n🌐 {esc(wp.public_url())}")
    elif sub == "vars":
        d = await railway_gql(
            "query($p:String!,$e:String!,$s:String!){variables(projectId:$p,environmentId:$e,serviceId:$s)}",
            {"p": ids["project"], "e": ids["environment"], "s": ids["service"]},
        )
        vs = d.get("variables") or {}
        lines = []
        for k in sorted(vs):
            v = str(vs[k])
            if any(h in k.upper() for h in SECRET_HINTS):
                v = (v[:3] + "•••" + v[-2:]) if len(v) > 8 else "•••"
            lines.append(f"{k} = {v}")
        await send_out(message, "🔧 متغيرات الخدمة", "\n".join(lines))
    elif sub == "set":
        if len(a) < 3:
            raise CtlError("الاستخدام: <code>/rw set KEY VALUE</code>")
        key, value = a[1], a[2] if len(a) == 3 else a[2] + " " + a[3]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise CtlError("اسم متغير غير صالح")
        await railway_gql(
            "mutation($i:VariableUpsertInput!){variableUpsert(input:$i)}",
            {"i": {"projectId": ids["project"], "environmentId": ids["environment"], "serviceId": ids["service"], "name": key, "value": value}},
        )
        try:
            await message.delete()   # حذف رسالة تحتوي قيمة سرية
        except Exception:
            pass
        await message.answer(f"✅ تم ضبط <code>{esc(key)}</code> — Railway سيعيد النشر تلقائياً خلال لحظات.")
    elif sub in ("del", "delete", "unset"):
        if len(a) < 2:
            raise CtlError("الاستخدام: <code>/rw del KEY</code>")
        await railway_gql(
            "mutation($i:VariableDeleteInput!){variableDelete(input:$i)}",
            {"i": {"projectId": ids["project"], "environmentId": ids["environment"], "serviceId": ids["service"], "name": a[1]}},
        )
        await message.answer(f"🗑 تم حذف <code>{esc(a[1])}</code>")
    elif sub in ("redeploy", "deploy"):
        await railway_gql(
            "mutation($e:String!,$s:String!){serviceInstanceRedeploy(environmentId:$e,serviceId:$s)}",
            {"e": ids["environment"], "s": ids["service"]},
        )
        await message.answer("🚀 تم طلب إعادة النشر. ستتوقف الاستضافة لحظات ثم تعود.")
    else:
        raise CtlError("أمر غير معروف. أرسل /rw")


# =========================
# الإعداد
# =========================
USER_COMMANDS = [
    ("start", "القائمة الرئيسية"), ("help", "كل الأوامر"), ("bots", "بوتاتي"), ("panel", "لوحة المتصفح"),
    ("run", "تشغيل بوت: /run ID"), ("stop", "إيقاف بوت"), ("restart", "إعادة تشغيل"), ("logs", "السجل"),
    ("ls", "عرض الملفات"), ("edit", "تعديل ملف"), ("put", "رفع ملف"), ("get", "تحميل ملف/مجلد"),
    ("url", "تنزيل من رابط"), ("pip", "تثبيت مكتبات"), ("cancel", "إلغاء"),
]


async def on_startup(bot: Bot):
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in USER_COMMANDS])
    except Exception:
        logging.warning("set_my_commands failed", exc_info=True)
    f = m.DATA_DIR / ".reboot_notify"
    if f.exists():
        try:
            chat = int(f.read_text().strip())
            f.unlink(missing_ok=True)
            await bot.send_message(chat, "✅ تمت إعادة تشغيل الاستضافة بنجاح.")
        except Exception:
            pass


def setup(main_module, dp) -> Router:
    global m, _dp
    m = main_module
    _dp = dp
    if wp.m is None:
        wp.m = main_module
    return router
