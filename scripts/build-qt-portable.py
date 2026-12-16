"""Build a clean Qt portable directory from tracked source and installed dependencies.

Run with the validated Python 3.12 build environment. Never copies user data.
"""

import argparse
import importlib.metadata as metadata
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from importlib.util import cache_from_source
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def startup_modules(target: Path) -> list[Path]:
    """列出启动模块，排除配置和运行数据。"""
    library = target / "python/Lib"
    site = library / "site-packages"
    # 限定启动链路用到的包，避免打包 pip、编辑器、示例等可选工具的缓存。
    standard = (
        "asyncio collections concurrent ctypes email encodings html http importlib "
        "json logging multiprocessing re sqlite3 tomllib urllib zipfile zoneinfo"
    )
    dependencies = (
        "aiofiles annotated_types anyio click colorama fastapi h11 httpx idna json5 "
        "jinja2 loguru markupsafe packaging PIL plyer psutil pydantic pydantic_core python_multipart "
        "rich shiboken6 starlette tomli_w truststore typing_inspection uvicorn "
        "websockets win32/lib win32_setctime yaml zstandard"
    )
    roots = [target / "app", target / "qt/automas_qt"]
    roots.extend(library / name for name in standard.split())
    roots.extend(site / name for name in dependencies.split())
    modules = [target / "main.py", target / "qt/main.py"]
    for directory in (library, site, site / "PySide6", site / "pygments"):
        modules.extend(directory.glob("*.py"))
    # httpx 的命令行入口会经 rich.syntax 导入 Pygments 的索引和过滤器。
    # 新登录的分身逐个读这几个文件很慢，无需编译全部语言和主题。
    for subpackage in ("lexers", "styles", "filters"):
        for name in ("__init__.py", "_mapping.py"):
            source = site / "pygments" / subpackage / name
            if source.is_file():
                modules.append(source)
    for directory in roots:
        modules.extend(directory.rglob("*.py"))
    return modules


def compile_startup_modules(target: Path, *, bundle_only: bool = False) -> int:
    """打包时生成常规 pyc 和分身缓存；就地刷新时只替换分身缓存。"""
    modules = startup_modules(target)
    count = 0
    # 分身登录后逐文件读取容易被磁盘争用拖慢。缓存包只含本次生成的
    # 后端字节码，不包含用户配置、运行记录或构建环境已有的缓存。
    bundle = target / "python" / f"mass-startup-{sys.implementation.cache_tag}.zip"
    with tempfile.TemporaryDirectory(dir=bundle.parent) as temp:
        output = Path(temp) / bundle.name
        with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_STORED) as archive:
            for source in modules:
                relative = source.relative_to(target)
                include = relative.parts[0] in {"app", "python"}
                if bundle_only and not include:
                    continue
                if not bundle_only:
                    # ZIP 的本地时间精度为两秒，只对齐打包副本。
                    modified = int(source.stat().st_mtime) & ~1
                    os.utime(source, (modified, modified))
                compiled = py_compile.compile(
                    str(source),
                    # Windows 上刚归档的文件可能仍被占用，避免反复替换同一文件。
                    cfile=str(Path(temp) / f"{count}.pyc") if bundle_only else None,
                    dfile=relative.as_posix(),
                    doraise=True,
                    optimize=0,
                    invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
                )
                if include:
                    member = cache_from_source(str(relative), optimization="")
                    archive.write(compiled, Path(member).as_posix())
                count += 1
        os.replace(output, bundle)
    return count


