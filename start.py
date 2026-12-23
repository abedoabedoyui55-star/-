import os
import re
import runpy
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

try:
    from dotenv import load_dotenv
    load_dotenv()
    load_dotenv(BASE / "config.env")
except ImportError:
    pass

import web_panel

_orig_link = web_panel.make_login_link


def _public_link(uid):
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN") or "worker-production-6ae2fdb5.up.railway.app"
    return re.sub(r"^http://(localhost|127\.0\.0\.1|0\.0\.0\.0)(:\d+)?", f"https://{domain}", _orig_link(uid))


web_panel.make_login_link = _public_link

runpy.run_path(str(BASE / "main.py"), run_name="__main__")
