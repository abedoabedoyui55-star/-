from __future__ import annotations
import ast, csv, gzip, hashlib, io, json, logging, os, re, shutil, sqlite3, tarfile, tempfile, time, zipfile
from pathlib import Path
from typing import Optional

log = logging.getLogger("persistence")
EXCLUDE_DIRS = {"venv", "__pycache__", "site-packages", ".git", "node_modules", "__MACOSX"}
EXCLUDE_FILES = {"bot.log", ".requirements_installed", "requirements.safe.txt"}
PROTECTED_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm")
PROTECTED_NAMES = {".env"}
DB_BLOB, BOT_PREFIX, MARKER_NAME = "database.db.gz", "bot_", ".mongo_sync.json"

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

class MongoStore:
    def __init__(self, uri: str, db_name: str = "hosting_bot"):
        import certifi, gridfs
        from pymongo import MongoClient
        opts = {"serverSelectionTimeoutMS": 15000, "connectTimeoutMS": 15000}
        if uri.startswith("mongodb+srv://") or "tls=true" in uri.lower() or "ssl=true" in uri.lower():
            opts["tlsCAFile"] = certifi.where()
        self.client = MongoClient(uri, **opts)
        self.client.admin.command("ping")
        self.db = self.client[db_name]
        self.bucket = gridfs.GridFSBucket(self.db, bucket_name="backups")
    def _versions(self, name):
        return list(self.bucket.find({"filename": name}).sort("uploadDate", -1))
    def put(self, name, data: bytes, sha: str):
        self.bucket.upload_from_stream(name, data, metadata={"sha": sha, "ts": time.time()})
        for old in self._versions(name)[1:]:
            self.bucket.delete(old._id)
    def meta(self, name) -> Optional[str]:
        v = self._versions(name)
        return (v[0].metadata or {}).get("sha") if v else None
    def get(self, name) -> Optional[bytes]:
        v = self._versions(name)
        return self.bucket.open_download_stream(v[0]._id).read() if v else None
    def names(self, prefix=""):
        rx = "^" + re.escape(prefix)
        return sorted({f.filename for f in self.bucket.find({"filename":{"$regex":rx}})})
    def delete(self, name):
        for v in self._versions(name):
            self.bucket.delete(v._id)

def snapshot_db(db_path: Path) -> bytes:
    fd, tmp = tempfile.mkstemp(suffix=".db"); os.close(fd)
    try:
        src = sqlite3.connect(str(db_path), timeout=30); dst = sqlite3.connect(tmp)
        try: src.backup(dst)
        finally: dst.close(); src.close()
        raw = Path(tmp).read_bytes()
    finally: Path(tmp).unlink(missing_ok=True)
    return gzip.compress(raw, compresslevel=6, mtime=0)

def restore_db(blob: bytes, db_path: Path):
    raw = gzip.decompress(blob)
    if not raw.startswith(b"SQLite format 3"): raise ValueError("نسخة SQLite غير صالحة")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".restoring"); tmp.write_bytes(raw)
    con = sqlite3.connect(str(tmp))
    try: con.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally: con.close()
    for ext in ("-wal","-shm"): Path(str(db_path)+ext).unlink(missing_ok=True)
    os.replace(tmp, db_path)

def _marker(base):
    try: return json.loads((base/MARKER_NAME).read_text(encoding="utf-8"))
    except Exception: return {}
def _write_marker(base, **kw):
    m=_marker(base); m.update(kw)
    try: (base/MARKER_NAME).write_text(json.dumps(m),encoding="utf-8")
    except OSError: pass

def pack_folder(folder: Path) -> bytes:
    buf=io.BytesIO()
    with tarfile.open(fileobj=buf,mode="w") as tar:
        for p in sorted(folder.rglob("*")):
            rel=p.relative_to(folder)
            if any(x in EXCLUDE_DIRS for x in rel.parts) or p.name in EXCLUDE_FILES or p.is_symlink(): continue
            tar.add(str(p),arcname=rel.as_posix(),recursive=False)
    return gzip.compress(buf.getvalue(),compresslevel=6,mtime=0)

