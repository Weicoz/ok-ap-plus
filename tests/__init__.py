"""测试包：默认隔离 plus 日常执行台账，避免测试轮次污染真实 logs/okap_daily_runs.jsonl。"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

if not os.environ.get("OKAP_RUNS_LOG"):
    _ISOLATED_RUNS_DIR = Path(tempfile.mkdtemp(prefix="okap-daily-test-runs-"))
    os.environ["OKAP_RUNS_LOG"] = str(_ISOLATED_RUNS_DIR / "okap_daily_runs.jsonl")
    atexit.register(shutil.rmtree, _ISOLATED_RUNS_DIR, ignore_errors=True)
