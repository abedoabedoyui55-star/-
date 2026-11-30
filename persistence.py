"""
persistence.py — حفظ بيانات بوت الاستضافة في MongoDB Atlas حتى لا تضيع عند إعادة تشغيل الاستضافة.

الفكرة: يبقى البوت يعمل على SQLite محلياً (سريع وبدون تعديل منطقه)، وهذه الوحدة:
  1) تأخذ لقطة من database.db ومن مجلدات البوتات المرفوعة وتخزنها في MongoDB (GridFS).
  2) عند الإقلاع على سيرفر جديد/فارغ ترجع كل شيء تلقائياً.
  3) تصلح مسارات البوتات المخزنة بعد النقل إلى سيرفر آخر.
  4) تستورد مستخدمين من ملف (CSV / JSON / TXT / SQLite / ZIP) بدمج لا يحذف أي شيء.
  5) تدمج ملف ZIP جديد داخل بوت قائم دون مسح ملفات بياناته.

لا تستورد هذه الوحدة aiogram، فهي قابلة للاختبار وحدها.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Optional

log = logging.getLogger("persistence")

# ما لا نحفظه في النسخة الاحتياطية (يُعاد بناؤه تلقائياً عند التشغيل)
EXCLUDE_DIRS = {"venv", "__pycache__", "site-packages", ".git", "node_modules", "__MACOSX"}
EXCLUDE_FILES = {"bot.log", ".requirements_installed", "requirements.safe.txt"}
# ملفات بيانات لا نستبدلها أبداً عند دمج ZIP جديد داخل بوت قائم
PROTECTED_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm")
PROTECTED_NAMES = {".env"}

DB_BLOB = "database.db.gz"
BOT_PREFIX = "bot_"
MARKER_NAME = ".mongo_sync.json"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# مخزن الملفات (MongoDB GridFS)
# ---------------------------------------------------------------------------
class MongoStore:
    """مخزن بسيط: put / get / meta / names / delete فوق GridFS."""

    def __init__(self, uri: str, db_name: str = "hosting_bot"):
        import certifi
        import gridfs
        from pymongo import MongoClient

        kwargs = {"serverSelectionTimeoutMS": 10000, "connectTimeoutMS": 10000}
        if uri.startswith("mongodb+srv://") or "ssl=true" in uri.lower() or "tls=true" in uri.lower():
            kwargs["tlsCAFile"] = certifi.where()
        self.client = MongoClient(uri, **kwargs)
        self.client.admin.command("ping")  # يفشل مبكراً إن كان الرابط/الشبكة خاطئاً
        self.db = self.client[db_name]
        self.bucket = gridfs.GridFSBucket(self.db, bucket_name="backups")

    def _versions(self, name: str):
        return list(self.bucket.find({"filename": name}).sort("uploadDate", -1))

    def put(self, name: str, data: bytes, sha: str) -> None:
        # نرفع النسخة الجديدة أولاً ثم نحذف القديمة، فلا توجد لحظة بلا نسخة
        self.bucket.upload_from_stream(name, data, metadata={"sha": sha, "ts": time.time()})
        for old in self._versions(name)[1:]:
            self.bucket.delete(old._id)

    def meta(self, name: str) -> Optional[str]:
        v = self._versions(name)
        return (v[0].metadata or {}).get("sha") if v else None

    def get(self, name: str) -> Optional[bytes]:
        v = self._versions(name)
        if not v:
            return None
        return self.bucket.open_download_stream(v[0]._id).read()

    def names(self, prefix: str = "") -> list[str]:
        rx = "^" + re.escape(prefix)
        return sorted({f.filename for f in self.bucket.find({"filename": {"$regex": rx}})})

    def delete(self, name: str) -> None:
        for v in self._versions(name):
            self.bucket.delete(v._id)


# ---------------------------------------------------------------------------
# قاعدة البيانات: لقطة واسترجاع
# ---------------------------------------------------------------------------
def snapshot_db(db_path: Path) -> bytes:
    """لقطة متسقة من SQLite (آمنة أثناء الكتابة) مضغوطة gzip."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(str(db_path), timeout=30)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        raw = Path(tmp).read_bytes()
    finally:
        Path(tmp).unlink(missing_ok=True)
    return gzip.compress(raw, compresslevel=6, mtime=0)


