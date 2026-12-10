# -*- coding: utf-8 -*-
"""
لوحة التحكم عبر المتصفح (Web Panel) لبوت الاستضافة.

- مدير ملفات كامل لكل بوت: تصفح، تعديل بمحرر أكواد، إنشاء، إعادة تسمية، حذف، فك ضغط، تحميل.
- رفع ملفات كبيرة جداً (مئات الميغابايت) على دفعات (Chunks) مع استئناف تلقائي عند انقطاع النت.
- سجل مباشر (Live Log)، تشغيل/إيقاف/إعادة تشغيل، تثبيت مكتبات pip، تغيير ملف التشغيل والتوكن.
- رفع بوت جديد من المتصفح بدون حد تيليجرام (20MB).
- لوحة أدمن: إحصائيات السيرفر، الطلبات، كل البوتات، تغيير موارد أي بوت (القرص/الرام/المدة)،
  المستخدمون، الباقات، الإعدادات، القنوات، المشرفون، الإذاعة، سجل العمليات، طرفية (Terminal).

الدخول: من البوت بالأمر /panel (رابط دخول لمرة واحدة) أو بكلمة مرور الأدمن PANEL_ADMIN_PASSWORD.
"""
import asyncio
import ast
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import zipfile
from collections import defaultdict, deque
from pathlib import Path

from aiohttp import web

m = None            # موديول البوت الرئيسي (يُمرَّر عند التشغيل)
_bot = None         # كائن aiogram Bot
_started_at = time.time()

MB = 1024 * 1024
WEB_MAX_UPLOAD = int(os.getenv("WEB_MAX_UPLOAD_MB", "2048")) * MB        # أقصى حجم لملف واحد عبر المتصفح
WEB_ZIP_MAX_FILES = int(os.getenv("WEB_ZIP_MAX_FILES", "50000"))
EDIT_MAX_BYTES = 4 * MB                                                   # أقصى حجم لفتح ملف في المحرر
SESSION_DAYS = int(os.getenv("PANEL_SESSION_DAYS", "7"))
LOGIN_LINK_TTL = 15 * 60
ADMIN_PASSWORD = os.getenv("PANEL_ADMIN_PASSWORD", "").strip()
STATIC_DIR = Path(__file__).resolve().parent / "web_static"

_used_nonces: dict[str, float] = {}
_login_attempts: dict[str, deque] = defaultdict(deque)
_bg_tasks: set = set()

EDITABLE_SETTINGS = {
    "daily_reward_enabled": "تفعيل الهدية اليومية (1/0)",
    "daily_reward_amount": "قيمة الهدية اليومية",
    "referral_reward": "مكافأة الإحالة",
    "stars_per_point": "عدد النجوم لكل نقطة",
    "dev_username": "يوزر المطور",
    "bot_maintenance": "وضع الصيانة (1/0)",
    "web_user_terminal": "السماح للمستخدمين بالطرفية في لوحة الويب (1/0)",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# =========================
# أدوات عامة
# =========================
def _secret() -> bytes:
    s = os.getenv("PANEL_SECRET", "").strip()
    if s:
        return s.encode()
    return hashlib.sha256(("panel-secret:" + (m.BOT_TOKEN or "")).encode()).digest()


def _sign(payload: str) -> str:
    sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig[:24]).decode().rstrip("=")


def public_url() -> str:
    url = os.getenv("PANEL_URL", "").strip().rstrip("/")
    if url:
        return url
    dom = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if dom:
        return f"https://{dom}"
    return f"http://localhost:{os.getenv('PORT', '8080')}"


def make_login_link(uid: int) -> str:
    exp = int(time.time()) + LOGIN_LINK_TTL
    nonce = secrets.token_urlsafe(8)
    payload = f"{uid}.{exp}.{nonce}"
    return f"{public_url()}/login?t={payload}.{_sign('L' + payload)}"


def _make_session(uid: int) -> str:
    exp = int(time.time()) + SESSION_DAYS * 86400
    payload = f"{uid}.{exp}"
    return f"{payload}.{_sign('S' + payload)}"


def _read_session(value: str | None) -> int | None:
    try:
        uid, exp, sig = (value or "").split(".")
        if not hmac.compare_digest(sig, _sign(f"S{uid}.{exp}")):
            return None
        if int(exp) < time.time():
            return None
        return int(uid)
    except (ValueError, TypeError):
        return None


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return str(n)


def dir_size(root: Path, skip_venv: bool = True) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if skip_venv:
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) == root and d == "venv")]
        for fn in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, fn)).st_size
            except OSError:
                pass
    return total


def safe_join(root: Path, rel: str | None) -> Path:
    rel = (rel or "").replace("\\", "/").strip().lstrip("/")
    root_r = root.resolve()
    p = (root_r / rel).resolve()
    if p != root_r and root_r not in p.parents:
        raise ApiError(400, "مسار غير مسموح")
    return p


def child_of(root: Path, parent: Path, name: str) -> Path:
    """مسار ملف داخل مجلد، مع التأكد أنه داخل مجلد البوت."""
    root_r = root.resolve()
    p = (parent / name).resolve()
    if p != root_r and root_r not in p.parents:
        raise ApiError(400, "مسار غير مسموح")
    return p


def rel_of(root: Path, p: Path) -> str:
    return p.resolve().relative_to(root.resolve()).as_posix()


def valid_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name or len(name) > 200:
        raise ApiError(400, "اسم غير صالح")
    return name


def row(r) -> dict | None:
    return dict(r) if r is not None else None


def bot_public(rec, extra: dict | None = None) -> dict:
    d = dict(rec)
    d.pop("bot_token", None)
    d["has_token"] = bool(rec["bot_token"])
    tok = rec["bot_token"] or ""
    d["token_hint"] = (tok[:6] + "…" + tok[-4:]) if len(tok) > 12 else ""
    if extra:
        d.update(extra)
    return d


def spawn(coro):
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t


async def json_body(request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        raise ApiError(400, "بيانات غير صالحة")


def tmp_dir() -> Path:
    d = m.UPLOADS_DIR.parent / ".web_tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def part_path(uid: int, upload_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9]{16,64}", upload_id or ""):
        raise ApiError(400, "معرّف رفع غير صالح")
    return tmp_dir() / f"{uid}_{upload_id}.part"


def cleanup_tmp():
    now = time.time()
    try:
        for p in tmp_dir().iterdir():
            try:
                if now - p.stat().st_mtime > 24 * 3600:
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass
    for k, v in list(_used_nonces.items()):
        if v < now:
            _used_nonces.pop(k, None)


def zip_info(zip_path: Path):
    """يرجع (عدد الملفات، الحجم بعد فك الضغط) ويتأكد من سلامة المسارات."""
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > WEB_ZIP_MAX_FILES:
            raise ApiError(400, f"عدد الملفات داخل الأرشيف كبير جداً (الحد {WEB_ZIP_MAX_FILES})")
        return len(infos), sum(i.file_size for i in infos)


