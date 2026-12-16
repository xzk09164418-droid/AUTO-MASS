"""每组测试在单独的临时目录和进程运行，隔离 Qt、后端单例和日志句柄。"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SUITES = ("core", "backend", "qt", "flow", "enhanced")


def suite_for(stem: str) -> str:
    prefix = stem.split("_")[1]
    return prefix if prefix in SUITES else "core"


def run_worker(names: list[str]) -> int:
    if not names or Path.cwd() != Path(os.environ["AUTO_MASS_TEST_ROOT"]):
        raise RuntimeError("缺少隔离测试目录")
    sys.path[:0] = [str(TESTS), str(TESTS.parent), str(TESTS.parent / "qt")]
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() and result.testsRun else 1


def run_isolated(names: list[str], *, shots=None, options=None) -> int:
    with tempfile.TemporaryDirectory(prefix="mass-tests-") as directory:
        instance = Path(directory) / "instance"
        instance.mkdir()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("AUTO_MAS_", "AUTO_MASS_"))
        }
        env.update(
            AUTO_MASS_TEST_ROOT=str(instance),
            AUTO_MASS_TEST_OPTIONS=json.dumps(options or {}),
            QT_QPA_PLATFORM="offscreen",
            QT_QUICK_BACKEND="software",
            QML_DISABLE_DISK_CACHE="1",
            TEMP=directory,
            TMP=directory,
            LOCALAPPDATA=str(instance),
            APPDATA=str(instance),
        )
        if shots:
            folder = Path(shots).resolve()
            folder.mkdir(exist_ok=True, parents=True)
            env["AUTO_MASS_TEST_SHOTS"] = str(folder)
        if any(name.startswith("test_enhanced_") for name in names):
            # Qt 软件离屏不会画出 3D 模型。此组在屏幕外使用 Windows 的原生渲染器。
            env.update(
                QT_QPA_PLATFORM="windows",
                QT_QUICK_BACKEND="rhi",
                QSG_RHI_BACKEND="d3d11",
            )
        # 先结束测试进程再回收临时目录，确保 Windows 日志句柄已经关闭。
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    "-X",
                    "faulthandler",
                    __file__,
                    "--worker",
                    *names,
                ],
                cwd=instance,
                env=env,
                timeout=240,
                check=False,
            )
            if result.returncode:
                print(
                    f"测试进程退出码 0x{result.returncode & 0xFFFFFFFF:08x}",
                    file=sys.stderr,
                )
            return result.returncode
        except subprocess.TimeoutExpired:
            print(f"超时：{', '.join(names)}", file=sys.stderr)
            return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suite", choices=SUITES, action="append", help="仅运行指定组，可重复"
    )
    parser.add_argument(
        "--repeat", type=int, default=1, help="每轮重新创建独立的数据目录"
    )
    parser.add_argument("--shots", type=Path, help="可选的测试截图输出目录")
    parser.add_argument("--worker", nargs="+", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return run_worker(args.worker)
    if args.repeat < 1:
        parser.error("--repeat 不能小于 1")
    sources = sorted(p.stem for p in TESTS.glob("test_*.py"))
    failed = []
    for number in range(1, args.repeat + 1):
        for key in dict.fromkeys(args.suite or SUITES):
            names = [name for name in sources if suite_for(name) == key]
            if not names:
                parser.error(f"找不到 {key} 测试")
            print(f"[{number}/{args.repeat}] {key}", flush=True)
            if run_isolated(names, shots=args.shots):
                failed.append(key)
    if failed:
        print("未通过的测试组", ", ".join(failed), file=sys.stderr)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
