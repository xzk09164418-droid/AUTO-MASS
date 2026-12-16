"""在本机新构建的 ZIP 上核验便携包，解压到临时目录后再执行包内程序。"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PureWindowsPath

import psutil


def unpack(archive: Path, destination: Path) -> Path:
    with zipfile.ZipFile(archive) as source:
        seen = set()
        for entry in source.infolist():
            name = PureWindowsPath(entry.filename)
            if name.drive or name.root or ".." in name.parts or ":" in entry.filename:
                raise ValueError("压缩包路径异常")
            if not name.name or entry.is_dir():
                continue
            if name in seen:
                raise ValueError(f"文件重复 {name}")
            seen.add(name)
            out = (destination / name).resolve()
            if not out.is_relative_to(destination):
                raise ValueError("压缩包路径越界")
            out.parent.mkdir(exist_ok=True, parents=True)
            with source.open(entry) as src, out.open("xb") as target:
                shutil.copyfileobj(src, target)
            stamp = time.mktime((*entry.date_time, 0, 0, -1))
            os.utime(out, (stamp, stamp))
    folders = list(destination.iterdir())
    if len(folders) != 1 or not folders[0].is_dir():
        raise ValueError("应只有一个便携包目录")
    return folders[0]


def verify_layout(root: Path, revision: str, tag: str) -> None:
    for path in (
        ".git",
        ".env",
        "config",
        "data",
        "debug",
        "history",
        "tests",
        "qt/tools",
        "dist",
        "validation",
        "migration",
        "private-migration",
        "runtime",
    ):
        if (root / path).exists():
            raise ValueError(f"不应携带 {path}")
    for path in (
        "AUTO-MAS.exe",
        "python/python.exe",
        "python/pythonw.exe",
        "python/mass-startup-cpython-312.zip",
        "qt/qml/Main.qml",
        "main.py",
        "res/ChildSessionHost/AutoMas.ChildSessionHost.exe",
        "res/BackendAgent/AutoMas.BackendAgent.exe",
        "LICENSE",
        "START-HERE.txt",
    ):
        if not (root / path).is_file():
            raise ValueError(f"缺少 {path}")
    manifest = json.loads((root / "PACKAGE-MANIFEST.json").read_bytes())
    if manifest["userConfigurationIncluded"] or manifest["sourceIncludesLocalChanges"]:
        raise ValueError("发行包包含本地改动或用户配置")
    if manifest["sourceCommit"] != revision or manifest.get("releaseTag") != tag:
        raise ValueError("发行包与待发布的提交或标签不一致")
    if not {"qrcode", "pyside6-essentials", "fastapi"} <= set(manifest["packages"]):
        raise ValueError("缺少界面或后端依赖")
    with zipfile.ZipFile(root / "python/mass-startup-cpython-312.zip") as cache:
        if cache.testzip() or not any(
            n.startswith("app/task/general/") for n in cache.namelist()
        ):
            raise ValueError("启动缓存不完整")


def package_checks(image: Path) -> None:
    import base64

    root = Path.cwd()
    if (
        root != Path(os.environ["AUTO_MASS_TEST_ROOT"])
        or sys.executable.lower() != str(root / "python/python.exe").lower()
    ):
        raise RuntimeError("验证进程必须使用解压副本的 Python")
    sys.path[:0] = [str(root), str(root / "qt"), str(Path(__file__).resolve().parent)]
    from automas_qt.desktop_tools import DesktopTools
    from PySide6.QtGui import QImage
    from runtime_fixture import add_script, local_api, submit

    capture = QImage(str(image))
    if capture.isNull() or capture.width() < 800 or capture.height() < 400:
        raise RuntimeError("便携启动器未绘制可读取的窗口")
    icon = DesktopTools().qrImage("https://example.invalid/portable")
    if (
        not icon
        or QImage.fromData(base64.b64decode(icon.split(",", 1)[1]), "PNG").isNull()
    ):
        raise RuntimeError("无法生成登录二维码")
    with local_api() as api:
        sid = add_script(api, "便携包测试")
        result = submit(api, "scripts/get")["data"][sid]
        if result["Info"]["Name"] != "便携包测试":
            raise RuntimeError("后端配置回读失败")
        if not Path(sys.modules["main"].__file__).samefile(root / "main.py"):
            raise RuntimeError("后端没有从解压副本加载")


def running(root):
    for proc in psutil.process_iter(["exe"]):
        if proc.info["exe"] and Path(proc.info["exe"]).is_relative_to(root):
            return True
    return False


def verify(archive: Path, tag: str, revision: str) -> None:
    expected = (
        Path(str(archive) + ".sha256")
        .read_text(encoding="utf-8-sig")
        .split()[0]
        .lower()
    )
    with archive.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != expected:
            raise ValueError("ZIP 校验失败")
    with tempfile.TemporaryDirectory(prefix="MASS 验证 ", dir=archive.parent) as tmp:
        folder = Path(tmp)
        root = unpack(archive, folder)
        verify_layout(root, revision, tag)
        image = folder / "preview.png"
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("AUTO_MAS_", "AUTO_MASS_", "PYTHON", "QT_"))
        }
        system = Path(env["WINDIR"])
        env.update(
            PATH=os.pathsep.join(map(str, [system / "System32", system])),
            TEMP=tmp,
            TMP=tmp,
            LOCALAPPDATA=tmp,
            APPDATA=tmp,
            QT_QPA_PLATFORM="offscreen",
            QT_QPA_FONTDIR=str(system / "Fonts"),
            QT_QUICK_BACKEND="software",
            QML_DISABLE_DISK_CACHE="1",
            AUTO_MASS_TEST_ROOT=str(root),
        )
        start = time.perf_counter()
        subprocess.run(
            [
                root / "AUTO-MAS.exe",
                "--no-backend",
                "--skip-boot",
                "--motion",
                "reduced",
                "--size",
                "1280x720",
                "--section",
                "2",
                "--capture",
                image,
                "--after",
                "1700",
            ],
            cwd=root,
            env=env,
            check=True,
            timeout=20,
        )
        while not image.is_file() or running(root):
            if time.perf_counter() - start > 30:
                raise TimeoutError("未能在预览后自动退出")
            time.sleep(0.1)
        subprocess.run(
            [
                root / "python/python.exe",
                "-I",
                "-B",
                "-X",
                "utf8",
                __file__,
                "--worker",
                image,
            ],
            cwd=root,
            env=env,
            check=True,
            timeout=45,
        )
        print(
            f"便携包 {tag} 通过校验，提交 {revision[:12]}，已验证启动器、二维码和配置读写"
        )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        package_checks(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("archive", type=Path)
        parser.add_argument("--tag", required=True)
        args = parser.parse_args()
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            text=True,
            cwd=Path(__file__).resolve().parents[1],
        ).strip()
        verify(args.archive.resolve(), args.tag, head)
