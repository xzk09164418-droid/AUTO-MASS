"""保留旧工具的命令行参数，统一使用隔离数据与有断言的自检。"""

import argparse
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES = {
    "array": "test_enhanced_rendering.TestNativeRendering.test_archive_array_and_queue",
    "preload": "test_enhanced_rendering.TestNativeRendering.test_preload_and_pointer_response",
    "stall": "test_enhanced_rendering.TestNativeRendering.test_first_click_while_loading",
    "save": "test_flow_desktop.TestDesktopWorkflow.test_two_rapid_saves_and_switching_pages_keep_the_last_value",
    "section": "test_qt_navigation.TestNavigation.test_tab_selection_and_cancel_removal",
    "chain": "test_qt_navigation.TestNavigation.test_wheel_keyboard_and_remembered_selection",
}


def main(script):
    key = Path(script).stem.removeprefix("selftest_")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    if key in ("section", "chain", "array"):
        parser.add_argument("out_dir", type=Path)
    if key == "chain":
        parser.add_argument(
            "section", nargs="?", type=int, choices=range(1, 11), default=2
        )
    elif key == "stall":
        parser.add_argument("delay", type=int, help="从打开窗口开始的毫秒数")
        parser.add_argument(
            "section", nargs="?", type=int, choices=range(10), default=1
        )
        parser.add_argument(
            "motion",
            nargs="?",
            choices=["reduced", "standard", "enhanced"],
            default="enhanced",
        )
    elif key == "preload":
        parser.add_argument("move", nargs="?", choices=["move"])
    args = parser.parse_args()
    if args.repo.resolve() != ROOT or not (ROOT / "tests/run.py").is_file():
        parser.error("请从包含 tests/run.py 的对应源码目录运行")
    options = vars(args)
    options.pop("repo")
    shots = options.pop("out_dir", None)
    if key == "chain":
        options["section"] -= 1
    runner = runpy.run_path(str(ROOT / "tests/run.py"))
    return runner["run_isolated"]([CASES[key]], shots=shots, options=options)