def extract_zip(zip_path: Path, dest: Path, max_bytes: int | None):
    dest.mkdir(parents=True, exist_ok=True)
    dest_r = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > WEB_ZIP_MAX_FILES:
            raise ApiError(400, "عدد الملفات داخل الأرشيف كبير جداً")
        for info in infos:
            name = info.filename
            if name.startswith("__MACOSX/"):
                continue
            target = (dest_r / name).resolve()
            if target != dest_r and dest_r not in target.parents:
                raise ApiError(400, "الأرشيف يحتوي مسارات غير آمنة")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ApiError(400, "الأرشيف يحتوي روابط رمزية غير مسموحة")
        written = 0
        for info in infos:
            name = info.filename
            if name.startswith("__MACOSX/") or name.endswith(".DS_Store"):
                continue
            target = dest_r / name
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    written += len(chunk)
                    if max_bytes is not None and written > max_bytes:
                        raise ApiError(400, "حجم الملفات بعد فك الضغط يتجاوز مساحة البوت")
                    out.write(chunk)
            mode = (info.external_attr >> 16) & 0o777
            if mode & 0o100:
                try:
                    os.chmod(target, 0o755)
                except OSError:
                    pass
    return written


def make_zip(src: Path, out: Path):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as zf:
        if src.is_file():
            zf.write(src, src.name)
            return
        for dirpath, dirnames, filenames in os.walk(src):
            dp = Path(dirpath)
            dirnames[:] = [d for d in dirnames if d not in ("venv", "__pycache__")]
            for fn in filenames:
                fp = dp / fn
                if fp.is_symlink():
                    continue
                zf.write(fp, fp.relative_to(src).as_posix())


def flatten_single_dir(folder: Path):
    """إذا كان الأرشيف يحتوي مجلداً واحداً فقط، ننقل محتواه للأعلى."""
    items = [p for p in folder.iterdir() if p.name not in ("__MACOSX",)]
    if len(items) == 1 and items[0].is_dir():
        inner = items[0]
        tmp = folder / (".flat_" + secrets.token_hex(4))
        inner.rename(tmp)
        for child in tmp.iterdir():
            child.rename(folder / child.name)
        tmp.rmdir()


# =========================
# المصادقة والصلاحيات
# =========================
def _client_ip(request) -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (request.remote or "?")


async def _user_ctx(request):
    uid = _read_session(request.cookies.get("panel_session"))
    if uid is None:
        raise ApiError(401, "يجب تسجيل الدخول")
    admin = await m.is_admin(uid)
    if not admin:
        user = await m.get_user(uid)
        if not user:
            raise ApiError(401, "حسابك غير مسجل، افتح البوت أولاً")
        if user["is_banned"]:
            raise ApiError(403, "🚫 تم حظرك")
        if await m.get_setting("bot_maintenance", "0") == "1":
            raise ApiError(503, "🛠 الاستضافة في وضع الصيانة حالياً")
    request["uid"] = uid
    request["admin"] = admin
    request["super"] = uid == m.SUPER_ADMIN_ID


@web.middleware
async def api_middleware(request, handler):
    path = request.path
    try:
        if path.startswith("/api/"):
            if request.method not in ("GET", "HEAD") and request.headers.get("X-Panel") != "1":
                raise ApiError(403, "طلب مرفوض")
            if path not in ("/api/login",):
                await _user_ctx(request)
        return await handler(request)
    except ApiError as e:
        return web.json_response({"ok": False, "error": e.message}, status=e.status)
    except web.HTTPException:
        raise
    except Exception as e:
        logging.exception("web panel error")
        return web.json_response({"ok": False, "error": f"خطأ داخلي: {e}"}, status=500)


def need_admin(request):
    if not request["admin"]:
        raise ApiError(403, "للمشرفين فقط")


def need_super(request):
    if not request["super"]:
        raise ApiError(403, "للمالك فقط")


async def load_bot(request, edit: bool = False):
    try:
        bot_id = int(request.match_info["bot_id"])
    except (KeyError, ValueError):
        raise ApiError(400, "معرّف غير صالح")
    rec = await m.get_bot(bot_id)
    if not rec:
        raise ApiError(404, "البوت غير موجود")
    if rec["user_id"] != request["uid"] and not request["admin"]:
        raise ApiError(403, "غير مسموح")
    if edit and not request["admin"] and rec["status"] not in m.ACTIVE_STATUSES:
        raise ApiError(403, "لا يمكن تعديل هذا البوت في حالته الحالية")
    return rec


def bot_dirs(rec):
    paths = m.record_paths(rec)
    if not paths:
        raise ApiError(500, "مسار البوت غير صالح")
    fp, root, log = paths
    root.mkdir(parents=True, exist_ok=True)
    return fp, root, log


async def check_quota(request, rec, root: Path, adding: int):
    if request["admin"]:
        return
    limit = int(rec["disk_mb"] or 0) * MB
    if limit <= 0:
        return
    used = await asyncio.to_thread(dir_size, root)
    if used + adding > limit:
        raise ApiError(
            413,
            f"المساحة غير كافية: مستخدم {human(used)} + {human(adding)} > الحد {human(limit)}. "
            f"اطلب من الأدمن زيادة مساحة البوت.",
        )


# =========================
# الصفحات والدخول
# =========================
async def page_index(request):
    page = STATIC_DIR / "index.html"
    if not page.exists():  # يكفي وضع index.html بجانب main.py
        page = STATIC_DIR.parent / "index.html"
    return web.FileResponse(page, headers={"Cache-Control": "no-cache"})


async def health(request):
    return web.json_response({"ok": True, "uptime": int(time.time() - _started_at)})


def _set_session(resp, uid):
    resp.set_cookie(
        "panel_session", _make_session(uid), max_age=SESSION_DAYS * 86400,
        httponly=True, samesite="Lax", secure=public_url().startswith("https"), path="/",
    )


async def page_login(request):
    t = request.query.get("t", "")
    try:
        uid, exp, nonce, sig = t.split(".")
        ok = hmac.compare_digest(sig, _sign(f"L{uid}.{exp}.{nonce}")) and int(exp) >= time.time()
    except (ValueError, TypeError):
        ok = False
    if not ok or nonce in _used_nonces:
        raise web.HTTPFound("/?err=link")
    _used_nonces[nonce] = int(exp)
    resp = web.HTTPFound("/")
    _set_session(resp, int(uid))
    await m.audit(int(uid), "web_login", _client_ip(request))
    raise resp


async def api_login(request):
    ip = _client_ip(request)
    q = _login_attempts[ip]
    now = time.time()
    while q and now - q[0] > 900:
        q.popleft()
    if len(q) >= 8:
        raise ApiError(429, "محاولات كثيرة، انتظر 15 دقيقة")
    data = await json_body(request)
    pw = str(data.get("password", ""))
    if not ADMIN_PASSWORD:
        raise ApiError(400, "الدخول بكلمة المرور غير مفعّل. استخدم الأمر /panel في البوت")
    if not hmac.compare_digest(hashlib.sha256(pw.encode()).digest(), hashlib.sha256(ADMIN_PASSWORD.encode()).digest()):
        q.append(now)
        raise ApiError(401, "كلمة المرور غير صحيحة")
    resp = web.json_response({"ok": True})
    _set_session(resp, m.SUPER_ADMIN_ID)
    await m.audit(m.SUPER_ADMIN_ID, "web_login_password", ip)
    return resp