def restore_db(blob: bytes, db_path: Path) -> None:
    raw = gzip.decompress(blob)
    if not raw.startswith(b"SQLite format 3"):
        raise ValueError("النسخة المخزنة ليست قاعدة SQLite صالحة")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".restoring")
    tmp.write_bytes(raw)
    # تحقق أخيراً أنها تُفتح قبل أن نستبدل بها الملف الحالي
    con = sqlite3.connect(str(tmp))
    try:
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        con.close()
    for ext in ("-wal", "-shm"):
        Path(str(db_path) + ext).unlink(missing_ok=True)
    os.replace(tmp, db_path)


def _read_marker(base_dir: Path) -> dict:
    try:
        return json.loads((base_dir / MARKER_NAME).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_marker(base_dir: Path, **kw) -> None:
    m = _read_marker(base_dir)
    m.update(kw)
    try:
        (base_dir / MARKER_NAME).write_text(json.dumps(m), encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# مجلدات البوتات: حزم واستخراج
# ---------------------------------------------------------------------------
def pack_folder(folder: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p in sorted(folder.rglob("*")):
            rel = p.relative_to(folder)
            if any(part in EXCLUDE_DIRS for part in rel.parts) or p.name in EXCLUDE_FILES:
                continue
            if p.is_symlink():
                continue
            tar.add(str(p), arcname=rel.as_posix(), recursive=False)
    return gzip.compress(buf.getvalue(), compresslevel=6, mtime=0)


def unpack_folder(blob: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest_r = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(blob)), mode="r") as tar:
        for m in tar.getmembers():
            target = (dest / m.name).resolve()
            if target != dest_r and dest_r not in target.parents:
                raise ValueError("مسار غير آمن داخل النسخة الاحتياطية")
            if not (m.isfile() or m.isdir()):
                continue
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(m) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)


def _bot_blob_name(folder_name: str) -> str:
    return f"{BOT_PREFIX}{folder_name}.tar.gz"


def _uploads_rel(path_str: str, uploads_name: str) -> Optional[tuple]:
    """يرجع أجزاء المسار بعد مجلد uploaded_bots (يعمل مع مسارات Windows/Linux القديمة)."""
    if not path_str:
        return None
    parts = re.split(r"[\\/]+", str(path_str))
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] == uploads_name and i + 1 < len(parts):
            return tuple(p for p in parts[i + 1:] if p)
    return None


def referenced_folders(db_path: Path, uploads_name: str) -> set[str]:
    out: set[str] = set()
    if not db_path.exists():
        return out
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        for (fp,) in con.execute("SELECT file_path FROM bots WHERE file_path IS NOT NULL"):
            rel = _uploads_rel(fp, uploads_name)
            if rel:
                out.add(rel[0])
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


def rebase_bot_paths(db_path: Path, uploads_dir: Path) -> int:
    """بعد النقل لسيرفر آخر تتغير المسارات المطلقة؛ نعيد كتابتها لتشير للمجلد الحالي."""
    if not db_path.exists():
        return 0
    changed = 0
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        rows = con.execute("SELECT id, file_path FROM bots WHERE file_path IS NOT NULL").fetchall()
        for bot_id, fp in rows:
            rel = _uploads_rel(fp, uploads_dir.name)
            if not rel:
                continue
            new = str(uploads_dir.joinpath(*rel))
            if new != fp:
                con.execute("UPDATE bots SET file_path=? WHERE id=?", (new, bot_id))
                changed += 1
        con.commit()
    except sqlite3.Error as exc:
        log.warning("rebase_bot_paths: %s", exc)
    finally:
        con.close()
    return changed


