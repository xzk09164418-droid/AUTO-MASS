"""在本安装的前后端退出后，备份用户配置，清除 MAS 的运行进度。"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

# data/<脚本 UUID>/ 中有用户自己的脚本配置及历次配置备份。只清理 MAS 生成的运行数据。
RUNTIME_PATHS = (
    "history",
    "debug",
    "cache",
    "data/cache",
    "data/replays",
    "data/maafw_update_cache",
    "data/child_session_jobs",
    "data/external-processes",
    "data/general-ownership",
    "data/queue-control-notices",
    "data/force-restart-backups",
    "data/hotkey-capture.json",
    "data/hotkey-capture-relay.json",
    "data/hotkey-relay-status.json",
    "data/hotkey-relay-status.tmp",
    "config/GameSignResult.json",
    "config/QtIconCache",
    "config/QtPipelineCache.bin",
)
DATABASES = ("data.db", "external-holds.sqlite3", "queue-results.sqlite3")

# 同一份配置里同时保存用户选项和上次运行的记录。只移除程序写入的字段，
# ConfigItem 下次加载时会补回各自默认值；用户设置的定时、间隔、账号和启动方式照常加载。
RUN_FIELDS = {
    "QueueConfig.json": {
        "Data": {
            "LastTimedStart",
            "LastStartupTime",
            "LastCycleStartedAt",
            "LastCycleFinishedAt",
        },
        "Schedule": {"NextRunAt"},
    },
    "ScriptConfig.json": {"Data": {"LastProxyDate", "ProxyTimes"}},
    "ToolsConfig.json": {"GameSign": {"LastSignDate"}},
    "GameSignAccounts.json": {"GameSignAccount": {"LastSignDate"}},
    "Config.json": {
        "Data": {
            "LastStageUpdated",
            "StageETag",
            "StageData",
            "LastNoticeUpdated",
            "NoticeETag",
            "Notice",
            "LastMaintenanceUpdated",
            "MaintenanceETag",
            "Maintenance",
        },
    },
}


def check_path(root: Path, path: Path) -> None:
    if (
        root not in path.parents
        or path.resolve() != path
        or path.is_junction()
        or path.is_symlink()
    ):
        raise ValueError(f"无法处理安装目录以外的路径或链接: {path}")


def write_tree(archive: zipfile.ZipFile, root: Path, path: Path) -> None:
    check_path(root, path)
    archive.write(path, path.relative_to(root))
    if path.is_dir():
        for child in path.iterdir():
            write_tree(archive, root, child)


def verify_backup(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        if "config/" not in archive.namelist() or archive.testzip() is not None:
            raise OSError("用户配置 ZIP 校验失败")


def backup_config(root: Path, request_id: uuid.UUID) -> Path:
    config = root / "config"
    if not config.is_dir():
        raise FileNotFoundError(f"找不到用户配置目录: {config}")
    directory = root / "data" / "recovery-backups"
    check_path(root, directory)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"config-{request_id.hex}.zip"
    check_path(root, destination)
    if destination.exists():
        # 清理中断后沿用本轮最初的配置快照。
        verify_backup(destination)
        return destination
    with tempfile.NamedTemporaryFile(
        dir=directory,
        prefix="config-",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
    try:
        with zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False
        ) as archive:
            write_tree(archive, root, config)
            for path in (root / "data").iterdir():
                try:
                    uuid.UUID(path.name)
                except ValueError:
                    continue
                if path.is_dir():
                    write_tree(archive, root, path)
        verify_backup(temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def clear_fields(record: object, sections: dict[str, set[str]]) -> bool:
    changed = False
    if isinstance(record, list):
        for item in record:
            if clear_fields(item, sections):
                changed = True
        return changed
    if not isinstance(record, dict):
        return False
    for name, value in record.items():
        if isinstance(value, dict):
            for key in sections.get(name, ()):
                if key in value:
                    del value[key]
                    changed = True
        if clear_fields(value, sections):
            changed = True
    return changed


def write_config(path: Path, record: object) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def remove_runtime_path(root: Path, path: Path) -> None:
    check_path(root, path)
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def clean(root: Path) -> Path:
    root = root.resolve(strict=True)
    request = root / "data/desktop_recovery/clean-restart.json"
    check_path(root, request)
    record = json.loads(request.read_text(encoding="utf-8"))
    if record.get("reason") not in {"queue_restore_failed", "desktop_paused"}:
        raise ValueError("缺少本安装的桌面恢复重置请求")
    request_id = uuid.UUID(record["id"])
    trial = root / "data/recovery-backups/awaiting-ready.json"
    check_path(root, trial)
    if (
        trial.is_file()
        and json.loads(trial.read_text(encoding="utf-8")).get("id") != record["id"]
    ):
        raise ValueError("上次保留配置重置尚未恢复就绪")
    paths = [root / name for name in RUNTIME_PATHS]
    paths.extend((root / "config").glob("QtArrayPipeline-*.bin"))
    for name in DATABASES:
        paths.extend(
            root / "data" / (name + suffix)
            for suffix in ("", "-wal", "-shm", "-journal")
        )
    for path in paths:
        check_path(root, path)
    backup = backup_config(root, request_id)
    for name, sections in RUN_FIELDS.items():
        path = root / "config" / name
        check_path(root, path)
        if path.is_file():
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if clear_fields(record, sections):
                write_config(path, record)
    for path in paths:
        remove_runtime_path(root, path)
    # 整轮清理完成才消费恢复请求。中途退出时下次主桌面启动可使用同一份 ZIP 继续。
    for path in request.parent.iterdir():
        if path != request:
            remove_runtime_path(root, path)
    # 清理结束和开始验证是同一次原子交接。新后端就绪前不重复清空运行数据。
    os.replace(request, trial)
    request.parent.rmdir()
    return backup


def wait_ready(root: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.services.instance_identity import (
        DEFAULT_PORTS,
        backend_instance_id,
        configured_backend_port,
    )

    try:
        port = configured_backend_port(development=False)
    except (KeyError, ValueError):
        # Qt 对旧实例文件中缺失或无效的端口使用发行默认值。
        port = DEFAULT_PORTS["backendPort"]
    identity = backend_instance_id(root)
    client = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 120
    trial = root / "data/recovery-backups/awaiting-ready.json"
    control = root / "data/desktop_recovery/control.json"
    while time.monotonic() < deadline:
        if trial.is_file() and control.is_file():
            state = json.loads(control.read_text(encoding="utf-8"))
            if state.get("phase") == "paused":
                raise RuntimeError(state.get("pause_reason") or "重置后桌面恢复仍暂停")
        try:
            with client.open(
                f"http://127.0.0.1:{port}/api/core/health", timeout=2
            ) as reply:
                health = json.load(reply)
        except (OSError, URLError, ValueError):
            time.sleep(1)
            continue
        if health.get("instanceId") != identity:
            raise RuntimeError(f"端口 {port} 上的服务不属于本安装")
        if health.get("backgroundError") or health.get("backgroundStatus") == "failed":
            raise RuntimeError(health.get("backgroundError") or "后台初始化失败")
        if (
            health.get("ready") is True
            and health.get("backgroundStatus") == "ready"
            and not trial.exists()
        ):
            return
        time.sleep(1)
    raise TimeoutError(
        f"后端在 120 秒内未就绪，端口 {port}，请参阅 debug/qt-backend-launcher.log"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("clean", "wait-ready"))
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    install_root = args.root.resolve(strict=True)
    os.chdir(install_root)
    if args.action == "clean":
        print(clean(install_root).relative_to(install_root).as_posix())
    else:
        wait_ready(install_root)