def unpack_folder(blob: bytes,dest: Path):
    dest.mkdir(parents=True,exist_ok=True); root=dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(blob)),mode="r:") as tar:
        for m in tar.getmembers():
            target=(dest/m.name).resolve()
            if target!=root and root not in target.parents: raise ValueError("مسار غير آمن")
            if m.isfile():
                target.parent.mkdir(parents=True,exist_ok=True)
                src=tar.extractfile(m)
                if src:
                    with src,open(target,"wb") as out: shutil.copyfileobj(src,out)
            elif m.isdir(): target.mkdir(parents=True,exist_ok=True)

def _uploads_rel(path_str, uploads_name):
    if not path_str: return None
    parts=re.split(r"[\\/]+",str(path_str))
    for i in range(len(parts)-1,-1,-1):
        if parts[i]==uploads_name and i+1<len(parts): return tuple(x for x in parts[i+1:] if x)
    return None

def referenced_folders(db_path: Path, uploads_name: str):
    out=set()
    if not db_path.exists(): return out
    con=sqlite3.connect(str(db_path),timeout=30)
    try:
        for (fp,) in con.execute("SELECT file_path FROM bots WHERE file_path IS NOT NULL"):
            rel=_uploads_rel(fp,uploads_name)
            if rel: out.add(rel[0])
    except sqlite3.Error: pass
    finally: con.close()
    return out

def rebase_bot_paths(db_path: Path, uploads_dir: Path):
    if not db_path.exists(): return 0
    con=sqlite3.connect(str(db_path),timeout=30); changed=0
    try:
        for bot_id,fp in con.execute("SELECT id,file_path FROM bots WHERE file_path IS NOT NULL").fetchall():
            rel=_uploads_rel(fp,uploads_dir.name)
            if rel:
                new=str(uploads_dir.joinpath(*rel))
                if new!=fp: con.execute("UPDATE bots SET file_path=? WHERE id=?",(new,bot_id)); changed+=1
        con.commit()
    except sqlite3.Error as e: log.warning("rebase paths: %s",e)
    finally: con.close()
    return changed

def sync_down(store,base_dir: Path,db_path: Path,uploads_dir: Path):
    report={"db":"kept","bots_restored":0,"bots_failed":0}; uploads_dir.mkdir(parents=True,exist_ok=True)
    remote=store.meta(DB_BLOB); local=db_path.exists() and db_path.stat().st_size>0
    if remote is None: report["db"]="nothing_remote"
    elif not local:
        restore_db(store.get(DB_BLOB),db_path); _write_marker(base_dir,db_sha=remote); report["db"]="restored"
    elif _marker(base_dir).get("db_sha")==remote: report["db"]="kept_local"
    else:
        side=db_path.with_name(f"{db_path.stem}.local-{int(time.time())}.db")
        shutil.copy2(db_path,side); restore_db(store.get(DB_BLOB),db_path)
        _write_marker(base_dir,db_sha=remote); report["db"]=f"remote_wins(local_kept={side.name})"
    rebase_bot_paths(db_path,uploads_dir)
    for name in sorted(referenced_folders(db_path,uploads_dir.name)):
        dest=uploads_dir/name
        if dest.exists(): continue
        blob=store.get(f"{BOT_PREFIX}{name}.tar.gz")
        if blob is None: continue
        try: unpack_folder(blob,dest); report["bots_restored"]+=1
        except Exception as e:
            shutil.rmtree(dest,ignore_errors=True); report["bots_failed"]+=1; log.exception("restore bot %s failed",name)
    return report