async def page_logout(request):
    resp = web.HTTPFound("/")
    resp.del_cookie("panel_session", path="/")
    raise resp


# =========================
# API المستخدم
# =========================
async def api_me(request):
    uid = request["uid"]
    user = await m.get_user(uid)
    term = request["admin"] or await m.get_setting("web_user_terminal", "0") == "1"
    return web.json_response({
        "ok": True, "uid": uid,
        "username": user["username"] if user else "",
        "points": user["points"] if user else 0,
        "admin": request["admin"], "super": request["super"],
        "terminal": term,
        "max_upload": 0 if request["admin"] else WEB_MAX_UPLOAD,
        "max_bots": m.MAX_BOTS_PER_USER,
    })


async def api_packages(request):
    return web.json_response({"ok": True, "packages": [dict(p) for p in await m.list_packages()]})


async def api_bots(request):
    all_ = request.query.get("all") == "1" and request["admin"]
    async with m.connect() as db:
        db.row_factory = m.aiosqlite.Row
        if all_:
            rows = await (await db.execute(
                "SELECT b.*, u.username AS owner_name FROM bots b LEFT JOIN users u ON u.user_id=b.user_id ORDER BY b.id DESC"
            )).fetchall()
        else:
            rows = await (await db.execute(
                "SELECT * FROM bots WHERE user_id=? ORDER BY id DESC", (request["uid"],)
            )).fetchall()
    return web.json_response({"ok": True, "bots": [bot_public(r) for r in rows]})


async def api_bot(request):
    rec = await load_bot(request)
    fp, root, log = bot_dirs(rec)
    used = await asyncio.to_thread(dir_size, root)
    venv = root / "venv"
    alive = await m.is_bot_alive(rec)
    return web.json_response({"ok": True, "bot": bot_public(rec, {
        "disk_used": used,
        "disk_limit": int(rec["disk_mb"] or 0) * MB,
        "main_rel": rel_of(root, fp) if fp.exists() else rec["main_file"],
        "venv": venv.exists(),
        "alive": alive,
        "can_edit": request["admin"] or rec["status"] in m.ACTIVE_STATUSES,
    })})


async def api_bot_action(request):
    rec = await load_bot(request)
    data = await json_body(request)
    action = data.get("action")
    bid = rec["id"]
    uid = request["uid"]
    if action == "start":
        m._restart_history[bid].clear()
        ok, msg = await m.start_bot(bid)
    elif action == "stop":
        await m.stop_bot(bid)
        ok, msg = True, "⏹ تم إيقاف البوت."
    elif action == "restart":
        await m.stop_bot(bid)
        m._restart_history[bid].clear()
        ok, msg = await m.start_bot(bid)
    elif action == "renew":
        if rec["status"] not in m.ACTIVE_STATUSES and rec["status"] != "expired":
            raise ApiError(400, "لا يمكن تجديد هذا البوت")
        async with m._renew_lock(bid):
            if not await m.spend_points(uid, rec["price_points"]):
                raise ApiError(400, f"رصيدك غير كافٍ (المطلوب {rec['price_points']} نقطة)")
            await m.extend_bot(bid)
        await m.audit(uid, "renew_bot", str(bid))
        ok, msg = True, "✅ تم تجديد الاشتراك."
    elif action == "delete":
        refund = False
        if rec["status"] == "pending":
            refund = await m.claim_pending_bot(bid, "deleting")
        await m.delete_bot_files(bid)
        await m.delete_bot_record(bid)
        if refund and rec["price_points"]:
            await m.update_points(rec["user_id"], rec["price_points"])
        await m.audit(uid, "web_delete_bot", str(bid))
        m.schedule_backup()
        return web.json_response({"ok": True, "message": "🗑 تم حذف البوت نهائياً.", "deleted": True})
    else:
        raise ApiError(400, "إجراء غير معروف")
    return web.json_response({"ok": ok, "message": msg, "error": None if ok else msg})


async def api_log(request):
    rec = await load_bot(request)
    _, _, log = bot_dirs(rec)
    n = min(int(request.query.get("n", "20000") or 20000), 200000)
    return web.json_response({"ok": True, "log": m.tail_text(log, n),
                              "size": log.stat().st_size if log.exists() else 0,
                              "status": (await m.get_bot(rec["id"]))["status"]})


async def api_log_clear(request):
    rec = await load_bot(request, edit=True)
    _, _, log = bot_dirs(rec)
    try:
        log.write_text("", encoding="utf-8")
    except OSError:
        pass
    return web.json_response({"ok": True})


# ----- مدير الملفات -----
async def api_files(request):
    rec = await load_bot(request)
    _, root, _ = bot_dirs(rec)
    d = safe_join(root, request.query.get("path", ""))
    if not d.is_dir():
        raise ApiError(404, "المجلد غير موجود")

    def listing():
        items = []
        with os.scandir(d) as it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                    items.append({
                        "name": e.name,
                        "dir": e.is_dir(follow_symlinks=False),
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                        "link": e.is_symlink(),
                    })
                except OSError:
                    pass
        items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        return items

    items = await asyncio.to_thread(listing)
    return web.json_response({"ok": True, "path": "" if d == root.resolve() else rel_of(root, d), "items": items})


async def api_file_read(request):
    rec = await load_bot(request)
    _, root, _ = bot_dirs(rec)
    p = safe_join(root, request.query.get("path", ""))
    if not p.is_file():
        raise ApiError(404, "الملف غير موجود")
    size = p.stat().st_size
    if size > EDIT_MAX_BYTES:
        return web.json_response({"ok": True, "too_big": True, "size": size})
    raw = await asyncio.to_thread(p.read_bytes)
    if b"\x00" in raw[:8192]:
        return web.json_response({"ok": True, "binary": True, "size": size})
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return web.json_response({"ok": True, "content": text, "size": size, "mtime": int(p.stat().st_mtime)})


async def api_file_save(request):
    rec = await load_bot(request, edit=True)
    _, root, _ = bot_dirs(rec)
    data = await json_body(request)
    p = safe_join(root, data.get("path"))
    if p == root.resolve() or p.is_dir():
        raise ApiError(400, "مسار غير صالح")
    content = data.get("content", "")
    if not isinstance(content, str):
        raise ApiError(400, "محتوى غير صالح")
    raw = content.encode("utf-8")
    old = p.stat().st_size if p.exists() else 0
    await check_quota(request, rec, root, max(0, len(raw) - old))
    warning = None
    if p.suffix == ".py":
        try:
            ast.parse(content)
        except SyntaxError as exc:
            warning = f"⚠️ تم الحفظ لكن يوجد خطأ برمجي في السطر {exc.lineno}: {exc.msg}"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp_save")
    await asyncio.to_thread(tmp.write_bytes, raw)
    os.replace(tmp, p)
    if p.name == "requirements.txt":
        (root / ".requirements_installed").unlink(missing_ok=True)
    m.schedule_backup()
    return web.json_response({"ok": True, "warning": warning, "size": len(raw)})