# ---------------------------------------------------------------------------
# المزامنة
# ---------------------------------------------------------------------------
def sync_down(store, base_dir: Path, db_path: Path, uploads_dir: Path) -> dict:
    """عند الإقلاع: استرجع من MongoDB ما هو ناقص محلياً. لا يحذف شيئاً أبداً."""
    report = {"db": "kept", "bots_restored": 0, "bots_failed": 0}
    uploads_dir.mkdir(parents=True, exist_ok=True)
    remote_sha = store.meta(DB_BLOB)
    local_ok = db_path.exists() and db_path.stat().st_size > 0

    if remote_sha is None:
        report["db"] = "nothing_remote"
    elif not local_ok:
        restore_db(store.get(DB_BLOB), db_path)
        _write_marker(base_dir, db_sha=remote_sha)
        report["db"] = "restored"
    elif _read_marker(base_dir).get("db_sha") == remote_sha:
        report["db"] = "kept_local"  # القاعدة المحلية امتداد آخر مزامنة، وربما أحدث منها
    else:
        # قاعدة محلية غريبة (مثلاً جاءت داخل ملف مضغوط قديم): نعتمد MongoDB ونحتفظ بالمحلية جانباً
        side = db_path.with_name(f"{db_path.stem}.local-{int(time.time())}.db")
        shutil.copy2(db_path, side)
        restore_db(store.get(DB_BLOB), db_path)
        _write_marker(base_dir, db_sha=remote_sha)
        report["db"] = f"remote_wins(local_kept={side.name})"

    rebase_bot_paths(db_path, uploads_dir)

    wanted = referenced_folders(db_path, uploads_dir.name)
    for folder_name in sorted(wanted):
        dest = uploads_dir / folder_name
        if dest.exists():
            continue
        blob = store.get(_bot_blob_name(folder_name))
        if blob is None:
            continue
        try:
            unpack_folder(blob, dest)
            report["bots_restored"] += 1
        except Exception as exc:
            shutil.rmtree(dest, ignore_errors=True)
            report["bots_failed"] += 1
            log.error("فشل استرجاع بوت %s: %s", folder_name, exc)
    return report


def sync_up(store, base_dir: Path, db_path: Path, uploads_dir: Path) -> dict:
    """رفع لقطة جديدة لما تغيّر فقط، وتنظيف نسخ البوتات المحذوفة."""
    report = {"db": "unchanged", "bots_uploaded": 0, "bots_pruned": 0}
    if db_path.exists() and db_path.stat().st_size > 0:
        blob = snapshot_db(db_path)
        sha = _sha(blob)
        if sha != store.meta(DB_BLOB):
            store.put(DB_BLOB, blob, sha)
            report["db"] = "uploaded"
        _write_marker(base_dir, db_sha=sha)

    referenced = referenced_folders(db_path, uploads_dir.name)
    present = {p.name for p in uploads_dir.iterdir() if p.is_dir()} if uploads_dir.exists() else set()
    for name in sorted(present):
        blob = pack_folder(uploads_dir / name)
        sha = _sha(blob)
        if sha != store.meta(_bot_blob_name(name)):
            store.put(_bot_blob_name(name), blob, sha)
            report["bots_uploaded"] += 1

    # نحذف النسخة فقط إذا لم يعد لها سجل في القاعدة ولا مجلد محلي (بوت حُذف فعلاً)
    for blob_name in store.names(BOT_PREFIX):
        folder_name = blob_name[len(BOT_PREFIX):-len(".tar.gz")]
        if folder_name not in referenced and folder_name not in present:
            store.delete(blob_name)
            report["bots_pruned"] += 1
    return report