def sync_up(store,base_dir: Path,db_path: Path,uploads_dir: Path):
    report={"db":"unchanged","bots_uploaded":0,"bots_pruned":0}
    if db_path.exists() and db_path.stat().st_size:
        blob=snapshot_db(db_path); sha=_sha(blob)
        if sha!=store.meta(DB_BLOB): store.put(DB_BLOB,blob,sha); report["db"]="uploaded"
        _write_marker(base_dir,db_sha=sha)
    referenced=referenced_folders(db_path,uploads_dir.name)
    present={p.name for p in uploads_dir.iterdir() if p.is_dir()} if uploads_dir.exists() else set()
    for name in sorted(present):
        blob=pack_folder(uploads_dir/name); sha=_sha(blob); key=f"{BOT_PREFIX}{name}.tar.gz"
        if sha!=store.meta(key): store.put(key,blob,sha); report["bots_uploaded"]+=1
    for key in store.names(BOT_PREFIX):
        name=key[len(BOT_PREFIX):-len(".tar.gz")]
        if name not in referenced and name not in present: store.delete(key); report["bots_pruned"]+=1
    return report

ALIASES={"user_id":"user_id","id":"user_id","uid":"user_id","userid":"user_id","telegram_id":"user_id",
"points":"points","point":"points","balance":"points","coins":"points","username":"username","user_name":"username",
"vip":"vip","referred_by":"referred_by","last_daily":"last_daily","joined_at":"joined_at","is_banned":"is_banned","banned":"is_banned"}
def _norm_key(k): return re.sub(r"[^a-z0-9_]","",str(k).strip().lower().replace(" ","_"))
def _clean_row(raw):
    row={}
    for k,v in raw.items():
        key=ALIASES.get(_norm_key(k))
        if key and v is not None and str(v).strip()!="": row[key]=v
    try: row["user_id"]=int(str(row["user_id"]).strip())
    except (KeyError,ValueError): return None
    if row["user_id"]<=0: return None
    for k in ("points","vip","referred_by","is_banned"):
        if k in row:
            try: row[k]=int(float(str(row[k]).strip()))
            except ValueError: row.pop(k)
    if "points" in row: row["points"]=max(0,row["points"])
    row["username"]=str(row.get("username","")).lstrip("@")
    return row

def parse_users_file(data: bytes,filename: str):
    name=(filename or "").lower(); rows=[]
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                if not info.is_dir() and info.file_size<=50*1024*1024 and info.filename.lower().endswith((".csv",".txt",".json",".db",".sqlite",".sqlite3")):
                    rows.extend(parse_users_file(z.read(info),info.filename))
        return rows
    if name.endswith((".db",".sqlite",".sqlite3")) or data.startswith(b"SQLite format 3"):
        fd,tmp=tempfile.mkstemp(suffix=".db"); os.close(fd)
        try:
            Path(tmp).write_bytes(data); con=sqlite3.connect(f"file:{tmp}?mode=ro",uri=True); con.row_factory=sqlite3.Row
            try:
                for r in con.execute("SELECT * FROM users"):
                    c=_clean_row(dict(r))
                    if c: rows.append(c)
            finally: con.close()
        finally: Path(tmp).unlink(missing_ok=True)
        return rows
    txt=data.decode("utf-8-sig",errors="replace")
    if name.endswith(".json") or txt.lstrip().startswith(("[","{")):
        obj=json.loads(txt)
        if isinstance(obj,dict):
            obj=obj["users"] if isinstance(obj.get("users"),list) else [{"user_id":k,"points":v} for k,v in obj.items()]
        for item in obj:
            c=_clean_row(item if isinstance(item,dict) else {"user_id":item})
            if c: rows.append(c)
        return rows
    lines=[x for x in txt.splitlines() if x.strip()]
    if not lines: return rows
    first=re.split(r"[,;\t ]+",lines[0].strip())
    if any(ALIASES.get(_norm_key(x)) for x in first):
        sample="\n".join(lines); delim=";" if sample.count(";")>sample.count(",") else ("\t" if sample.count("\t")>sample.count(",") else ",")
        for raw in csv.DictReader(io.StringIO(sample),delimiter=delim):
            c=_clean_row(raw)
            if c: rows.append(c)
    else:
        for line in lines:
            parts=[x.strip() for x in re.split(r"[,;\t ]+",line.strip()) if x.strip()]
            raw={"user_id":parts[0]}
            if len(parts)>1: raw["points"]=parts[1]
            c=_clean_row(raw)
            if c: rows.append(c)
    return rows

