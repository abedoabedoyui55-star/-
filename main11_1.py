# مشغّل توافق: إن كان أمر البدء في Railway ما زال "python main11_1.py" فسيشغّل main.py
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parent / "main.py"), run_name="__main__")
