# -*- coding: utf-8 -*-
"""
نقطة التشغيل على Railway:
1) تطبيق تحديثات الكود المرفوعة من البوت بالأمر /update (محفوظة في DATA_DIR/host_code).
2) تشغيل سيرفر Telegram Bot API المحلي (اختياري) لرفع ملفات حتى 2GB من تيليجرام.
3) تشغيل main.py
"""
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(os.getenv("DATA_DIR", str(BASE))).resolve()
HOST_CODE = DATA / "host_code"
ORIG = BASE / ".orig_code"
TG_PORT = int(os.getenv("TG_API_PORT", "8081"))


def log(msg):
    print(f"[boot] {msg}", flush=True)


def overlay():
    if not HOST_CODE.is_dir():
        return
    n = 0
    for src in HOST_CODE.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(HOST_CODE)
        dst = BASE / rel
        orig = ORIG / rel
        if dst.exists() and not orig.exists():
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, orig)
        if dst.resolve() != src.resolve():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n += 1
    if n:
        log(f"تم تطبيق {n} ملف من تحديثات /update")


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def start_local_bot_api():
    api_id, api_hash = os.getenv("TG_API_ID", "").strip(), os.getenv("TG_API_HASH", "").strip()
    binary = shutil.which("telegram-bot-api")
    if not (api_id and api_hash):
        return
    if not binary:
        log("TG_API_ID مضبوط لكن telegram-bot-api غير مثبت — استخدم Dockerfile.bigfiles")
        return
    if not port_open(TG_PORT):
        work = DATA / "tgapi"
        work.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [binary, f"--api-id={api_id}", f"--api-hash={api_hash}", "--local",
             f"--dir={work}", "--temp-dir=/tmp/tgapi", f"--http-port={TG_PORT}", "--verbosity=1"],
            start_new_session=True,
        )
        for _ in range(60):
            if port_open(TG_PORT):
                break
            time.sleep(0.5)
    if not port_open(TG_PORT):
        log("❌ تعذر تشغيل سيرفر Bot API المحلي — سيستمر البوت على السيرفر السحابي")
        return
    # يجب تسجيل خروج البوت من سيرفر تيليجرام السحابي مرة واحدة قبل استخدام السيرفر المحلي
    marker = DATA / ".tg_cloud_logged_out"
    token = os.getenv("BOT_TOKEN", "").strip()
    if token and not marker.exists():
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/logOut", timeout=20).read()
            log("تم تسجيل الخروج من Bot API السحابي")
        except urllib.error.HTTPError as e:
            log(f"logOut: {e.code} (غالباً تم مسبقاً)")
        except Exception as e:
            log(f"logOut فشل: {e}")
            return
        marker.write_text("1")
    os.environ["TELEGRAM_API_SERVER"] = f"http://127.0.0.1:{TG_PORT}"
    log(f"📡 سيرفر Bot API المحلي يعمل على المنفذ {TG_PORT} (ملفات حتى 2GB)")


if __name__ == "__main__":
    try:
        overlay()
    except Exception as e:
        log(f"overlay error: {e}")
    try:
        start_local_bot_api()
    except Exception as e:
        log(f"bot api error: {e}")
    os.execv(sys.executable, [sys.executable, str(BASE / "main.py")])
