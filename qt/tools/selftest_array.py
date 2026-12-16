"""从源码目录运行隔离自检，原命令参数见 --help。"""

import runpy
from pathlib import Path

if __name__ == "__main__":
    entry = runpy.run_path(str(Path(__file__).with_name("_selftest.py")))
    raise SystemExit(entry["main"](__file__))
