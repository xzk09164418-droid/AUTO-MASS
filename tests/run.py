"""从独立工作目录运行回归测试，不加载实机队列作为测试输入。"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    tests = Path(__file__).resolve().parent
    # Windows 要求先释放日志句柄，再清理临时目录。
    with tempfile.TemporaryDirectory() as directory:
        return subprocess.run(
            [
                sys.executable, "-I", "-B", "-X", "utf8", "-m", "unittest",
                "discover", "-s", str(tests), "-p", "test_*.py", "-v",
            ],
            cwd=directory,
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