async def api_fs_op(request):
    rec = await load_bot(request, edit=True)
    fp, root, _ = bot_dirs(rec)
    data = await json_body(request)
    op = data.get("op")
    root_r = root.resolve()
    msg = "✅ تم"
    if op in ("mkdir", "newfile"):
        parent = safe_join(root, data.get("dir", ""))
        target = child_of(root, parent, valid_name(data.get("name")))
        if target.exists():
            raise ApiError(400, "يوجد ملف/مجلد بنفس الاسم")
        if op == "mkdir":
            target.mkdir(parents=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("", encoding="utf-8")
    elif op == "rename":
        src = safe_join(root, data.get("path"))
        if src == root_r or not src.exists():
            raise ApiError(400, "مسار غير صالح")
        dst = child_of(root, src.parent, valid_name(data.get("name")))
        if dst.exists():
            raise ApiError(400, "الاسم مستخدم")
        if src.resolve() == fp.resolve():
            raise ApiError(400, "لا يمكن إعادة تسمية ملف التشغيل الرئيسي. غيّر ملف التشغيل أولاً من الإعدادات")
        src.rename(dst)
    elif op == "move":
        src = safe_join(root, data.get("path"))
        dst_dir = safe_join(root, data.get("dest", ""))
        if src == root_r or not src.exists() or not dst_dir.is_dir():
            raise ApiError(400, "مسار غير صالح")
        if dst_dir == src or src in dst_dir.parents:
            raise ApiError(400, "لا يمكن نقل مجلد داخل نفسه")
        if src.resolve() == fp.resolve():
            raise ApiError(400, "لا يمكن نقل ملف التشغيل الرئيسي")
        dst = dst_dir / src.name
        if dst.exists():
            raise ApiError(400, "يوجد ملف بنفس الاسم في الوجهة")
        shutil.move(str(src), str(dst))
    elif op == "copy":
        src = safe_join(root, data.get("path"))
        if src == root_r or not src.exists():
            raise ApiError(400, "مسار غير صالح")
        size = src.stat().st_size if src.is_file() else await asyncio.to_thread(dir_size, src, False)
        await check_quota(request, rec, root, size)
        base, ext = (src.stem, src.suffix) if src.is_file() else (src.name, "")
        i = 1
        while True:
            dst = src.parent / f"{base}_copy{'' if i == 1 else i}{ext}"
            if not dst.exists():
                break
            i += 1
        if src.is_dir():
            await asyncio.to_thread(shutil.copytree, src, dst, symlinks=True)
        else:
            await asyncio.to_thread(shutil.copy2, src, dst)
    elif op == "delete":
        paths = data.get("paths") or [data.get("path")]
        for rp in paths:
            p = safe_join(root, rp)
            if p == root_r:
                raise ApiError(400, "لا يمكن حذف المجلد الرئيسي")
            if p.resolve() == fp.resolve():
                raise ApiError(400, "لا يمكن حذف ملف التشغيل الرئيسي")
            if p.is_dir() and not p.is_symlink():
                await asyncio.to_thread(shutil.rmtree, p, True)
            elif p.exists() or p.is_symlink():
                p.unlink()
        msg = f"🗑 تم حذف {len(paths)} عنصر"
    elif op == "extract":
        src = safe_join(root, data.get("path"))
        if not src.is_file() or not zipfile.is_zipfile(src):
            raise ApiError(400, "ليس ملفاً مضغوطاً صالحاً")
        dest = src.parent
        if data.get("into_folder"):
            dest = src.parent / src.stem
        _, total = await asyncio.to_thread(zip_info, src)
        await check_quota(request, rec, root, total)
        limit = None if request["admin"] or int(rec["disk_mb"] or 0) <= 0 else int(rec["disk_mb"]) * MB
        await asyncio.to_thread(extract_zip, src, dest, limit)
        msg = "📦 تم فك الضغط"
    elif op == "setmain":
        p = safe_join(root, data.get("path"))
        if not p.is_file() or p.suffix != ".py":
            raise ApiError(400, "يجب اختيار ملف .py")
        async with m.connect() as db:
            await db.execute("UPDATE bots SET file_path=?, main_file=? WHERE id=?",
                             (str(p), rel_of(root, p), rec["id"]))
            await db.commit()
        msg = f"✅ أصبح ملف التشغيل: {rel_of(root, p)} — أعد تشغيل البوت"
    elif op == "chmod":
        p = safe_join(root, data.get("path"))
        if not p.is_file():
            raise ApiError(400, "مسار غير صالح")
        os.chmod(p, 0o755)
    else:
        raise ApiError(400, "عملية غير معروفة")
    m.schedule_backup()
    return web.json_response({"ok": True, "message": msg})


async def api_download(request):
    rec = await load_bot(request)
    _, root, _ = bot_dirs(rec)
    p = safe_join(root, request.query.get("path", ""))
    if not p.exists():
        raise ApiError(404, "غير موجود")
    if p.is_file():
        return web.FileResponse(p, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{_q(p.name)}",
        })
    out = tmp_dir() / f"dl_{secrets.token_hex(8)}.zip"
    await asyncio.to_thread(make_zip, p, out)
    name = (rec["bot_name"] if p == root.resolve() else p.name) or "bot"
    asyncio.get_running_loop().call_later(3600, lambda: out.unlink(missing_ok=True))
    return web.FileResponse(out, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{_q(name)}.zip",
    })


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


# ----- الرفع على دفعات -----
async def api_upload_chunk(request):
    uid = request["uid"]
    part = part_path(uid, request.query.get("id", ""))
    try:
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        raise ApiError(400, "offset غير صالح")
    size = part.stat().st_size if part.exists() else 0
    if offset > size:
        return web.json_response({"ok": False, "error": "offset", "size": size}, status=409)
    written = offset

    def _open():
        f = open(part, "r+b" if part.exists() else "wb")
        f.seek(offset)
        f.truncate()
        return f

    f = await asyncio.to_thread(_open)
    try:
        async for chunk in request.content.iter_chunked(1 << 20):
            written += len(chunk)
            if not request["admin"] and written > WEB_MAX_UPLOAD:   # الأدمن بدون حد
                raise ApiError(413, f"الملف أكبر من الحد المسموح ({human(WEB_MAX_UPLOAD)})")
            await asyncio.to_thread(f.write, chunk)
    finally:
        f.close()
    return web.json_response({"ok": True, "size": written})


async def api_upload_abort(request):
    data = await json_body(request)
    part_path(request["uid"], data.get("id", "")).unlink(missing_ok=True)
    return web.json_response({"ok": True})