def import_users(db_path: Path,data: bytes,filename: str,mode: str="skip"):
    mode=mode if mode in ("skip","update","add") else "skip"
    rows=parse_users_file(data,filename); uniq={r["user_id"]:r for r in rows}
    stats={"read":len(rows),"unique":len(uniq),"added":0,"updated":0,"skipped":0,"mode":mode}
    now=time.strftime("%Y-%m-%dT%H:%M:%S",time.gmtime()); con=sqlite3.connect(str(db_path),timeout=30)
    try:
        con.execute("BEGIN IMMEDIATE")
        for uid,r in uniq.items():
            exists=con.execute("SELECT points FROM users WHERE user_id=?",(uid,)).fetchone()
            if exists is None:
                con.execute("INSERT INTO users(user_id,username,points,vip,referred_by,last_daily,joined_at,is_banned) VALUES(?,?,?,?,?,?,?,?)",
                    (uid,r.get("username",""),r.get("points",0),r.get("vip",0),r.get("referred_by"),r.get("last_daily"),r.get("joined_at") or now,r.get("is_banned",0)))
                stats["added"]+=1
            elif mode=="skip" or "points" not in r: stats["skipped"]+=1
            elif mode=="update":
                con.execute("UPDATE users SET points=? WHERE user_id=?",(r["points"],uid)); stats["updated"]+=1
            else:
                con.execute("UPDATE users SET points=points+? WHERE user_id=?",(r["points"],uid)); stats["updated"]+=1
        con.commit()
    except Exception: con.rollback(); raise
    finally: con.close()
    return stats

def merge_zip_into_bot(zip_path: Path,root: Path,current_main_rel: str,*,max_files: int,max_uncompressed: int,find_main):
    tmp=Path(tempfile.mkdtemp(prefix="botupd_"))
    try:
        with zipfile.ZipFile(zip_path) as z:
            infos=z.infolist()
            if len(infos)>max_files or sum(x.file_size for x in infos)>max_uncompressed: raise ValueError("الأرشيف أكبر من الحد المسموح")
            tr=tmp.resolve()
            for info in infos:
                target=(tmp/info.filename).resolve()
                if target!=tr and tr not in target.parents: raise ValueError("مسار غير آمن داخل ZIP")
                if ((info.external_attr>>16)&0o170000)==0o120000: raise ValueError("روابط رمزية غير مسموحة")
            z.extractall(tmp)
        entries=[x for x in tmp.iterdir() if x.name!="__MACOSX"]; src=tmp
        if len(entries)==1 and entries[0].is_dir():
            first=Path(current_main_rel).parts[0] if Path(current_main_rel).parts else ""
            if not (len(Path(current_main_rel).parts)>1 and first==entries[0].name): src=entries[0]
        for py in src.rglob("*.py"):
            rel=py.relative_to(src)
            if any(x in EXCLUDE_DIRS for x in rel.parts): continue
            try: ast.parse(py.read_text(encoding="utf-8",errors="replace"))
            except SyntaxError as e: raise ValueError(f"خطأ صياغة في {rel.as_posix()}، السطر {e.lineno}")
        main=current_main_rel
        if not (src/current_main_rel).is_file():
            found=find_main(src)
            if not found: raise ValueError("لم يتم العثور على ملف Python")
            main=found.relative_to(src).as_posix()
        written,kept=0,[]
        for p in sorted(src.rglob("*")):
            rel=p.relative_to(src)
            if p.is_dir() or any(x in EXCLUDE_DIRS for x in rel.parts) or p.name in EXCLUDE_FILES: continue
            dest=root/rel; protected=dest.name.lower().endswith(PROTECTED_SUFFIXES) or dest.name in PROTECTED_NAMES
            if protected and dest.exists(): kept.append(rel.as_posix()); continue
            dest.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(p,dest); written+=1
        return {"main_rel":main,"written":written,"kept_data":kept,"removed":0}
    finally: shutil.rmtree(tmp,ignore_errors=True)