# ---------------------------------------------------------------------------
# استيراد المستخدمين (دمج بلا حذف)
# ---------------------------------------------------------------------------
def _norm_key(k: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", str(k).strip().lower().replace(" ", "_"))


_ALIASES = {
    "user_id": "user_id", "id": "user_id", "uid": "user_id", "userid": "user_id", "telegram_id": "user_id",
    "points": "points", "point": "points", "balance": "points", "coins": "points",
    "username": "username", "user_name": "username",
    "vip": "vip", "referred_by": "referred_by", "last_daily": "last_daily",
    "joined_at": "joined_at", "is_banned": "is_banned", "banned": "is_banned",
}


def _clean_row(raw: dict) -> Optional[dict]:
    row = {}
    for k, v in raw.items():
        key = _ALIASES.get(_norm_key(k))
        if key and v is not None and str(v).strip() != "":
            row[key] = v
    try:
        row["user_id"] = int(str(row["user_id"]).strip())
    except (KeyError, ValueError):
        return None
    if row["user_id"] <= 0:
        return None
    for k in ("points", "vip", "referred_by", "is_banned"):
        if k in row:
            try:
                row[k] = int(float(str(row[k]).strip()))
            except ValueError:
                row.pop(k)
    if "points" in row:
        row["points"] = max(0, row["points"])
    row["username"] = str(row.get("username", "")).lstrip("@")
    return row


def parse_users_file(data: bytes, filename: str) -> list[dict]:
    name = (filename or "").lower()
    rows: list[dict] = []

    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > 50 * 1024 * 1024:
                    continue
                if info.filename.lower().endswith((".csv", ".txt", ".json", ".db", ".sqlite", ".sqlite3")):
                    rows.extend(parse_users_file(zf.read(info), info.filename))
        return rows

    if name.endswith((".db", ".sqlite", ".sqlite3")) or data.startswith(b"SQLite format 3"):
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            Path(tmp).write_bytes(data)
            con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            try:
                for r in con.execute("SELECT * FROM users"):
                    c = _clean_row(dict(r))
                    if c:
                        rows.append(c)
            finally:
                con.close()
        finally:
            Path(tmp).unlink(missing_ok=True)
        return rows

    text = data.decode("utf-8-sig", errors="replace")

    if name.endswith(".json") or text.lstrip().startswith(("[", "{")):
        obj = json.loads(text)
        if isinstance(obj, dict):
            if isinstance(obj.get("users"), list):
                obj = obj["users"]
            else:  # {"123": 50, "456": 10}
                obj = [{"user_id": k, "points": v} for k, v in obj.items()]
        for item in obj:
            c = _clean_row(item if isinstance(item, dict) else {"user_id": item})
            if c:
                rows.append(c)
        return rows

    # CSV أو نص: إما سطر "id" أو "id,points" أو CSV بعناوين
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return rows
    first = [x.strip() for x in re.split(r"[,;\t ]+", lines[0].strip())]
    if any(_ALIASES.get(_norm_key(x)) for x in first):
        sample = "\n".join(lines)
        delim = ";" if sample.count(";") > sample.count(",") else ("\t" if sample.count("\t") > sample.count(",") else ",")
        for raw in csv.DictReader(io.StringIO(sample), delimiter=delim):
            c = _clean_row(raw)
            if c:
                rows.append(c)
    else:
        for line in lines:
            parts = [x.strip() for x in re.split(r"[,;\t ]+", line.strip()) if x.strip()]
            raw = {"user_id": parts[0]}
            if len(parts) > 1:
                raw["points"] = parts[1]
            c = _clean_row(raw)
            if c:
                rows.append(c)
    return rows


def import_users(db_path: Path, data: bytes, filename: str, mode: str = "skip") -> dict:
    """
    mode:
      skip   (افتراضي) أضف المستخدمين الجدد فقط، ولا تمسّ الموجودين.
      update المستخدم الموجود تُستبدل نقاطه بقيمة الملف (إن وُجدت في الملف).
      add    تُضاف نقاط الملف إلى نقاط الموجود.
    لا يحذف أي مستخدم في أي وضع.
    """
    mode = mode if mode in ("skip", "update", "add") else "skip"
    rows = parse_users_file(data, filename)
    # آخر ظهور لنفس المستخدم داخل الملف هو المعتمد
    uniq: dict[int, dict] = {}
    for r in rows:
        uniq[r["user_id"]] = r
    stats = {"read": len(rows), "unique": len(uniq), "added": 0, "updated": 0, "skipped": 0, "mode": mode}
    now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())

    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        con.execute("BEGIN IMMEDIATE")
        for uid, r in uniq.items():
            exists = con.execute("SELECT points FROM users WHERE user_id=?", (uid,)).fetchone()
            if exists is None:
                con.execute(
                    "INSERT INTO users(user_id, username, points, vip, referred_by, last_daily, joined_at, is_banned) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (uid, r.get("username", ""), r.get("points", 0), r.get("vip", 0), r.get("referred_by"),
                     r.get("last_daily"), r.get("joined_at") or now, r.get("is_banned", 0)),
                )
                stats["added"] += 1
            elif mode == "skip" or "points" not in r:
                stats["skipped"] += 1
            elif mode == "update":
                con.execute("UPDATE users SET points=? WHERE user_id=?", (r["points"], uid))
                stats["updated"] += 1
            else:  # add
                con.execute("UPDATE users SET points=points+? WHERE user_id=?", (r["points"], uid))
                stats["updated"] += 1
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return stats