async def api_upload_finish(request):
    rec = await load_bot(request, edit=True)
    _, root, _ = bot_dirs(rec)
    data = await json_body(request)
    part = part_path(request["uid"], data.get("id", ""))
    if not part.exists():
        raise ApiError(400, "لم يتم العثور على الملف المرفوع، أعد الرفع")
    try:
        dest_dir = safe_join(root, data.get("dir", ""))
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = valid_name(data.get("name"))
        size = part.stat().st_size
        if data.get("extract") and name.lower().endswith(".zip"):
            if not zipfile.is_zipfile(part):
                raise ApiError(400, "الملف المضغوط تالف أو غير صالح")
            _, total = await asyncio.to_thread(zip_info, part)
            await check_quota(request, rec, root, total)
            limit = None if request["admin"] or int(rec["disk_mb"] or 0) <= 0 else int(rec["disk_mb"]) * MB
            await asyncio.to_thread(extract_zip, part, dest_dir, limit)
            msg = f"📦 تم رفع وفك {name} ({human(total)})"
        else:
            await check_quota(request, rec, root, size)
            target = child_of(root, dest_dir, name)
            if target.is_dir():
                raise ApiError(400, "يوجد مجلد بنفس الاسم")
            await asyncio.to_thread(shutil.move, str(part), str(target))
            if target.name == "requirements.txt":
                (root / ".requirements_installed").unlink(missing_ok=True)
            msg = f"✅ تم رفع {name} ({human(size)})"
    finally:
        part.unlink(missing_ok=True)
    await m.audit(request["uid"], "web_upload", f"{rec['id']}:{data.get('name')}")
    m.schedule_backup()
    return web.json_response({"ok": True, "message": msg})


async def api_newbot(request):
    uid = request["uid"]
    data = await json_body(request)
    part = part_path(uid, data.get("id", ""))
    if not part.exists():
        raise ApiError(400, "لم يتم العثور على الملف المرفوع، أعد الرفع")
    folder = None
    paid = 0
    try:
        bots = await m.get_user_bots(uid)
        if not request["admin"] and len([b for b in bots if b["status"] != "rejected"]) >= m.MAX_BOTS_PER_USER:
            raise ApiError(400, f"وصلت للحد الأقصى ({m.MAX_BOTS_PER_USER} بوتات)")
        name = str(data.get("bot_name", "")).strip()[:64]
        if not name or name.startswith("/") or "http" in name or "t.me/" in name:
            raise ApiError(400, "اسم البوت غير صالح")
        token = str(data.get("token", "")).strip()
        if not m.TOKEN_RE.match(token):
            raise ApiError(400, "صيغة التوكن غير صحيحة")
        if token == m.BOT_TOKEN:
            raise ApiError(400, "لا يمكن استخدام توكن بوت الاستضافة نفسه")
        if not await m.validate_token(token):
            raise ApiError(400, "التوكن غير صالح أو تم إلغاؤه")
        try:
            pkg = await m.get_package(int(data.get("package_id")))
        except (TypeError, ValueError):
            pkg = None
        if not pkg:
            raise ApiError(400, "اختر باقة صالحة")
        file_name = str(data.get("file_name", "bot.zip"))
        low = file_name.lower()
        if not (low.endswith(".zip") or low.endswith(".py")):
            raise ApiError(400, "الملف يجب أن يكون .zip أو .py")
        size = part.stat().st_size
        limit = int(pkg["disk_mb"] or 0) * MB
        if limit <= 0:
            limit = 1 << 62   # باقة بدون حد
        folder = m.UPLOADS_DIR / secrets.token_hex(16)
        folder.mkdir(parents=True)
        if low.endswith(".zip"):
            if not zipfile.is_zipfile(part):
                raise ApiError(400, "الملف المضغوط تالف أو غير صالح")
            _, total = await asyncio.to_thread(zip_info, part)
            if not request["admin"] and total > limit:
                raise ApiError(413, f"حجم الملفات بعد فك الضغط ({human(total)}) أكبر من مساحة الباقة ({human(limit)})")
            await asyncio.to_thread(extract_zip, part, folder, None if request["admin"] else limit)
            await asyncio.to_thread(flatten_single_dir, folder)
            main_py = None
            wanted = str(data.get("main_file", "")).strip()
            if wanted:
                cand = safe_join(folder, wanted)
                if cand.is_file() and cand.suffix == ".py":
                    main_py = cand
            main_py = main_py or m.find_main_py(folder)
            if not main_py:
                raise ApiError(400, "لم يتم العثور على أي ملف بايثون (.py) داخل الملف المضغوط")
        else:
            if not request["admin"] and size > limit:
                raise ApiError(413, "الملف أكبر من مساحة الباقة")
            main_py = folder / m.safe_filename(file_name)
            await asyncio.to_thread(shutil.move, str(part), str(main_py))
        try:
            ast.parse(main_py.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise ApiError(400, f"الملف {main_py.name} فيه خطأ برمجي في السطر {exc.lineno}: {exc.msg}")
        price = 0 if request["admin"] else int(pkg["price_points"])
        if price and not await m.spend_points(uid, price):
            raise ApiError(400, f"رصيدك غير كافٍ، تحتاج {price} نقطة")
        paid = price
        main_rel = main_py.relative_to(folder).as_posix()
        bot_id = await m.create_bot_upload(
            uid, main_py, m.safe_filename(file_name), main_rel, name, token,
            pkg["id"], pkg["price_points"], pkg["duration_days"], pkg["ram_mb"],
            pkg["cpu_percent"], pkg["disk_mb"],
        )
        paid = 0
        folder = None  # أصبح ملكاً للبوت المسجل، لا نحذفه
        auto = request["admin"] and data.get("auto_approve")
        if auto:
            await m.claim_pending_bot(bot_id, "approving")
            await m.activate_bot(bot_id)
        else:
            for aid in await m.get_admin_ids():
                await m.notify(
                    _bot, aid,
                    f"📥 طلب جديد #{bot_id} (من لوحة الويب)\n👤 المستخدم: <code>{uid}</code>\n🤖 البوت: {m.esc(name)}",
                    m.approval_kb(bot_id),
                )
        await m.audit(uid, "web_new_bot", str(bot_id))
        m.schedule_backup()
        folder = None
        return web.json_response({
            "ok": True, "bot_id": bot_id, "main": main_rel,
            "message": "✅ تم رفع البوت وتفعيله" if auto else "✅ تم رفع البوت بنجاح وبانتظار موافقة الإدارة",
        })
    finally:
        part.unlink(missing_ok=True)
        if paid:
            await m.update_points(uid, paid)
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


# ----- المكتبات والإعدادات والطرفية -----
PIP_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-\[\],=<>!~+@:/]*$")


async def api_pip(request):
    rec = await load_bot(request, edit=True)
    fp, root, log = bot_dirs(rec)
    data = await json_body(request)
    action = data.get("action", "install")
    if action == "install":
        pkgs = str(data.get("packages", "")).split()
        if not pkgs or len(pkgs) > 30 or not all(PIP_ARG_RE.match(p) and not p.startswith("-") for p in pkgs):
            raise ApiError(400, "أسماء مكتبات غير صالحة")
    elif action == "reinstall":
        (root / ".requirements_installed").unlink(missing_ok=True)
        pkgs = []
    elif action == "reset_venv":
        if await m.is_bot_alive(rec):
            raise ApiError(400, "أوقف البوت أولاً")
        await asyncio.to_thread(shutil.rmtree, root / "venv", True)
        (root / ".requirements_installed").unlink(missing_ok=True)
        pkgs = []
    else:
        raise ApiError(400, "إجراء غير معروف")

    async def job():
        try:
            m.append_log(log, f"[Web] بدء: {action} {' '.join(pkgs)}")
            py = await m.ensure_environment(root, fp.parent, log)
            if pkgs:
                rc = await m.run_logged(
                    [str(py), "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check", *pkgs],
                    log, 900, m.build_env(root),
                )
                m.append_log(log, f"[Web] انتهى التثبيت {'✅' if rc == 0 else '❌'} (rc={rc})")
            else:
                m.append_log(log, "[Web] ✅ البيئة جاهزة")
        except Exception as exc:
            m.append_log(log, f"[Web] ❌ {exc}")

    spawn(job())
    return web.json_response({"ok": True, "message": "⏳ بدأ التنفيذ، تابع التقدم في تبويب السجل"})