def build_native_launcher(root: Path, output: Path) -> None:
    """在现有的 x64 MSVC 构建环境中生成静态链接的 Windows 启动器。"""
    compiler = shutil.which("cl.exe")
    resources = shutil.which("rc.exe")
    if not compiler or not resources:
        raise RuntimeError("请使用已安装 MSVC 和 Windows SDK 的 x64 本机工具命令提示符")
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        shutil.copyfile(root / "res/icons/AUTO-MAS.ico", temp / "AUTO-MAS.ico")
        (temp / "launcher.rc").write_text('1 ICON "AUTO-MAS.ico"\n', encoding="ascii")
        subprocess.run([resources, "/nologo", "launcher.rc"], cwd=temp, check=True)
        subprocess.run(
            [
                compiler, "/nologo", "/W4", "/O2", "/GR-", "/MT", "/EHsc",
                "/utf-8", "/std:c++17", "/DUNICODE", "/D_UNICODE", f"/Fe:{output}",
                str(root / "res/Launcher/AutoMassQtLauncher.cpp"),
                "launcher.res", "user32.lib", "bcrypt.lib",
                "/link", "/SUBSYSTEM:WINDOWS", "/MACHINE:X64", "/Brepro",
            ],
            cwd=temp,
            check=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-runtime", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--release-tag", help="写入便携包清单的发行标签，不修改源码版本"
    )
    parser.add_argument(
        "--native-launcher",
        action="store_true",
        help="使用本机 x64 MSVC 和 Windows SDK 构建原生 Qt 启动器",
    )
    parser.add_argument(
        "--refresh-startup-cache",
        action="store_true",
        help="使用本目录的 Python 从本地源码重建分身启动缓存",
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.release_tag and not re.fullmatch(
        r"v\d+\.\d+\.\d+(?:-beta\.\d+)?", args.release_tag
    ):
        parser.error("发行标签必须为 vX.Y.Z 或 vX.Y.Z-beta.N")
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("Use the Python 3.12 build environment")
    if args.refresh_startup_cache:
        if (
            args.output
            or args.python_runtime
            or args.native_launcher
            or args.release_tag
            or Path(sys.base_prefix) != root / "python"
        ):
            parser.error(
                "请单独使用 .\\python\\python.exe 运行 --refresh-startup-cache"
            )
        print(compile_startup_modules(root, bundle_only=True))
        return
    if not args.python_runtime or not args.output:
        parser.error("构建便携包需要 --python-runtime 和 --output")
    target = args.output.resolve()
    if target.exists():
        raise RuntimeError("Output must be a new directory")
    runtime = args.python_runtime.resolve()
    tracked = (
        subprocess.check_output(["git", "-C", str(root), "ls-files", "-z"])
        .decode()
        .split("\0")
    )
    source_roots = {"app", "res", "qt", "scripts", "licenses"}
    source_files = {
        "main.py",
        "child_session_wrapper.py",
        "remote_script_controller.py",
        "LICENSE",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "README-UPSTREAM.md",
        "README-RELEASE.md",
        "THIRD-PARTY-NOTICES.md",
        "RELEASE-NOTES.md",
        "docs/QT-PORTABLE.md",
        "docs/external-control.md",
        "docs/testing/exit.md",
        "docs/testing/startup.md",
        "docs/testing/e2e.md",
    }
    target.mkdir(parents=True)
    for name in tracked:
        if not name:
            continue
        rel = Path(name)
        if rel.parts[0] not in source_roots and name not in source_files:
            continue
        if rel.parts[:2] == ("qt", "tools"):
            continue
        if rel.name == "AGENTS.md" or any(
            p in {"__pycache__", ".agents", "tests", "test"} for p in rel.parts
        ):
            continue
        if rel.suffix.lower() in {".exe", ".pyc", ".pyo"}:
            continue
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    shutil.copytree(
        runtime,
        target / "python",
        ignore=shutil.ignore_patterns(
            "site-packages", "__pycache__", "*.pyc", "*.pyo", "mass-startup-*.zip"
        ),
    )
    packages = {
        canonicalize_name(d.metadata["Name"]): d for d in metadata.distributions()
    }
    requirements = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["dependencies"]
    # 同步 Qt 实际使用的依赖，例如登录二维码。只从本机构建环境的清单取文件。
    qt_requirements = (
        (root / "qt/requirements.txt").read_text(encoding="utf-8").splitlines()
    )
    pending = list(requirements) + ["pip"]
    pending.extend(
        line.strip()
        for line in qt_requirements
        if line.strip() and not line.lstrip().startswith("#")
    )
    seen = {}
    while pending:
        req = Requirement(pending.pop())
        if req.marker and not req.marker.evaluate():
            continue
        name = canonicalize_name(req.name)
        dist = packages[name]
        if req.specifier and dist.version not in req.specifier:
            raise RuntimeError(f"Dependency version mismatch: {req.name}")
        extras = set(req.extras) | {""}
        if name in seen and extras <= seen[name]:
            continue
        seen.setdefault(name, set()).update(extras)
        for child in dist.requires or []:
            dependency = Requirement(child)
            if dependency.marker is None or any(
                dependency.marker.evaluate({"extra": e}) for e in seen[name]
            ):
                dependency.marker = None
                pending.append(str(dependency))
    for name in sorted(seen):
        dist = packages[name]
        base = Path(dist.locate_file("")).resolve()
        for rel in dist.files or []:
            source = Path(dist.locate_file(rel)).resolve()
            if not source.is_relative_to(base) or not source.is_file():
                continue
            relative = source.relative_to(base)
            if relative.parts[:2] in (
                ("Crypto", "SelfTest"),
                ("Cryptodome", "SelfTest"),
            ):
                continue
            if (
                "__pycache__" in source.parts
                or source.suffix in {".pyc", ".pyo"}
                or source.name == "direct_url.json"
            ):
                continue
            dest = target / "python/Lib/site-packages" / source.relative_to(base)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    common = [
        str(csc),
        "/nologo",
        "/codepage:65001",
        "/target:winexe",
        "/platform:x64",
        "/optimize+",
        "/r:System.dll",
        "/r:System.Core.dll",
        "/r:System.Drawing.dll",
        "/r:System.Windows.Forms.dll",
    ]
    jobs = [
        (
            "AUTO-MAS.exe",
            [root / "res/Launcher/AutoMassQtLauncher.cs"],
            [f"/win32icon:{root / 'res/icons/AUTO-MAS.ico'}"],
        ),
        (
            "res/ChildSessionHost/AutoMas.ChildSessionHost.exe",
            sorted((root / "res/ChildSessionHost").glob("*.cs")),
            [
                "/r:Microsoft.CSharp.dll",
                f"/win32icon:{root / 'res/icons/AUTO-MAS.ico'}",
                f"/win32manifest:{root / 'res/ChildSessionHost/app.manifest'}",
            ],
        ),
        (
            "res/QueueControlToast/QueueControlToast.exe",
            [root / "res/QueueControlToast/Program.cs"],
            ["/r:System.Web.Extensions.dll"],
        ),
        (
            "res/BackendAgent/AutoMas.BackendAgent.exe",
            [root / "res/BackendAgent/Program.cs"],
            ["/r:System.Web.Extensions.dll"],
        ),
    ]
    for output, sources, options in jobs:
        if output == "AUTO-MAS.exe" and args.native_launcher:
            build_native_launcher(root, target / output)
            continue
        subprocess.run(
            common + options + [f"/out:{target / output}"] + [str(p) for p in sources],
            check=True,
        )
    changes = subprocess.run(
        ["git", "-C", str(root), "diff", "--quiet", "HEAD", "--", *sorted(source_roots | source_files)]
    )
    if changes.returncode not in (0, 1):
        raise RuntimeError("Unable to check local source changes")
    manifest = {
        "startupBytecodeFiles": compile_startup_modules(target),
        "launcher": "native-x64" if args.native_launcher else "dotnet-framework",
        "sourceIncludesLocalChanges": changes.returncode == 1,
        "sourceCommit": subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"]
        )
        .decode()
        .strip(),
        "python": sys.version.split()[0],
        "packages": {n: packages[n].version for n in sorted(seen)},
        "userConfigurationIncluded": False,
    }
    if args.release_tag:
        manifest["releaseTag"] = args.release_tag
    (target / "PACKAGE-MANIFEST.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    (target / "START-HERE.txt").write_text(
        f"AUTO-MASS {args.release_tag or manifest['sourceCommit'][:9]} Qt / Windows x64\n\n"
        "完整解压到可写目录，双击 AUTO-MAS.exe。关闭窗口后任务在托盘继续运行，结束程序请在托盘选择「完全退出」。\n\n"
        "Extract the complete directory to a writable location, then run AUTO-MAS.exe.\nPython 3.12, Qt Essentials and backend production dependencies are included.\nNo Node.js installation is required. Optional Qt 3D enhancement is not included.\nNo user configuration, login credentials, logs or recovery state is included.\nWindows RDP and .NET Framework are OS components; external scripts and games are not included.\nApplication exit was tested on Windows with local probe queues, with and without a child desktop. See docs/testing/exit.md for timings and limitations.\nClosing the Qt window keeps the tray and backend running. Use the tray menu for complete shutdown.\nSource and license: https://github.com/xzk09164418-droid/AUTO-MASS\n",
        encoding="utf-8",
    )
    print(json.dumps({"directory": str(target), "packages": len(seen)}))


if __name__ == "__main__":
    main()