# ---------------------------------------------------------------------------
# تعديل بوت قائم بملف ZIP جديد (بدون مسح بياناته وبفحص كامل قبل التطبيق)
# ---------------------------------------------------------------------------
def merge_zip_into_bot(zip_path: Path, root: Path, current_main_rel: str, *,
                       max_files: int, max_uncompressed: int, find_main) -> dict:
    """
    يفك الـZIP في مجلد مؤقت، يفحص صياغة كل ملفات .py، ثم ينسخها فوق مجلد البوت.
    - لا يمس venv ولا bot.log.
    - لا يستبدل ملفات البيانات الموجودة (.db/.sqlite/.env)؛ يضيفها فقط إن لم تكن موجودة.
    - عند أي خطأ لا يتغير شيء من البوت.
    يرجع {"main_rel", "written", "kept_data", "removed": 0}.
    """
    import ast

    tmp_root = Path(tempfile.mkdtemp(prefix="botupd_"))
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if len(infos) > max_files:
                raise ValueError("عدد الملفات داخل الأرشيف كبير جداً")
            if sum(i.file_size for i in infos) > max_uncompressed:
                raise ValueError("حجم الملفات بعد فك الضغط كبير جداً")
            tmp_r = tmp_root.resolve()
            for info in infos:
                target = (tmp_root / info.filename).resolve()
                if target != tmp_r and tmp_r not in target.parents:
                    raise ValueError("الأرشيف يحتوي مسارات غير آمنة")
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise ValueError("الأرشيف يحتوي روابط رمزية غير مسموحة")
            zf.extractall(tmp_root)

        # إن كان كل شيء داخل مجلد واحد في الأرشيف نرفع مستواه
        entries = [p for p in tmp_root.iterdir() if p.name != "__MACOSX"]
        src_root = tmp_root
        if len(entries) == 1 and entries[0].is_dir():
            # مجلد غلاف واحد (شائع عند ضغط المشروع): نرفع مستواه، إلا إذا كان الملف الرئيسي الحالي داخله أصلاً
            first = Path(current_main_rel).parts[0] if Path(current_main_rel).parts else ""
            if not (len(Path(current_main_rel).parts) > 1 and first == entries[0].name):
                src_root = entries[0]

        # فحص الصياغة لكل ملفات بايثون قبل أي تغيير
        for py in src_root.rglob("*.py"):
            rel = py.relative_to(src_root)
            if any(part in EXCLUDE_DIRS for part in rel.parts):
                continue
            try:
                ast.parse(py.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError as exc:
                raise ValueError(f"الملف {rel.as_posix()} فيه خطأ برمجي في السطر {exc.lineno}: {exc.msg}")

        # تحديد الملف الرئيسي: نفضّل نفس المسار القديم إن وُجد في الأرشيف
        main_rel = current_main_rel
        if not (src_root / current_main_rel).is_file():
            found = find_main(src_root)
            if not found:
                raise ValueError("لم أجد أي ملف بايثون (.py) داخل الملف المضغوط")
            main_rel = found.relative_to(src_root).as_posix()

        written, kept = 0, []
        for p in sorted(src_root.rglob("*")):
            rel = p.relative_to(src_root)
            if p.is_dir() or any(part in EXCLUDE_DIRS for part in rel.parts) or p.name in EXCLUDE_FILES:
                continue
            dest = root / rel
            protected = dest.name.lower().endswith(PROTECTED_SUFFIXES) or dest.name in PROTECTED_NAMES
            if protected and dest.exists():
                kept.append(rel.as_posix())
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            written += 1
        return {"main_rel": main_rel, "written": written, "kept_data": kept}
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