async def api_bot_settings(request):
    rec = await load_bot(request, edit=True)
    data = await json_body(request)
    updates = {}
    if "bot_name" in data:
        name = str(data["bot_name"]).strip()[:64]
        if not name:
            raise ApiError(400, "اسم غير صالح")
        updates["bot_name"] = name
    if data.get("token"):
        token = str(data["token"]).strip()
        if not m.TOKEN_RE.match(token) or token == m.BOT_TOKEN:
            raise ApiError(400, "توكن غير صالح")
        if not await m.validate_token(token):
            raise ApiError(400, "التوكن غير صالح أو تم إلغاؤه")
        updates["bot_token"] = token
    if not updates:
        raise ApiError(400, "لا توجد تغييرات")
    sets = ",".join(f"{k}=?" for k in updates)
    async with m.connect() as db:
        await db.execute(f"UPDATE bots SET {sets} WHERE id=?", (*updates.values(), rec["id"]))
        await db.commit()
    m.schedule_backup()
    return web.json_response({"ok": True, "message": "✅ تم الحفظ" + (" — أعد تشغيل البوت ليستخدم التوكن الجديد" if "bot_token" in updates else "")})


async def _run_shell(cmd: str, cwd: Path, env: dict, timeout: int):
    proc = await asyncio.create_subprocess_shell(
        cmd, cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        rc = proc.returncode
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, 9)
        except Exception:
            proc.kill()
        out, rc = "\n[انتهت المهلة]".encode(), -1
    text = (out or b"").decode("utf-8", "replace")
    if len(text) > 200_000:
        text = "…\n" + text[-200_000:]
    return rc, text


async def api_bot_terminal(request):
    rec = await load_bot(request, edit=True)
    if not request["admin"] and await m.get_setting("web_user_terminal", "0") != "1":
        raise ApiError(403, "الطرفية غير مفعّلة من الإدارة")
    fp, root, _ = bot_dirs(rec)
    data = await json_body(request)
    cmd = str(data.get("cmd", "")).strip()
    if not cmd:
        raise ApiError(400, "أدخل أمراً")
    cwd = safe_join(root, data.get("cwd", ""))
    if not cwd.is_dir():
        cwd = root
    env = m.build_env(root, rec["bot_token"] or "")
    venv_bin = m.venv_python(root).parent
    if venv_bin.exists():
        env["PATH"] = f"{venv_bin}:{env['PATH']}"
        env["VIRTUAL_ENV"] = str(root / "venv")
    rc, out = await _run_shell(cmd, cwd, env, 300 if request["admin"] else 120)
    await m.audit(request["uid"], "web_terminal", f"{rec['id']}: {cmd[:200]}")
    return web.json_response({"ok": True, "rc": rc, "output": out})


# =========================
# API الأدمن
# =========================
def _meminfo():
    info = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0]) * 1024
    except Exception:
        pass
    # حدود الحاوية (cgroup) إن وجدت
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = Path(p).read_text().strip()
            if v.isdigit() and int(v) < (1 << 50):
                info["CgroupLimit"] = int(v)
                break
        except Exception:
            pass
    for p in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            info["CgroupUsage"] = int(Path(p).read_text().strip())
            break
        except Exception:
            pass
    return info


async def api_admin_stats(request):
    need_admin(request)
    async with m.connect() as db:
        users = (await (await db.execute("SELECT COUNT(*), COALESCE(SUM(points),0), COALESCE(SUM(is_banned),0) FROM users")).fetchone())
        by_status = dict(await (await db.execute("SELECT status, COUNT(*) FROM bots GROUP BY status")).fetchall())
        payments = (await (await db.execute("SELECT COUNT(*), COALESCE(SUM(stars),0) FROM payments")).fetchone())
    mem = _meminfo()
    data_dir = m.UPLOADS_DIR.parent
    du = shutil.disk_usage(data_dir)
    uploads = await asyncio.to_thread(dir_size, m.UPLOADS_DIR, False)
    try:
        load = os.getloadavg()
    except OSError:
        load = (0, 0, 0)
    return web.json_response({"ok": True, "stats": {
        "users": users[0], "points_total": users[1], "banned": users[2],
        "bots": by_status, "payments": payments[0], "stars": payments[1],
        "running_processes": len([p for p in m._running_processes.values() if p.poll() is None]),
        "load": load, "cpus": os.cpu_count(),
        "mem_total": mem.get("CgroupLimit") or mem.get("MemTotal", 0),
        "mem_used": mem.get("CgroupUsage") or (mem.get("MemTotal", 0) - mem.get("MemAvailable", 0)),
        "disk_total": du.total, "disk_used": du.used, "disk_free": du.free,
        "uploads_size": uploads,
        "uptime": int(time.time() - _started_at),
        "python": sys.version.split()[0],
        "mongo": m._store is not None,
        "data_dir": str(data_dir),
        "panel_url": public_url(),
        "max_upload": WEB_MAX_UPLOAD,
    }})


async def api_admin_bot(request):
    need_admin(request)
    rec = await load_bot(request)
    data = await json_body(request)
    action = data.get("action")
    bid = rec["id"]
    uid = request["uid"]
    if action == "approve":
        if rec["status"] != "pending" or not await m.claim_pending_bot(bid, "approving"):
            raise ApiError(400, "الطلب غير متاح أو تمت معالجته")
        await m.activate_bot(bid)
        await m.audit(uid, "approve_bot", str(bid))
        await m.notify(_bot, rec["user_id"], f"🎉 تمت الموافقة على بوتك «{m.esc(rec['bot_name'])}»! يمكنك تشغيله الآن.")
        msg = "✅ تمت الموافقة"
    elif action == "reject":
        if rec["status"] != "pending" or not await m.claim_pending_bot(bid, "rejected"):
            raise ApiError(400, "الطلب غير متاح أو تمت معالجته")
        if rec["price_points"]:
            await m.update_points(rec["user_id"], rec["price_points"])
        await m.remove_bot_dir(rec)
        await m.audit(uid, "reject_bot", str(bid))
        await m.notify(_bot, rec["user_id"], f"❌ تم رفض بوتك «{m.esc(rec['bot_name'])}» وأُعيدت إليك {rec['price_points']} نقطة.")
        msg = "❌ تم الرفض وإرجاع النقاط"
    elif action == "limits":
        fields = {}
        for k, lo, hi in (("ram_mb", 32, 1 << 20), ("cpu_percent", 1, 6400), ("disk_mb", 0, 1 << 22), ("duration_days", 1, 36500)):
            if k in data and str(data[k]).strip() != "":
                try:
                    v = int(data[k])
                except (TypeError, ValueError):
                    raise ApiError(400, f"قيمة غير صالحة: {k}")
                if not lo <= v <= hi:
                    raise ApiError(400, f"{k} خارج النطاق")
                fields[k] = v
        add_days = int(data.get("add_days") or 0)
        if fields:
            sets = ",".join(f"{k}=?" for k in fields)
            async with m.connect() as db:
                await db.execute(f"UPDATE bots SET {sets} WHERE id=?", (*fields.values(), bid))
                await db.commit()
        if add_days:
            base = max(m.parse_dt(rec["expires_at"]) or m.utcnow(), m.utcnow())
            exp = (base + m.dt.timedelta(days=add_days)).isoformat()
            async with m.connect() as db:
                await db.execute(
                    "UPDATE bots SET expires_at=?, reminder_sent=0, "
                    "status=CASE WHEN status='expired' THEN 'stopped' ELSE status END WHERE id=?", (exp, bid))
                await db.commit()
        await m.audit(uid, "web_limits", f"{bid}:{fields}:+{add_days}d")
        msg = "✅ تم تحديث موارد البوت (أعد التشغيل لتطبيق حد الرام/القرص)"
    elif action == "status":
        st = data.get("status")
        if st not in ("approved", "stopped", "expired", "pending"):
            raise ApiError(400, "حالة غير صالحة")
        await m.stop_bot(bid, st) if rec["status"] == "running" else await m.set_bot_status(bid, st)
        msg = f"✅ الحالة الآن: {st}"
    else:
        raise ApiError(400, "إجراء غير معروف")
    m.schedule_backup()
    return web.json_response({"ok": True, "message": msg})


async def api_admin_users(request):
    need_admin(request)
    q = request.query.get("q", "").strip()
    offset = max(0, int(request.query.get("offset", "0") or 0))
    async with m.connect() as db:
        db.row_factory = m.aiosqlite.Row
        sql = ("SELECT u.*, (SELECT COUNT(*) FROM bots b WHERE b.user_id=u.user_id) AS bots, "
               "(SELECT 1 FROM admins a WHERE a.user_id=u.user_id) AS is_admin FROM users u")
        args = []
        if q:
            sql += " WHERE CAST(u.user_id AS TEXT) LIKE ? OR u.username LIKE ?"
            args += [f"%{q}%", f"%{q}%"]
        sql += " ORDER BY u.joined_at DESC LIMIT 50 OFFSET ?"
        args.append(offset)
        rows = await (await db.execute(sql, args)).fetchall()
    return web.json_response({"ok": True, "users": [dict(r) for r in rows]})


async def api_admin_user(request):
    need_admin(request)
    data = await json_body(request)
    try:
        target = int(data.get("user_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "آيدي غير صالح")
    action = data.get("action")
    me = request["uid"]
    user = await m.get_user(target)
    if action in ("points", "ban", "unban") and not user:
        raise ApiError(404, "المستخدم غير مسجل")
    if action == "points":
        delta = int(data.get("value") or 0)
        if delta < 0 and user["points"] + delta < 0:
            delta = -user["points"]
        await m.update_points(target, delta)
        await m.audit(me, "web_points", f"{target}:{delta}")
        if delta > 0 and data.get("notify"):
            await m.notify(_bot, target, f"🎁 تمت إضافة {delta} نقطة إلى رصيدك من الإدارة.")
        msg = f"✅ تم تعديل الرصيد ({delta:+d})"
    elif action in ("ban", "unban"):
        if action == "ban" and await m.is_admin(target):
            raise ApiError(400, "لا يمكن حظر مشرف")
        async with m.connect() as db:
            await db.execute("UPDATE users SET is_banned=? WHERE user_id=?", (1 if action == "ban" else 0, target))
            await db.commit()
        if action == "ban":
            for b in await m.get_user_bots(target):
                if b["status"] == "running":
                    await m.stop_bot(b["id"])
        await m.audit(me, "web_ban", f"{target}:{action}")
        msg = "🚫 تم الحظر وإيقاف بوتاته" if action == "ban" else "✅ تم فك الحظر"
    elif action in ("add_admin", "remove_admin"):
        need_super(request)
        if target == m.SUPER_ADMIN_ID:
            raise ApiError(400, "لا يمكن تعديل المالك")
        async with m.connect() as db:
            if action == "add_admin":
                await db.execute("INSERT OR IGNORE INTO admins(user_id, added_at) VALUES(?,?)", (target, m.now_iso()))
            else:
                await db.execute("DELETE FROM admins WHERE user_id=?", (target,))
            await db.commit()
        await m.audit(me, "web_" + action, str(target))
        msg = "✅ تم"
    elif action == "message":
        text = str(data.get("text", "")).strip()
        if not text:
            raise ApiError(400, "اكتب رسالة")
        await _bot.send_message(target, text)
        msg = "✅ تم إرسال الرسالة"
    else:
        raise ApiError(400, "إجراء غير معروف")
    m.schedule_backup()
    return web.json_response({"ok": True, "message": msg})


async def api_admin_admins(request):
    need_admin(request)
    async with m.connect() as db:
        db.row_factory = m.aiosqlite.Row
        rows = await (await db.execute(
            "SELECT a.user_id, a.added_at, u.username FROM admins a LEFT JOIN users u ON u.user_id=a.user_id")).fetchall()
    return web.json_response({"ok": True, "admins": [dict(r) for r in rows], "super": m.SUPER_ADMIN_ID})


async def api_admin_settings(request):
    need_admin(request)
    if request.method == "POST":
        data = await json_body(request)
        for k, v in data.items():
            if k in EDITABLE_SETTINGS:
                await m.set_setting(k, str(v).strip())
        await m.audit(request["uid"], "web_settings", json.dumps(data, ensure_ascii=False)[:500])
        m.schedule_backup()
    vals = {k: await m.get_setting(k, m.DEFAULT_SETTINGS.get(k, "0")) for k in EDITABLE_SETTINGS}
    return web.json_response({"ok": True, "settings": vals, "labels": EDITABLE_SETTINGS})


async def api_admin_packages(request):
    need_admin(request)
    data = await json_body(request)
    action = data.get("action")
    if action == "delete":
        await m.delete_package(int(data.get("id")))
        msg = "🗑 تم حذف الباقة"
    elif action in ("create", "update"):
        try:
            vals = (
                str(data["name"]).strip()[:64] or "باقة",
                max(0, int(data["price_points"])), max(1, int(data["duration_days"])),
                max(32, int(data["ram_mb"])), max(1, int(data["cpu_percent"])), (0 if int(data["disk_mb"]) <= 0 else max(10, int(data["disk_mb"]))),
            )
        except (KeyError, TypeError, ValueError):
            raise ApiError(400, "أكمل كل الحقول بأرقام صحيحة")
        if action == "create":
            await m.create_package(*vals)
        else:
            async with m.connect() as db:
                await db.execute(
                    "UPDATE packages SET name=?,price_points=?,duration_days=?,ram_mb=?,cpu_percent=?,disk_mb=? WHERE id=?",
                    (*vals, int(data["id"])))
                await db.commit()
        msg = "✅ تم حفظ الباقة"
    else:
        raise ApiError(400, "إجراء غير معروف")
    m.schedule_backup()
    return web.json_response({"ok": True, "message": msg})


async def api_admin_channels(request):
    need_admin(request)
    if request.method == "POST":
        data = await json_body(request)
        if data.get("action") == "remove":
            await m.remove_force_channel(str(data.get("chat_id")))
        else:
            cid = m.normalize_channel(str(data.get("chat_id", "")))
            try:
                chat = await _bot.get_chat(cid)
                member = await _bot.get_chat_member(chat.id, _bot.id)
            except Exception:
                raise ApiError(400, "تعذر الوصول للقناة، تأكد من المعرف وأن البوت مشرف فيها")
            if member.status not in ("administrator", "creator"):
                raise ApiError(400, "البوت ليس مشرفاً في القناة")
            await m.add_force_channel(cid if cid.startswith("@") else str(chat.id), chat.title or cid)
        m.schedule_backup()
    return web.json_response({"ok": True, "channels": [dict(c) for c in await m.list_force_channels()]})


_broadcast_state = {"running": False, "sent": 0, "failed": 0, "total": 0}


async def api_admin_broadcast(request):
    need_admin(request)
    if request.method == "GET":
        return web.json_response({"ok": True, **_broadcast_state})
    data = await json_body(request)
    text = str(data.get("text", "")).strip()
    if not text:
        raise ApiError(400, "اكتب نص الإذاعة")
    if _broadcast_state["running"]:
        raise ApiError(400, "يوجد إذاعة قيد التنفيذ")
    ids = await m.get_all_user_ids()
    _broadcast_state.update(running=True, sent=0, failed=0, total=len(ids))

    async def job():
        try:
            for uid in ids:
                for _ in range(2):
                    try:
                        await _bot.send_message(uid, text)
                        _broadcast_state["sent"] += 1
                        break
                    except m.TelegramRetryAfter as exc:
                        await asyncio.sleep(exc.retry_after + 1)
                    except Exception:
                        _broadcast_state["failed"] += 1
                        break
                await asyncio.sleep(0.04)
        finally:
            _broadcast_state["running"] = False

    spawn(job())
    await m.audit(request["uid"], "web_broadcast", text[:200])
    return web.json_response({"ok": True, "message": f"⏳ بدأت الإذاعة إلى {len(ids)} مستخدم"})


async def api_admin_audit(request):
    need_admin(request)
    async with m.connect() as db:
        db.row_factory = m.aiosqlite.Row
        rows = await (await db.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")).fetchall()
    return web.json_response({"ok": True, "logs": [dict(r) for r in rows]})


async def api_admin_terminal(request):
    need_super(request)
    data = await json_body(request)
    cmd = str(data.get("cmd", "")).strip()
    if not cmd:
        raise ApiError(400, "أدخل أمراً")
    cwd = Path(data.get("cwd") or m.BASE_DIR)
    if not cwd.is_dir():
        cwd = m.BASE_DIR
    rc, out = await _run_shell(cmd, cwd, dict(os.environ), 600)
    await m.audit(request["uid"], "web_admin_terminal", cmd[:200])
    return web.json_response({"ok": True, "rc": rc, "output": out})


async def api_admin_backup(request):
    need_admin(request)
    if m._store is None:
        raise ApiError(400, "MongoDB غير مفعّل (أضف MONGO_URI)")
    r = await m.backup_now()
    return web.json_response({"ok": True, "message": f"☁️ تم النسخ: {r}"})


async def api_admin_dbdownload(request):
    need_super(request)
    out = tmp_dir() / f"db_{secrets.token_hex(6)}.db"
    async with m.connect() as db:
        await db.execute("VACUUM INTO ?", (str(out),))
    asyncio.get_running_loop().call_later(600, lambda: out.unlink(missing_ok=True))
    return web.FileResponse(out, headers={"Content-Disposition": "attachment; filename=database.db"})


# =========================
# التشغيل
# =========================
def build_app() -> web.Application:
    app = web.Application(middlewares=[api_middleware], client_max_size=32 * MB)
    r = app.router
    r.add_get("/", page_index)
    r.add_get("/health", health)
    r.add_get("/login", page_login)
    r.add_get("/logout", page_logout)
    r.add_post("/api/login", api_login)
    r.add_get("/api/me", api_me)
    r.add_get("/api/packages", api_packages)
    r.add_get("/api/bots", api_bots)
    r.add_post("/api/newbot", api_newbot)
    r.add_post("/api/upload/chunk", api_upload_chunk)
    r.add_post("/api/upload/abort", api_upload_abort)
    r.add_get("/api/bot/{bot_id}", api_bot)
    r.add_post("/api/bot/{bot_id}/action", api_bot_action)
    r.add_get("/api/bot/{bot_id}/log", api_log)
    r.add_post("/api/bot/{bot_id}/log/clear", api_log_clear)
    r.add_get("/api/bot/{bot_id}/files", api_files)
    r.add_get("/api/bot/{bot_id}/file", api_file_read)
    r.add_post("/api/bot/{bot_id}/file", api_file_save)
    r.add_post("/api/bot/{bot_id}/fs", api_fs_op)
    r.add_get("/api/bot/{bot_id}/download", api_download)
    r.add_post("/api/bot/{bot_id}/upload/finish", api_upload_finish)
    r.add_post("/api/bot/{bot_id}/pip", api_pip)
    r.add_post("/api/bot/{bot_id}/settings", api_bot_settings)
    r.add_post("/api/bot/{bot_id}/terminal", api_bot_terminal)
    r.add_post("/api/admin/bot/{bot_id}", api_admin_bot)
    r.add_get("/api/admin/stats", api_admin_stats)
    r.add_get("/api/admin/users", api_admin_users)
    r.add_post("/api/admin/user", api_admin_user)
    r.add_get("/api/admin/admins", api_admin_admins)
    r.add_route("*", "/api/admin/settings", api_admin_settings)
    r.add_post("/api/admin/packages", api_admin_packages)
    r.add_route("*", "/api/admin/channels", api_admin_channels)
    r.add_route("*", "/api/admin/broadcast", api_admin_broadcast)
    r.add_get("/api/admin/audit", api_admin_audit)
    r.add_post("/api/admin/terminal", api_admin_terminal)
    r.add_post("/api/admin/backup", api_admin_backup)
    r.add_get("/api/admin/db", api_admin_dbdownload)
    return app


async def _janitor():
    while True:
        await asyncio.sleep(3600)
        try:
            cleanup_tmp()
        except Exception:
            logging.exception("panel janitor")


async def start(main_module, bot):
    """يُستدعى من main() في البوت. يرجع runner لإيقافه عند الإغلاق."""
    global m, _bot
    m = main_module
    _bot = bot
    cleanup_tmp()
    app = build_app()
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    spawn(_janitor())
    logging.info("🌐 لوحة التحكم تعمل على المنفذ %s — %s", port, public_url())
    return runner
