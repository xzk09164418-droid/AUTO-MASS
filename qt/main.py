"""AUTO-MAS Qt 客户端入口。

用法：
    .venv\\Scripts\\python.exe qt\\main.py
    .venv\\Scripts\\python.exe qt\\main.py --skip-boot            # 跳过启动动画
    .venv\\Scripts\\python.exe qt\\main.py --no-backend           # 不探测/拉起后端（只看界面）
    .venv\\Scripts\\python.exe qt\\main.py --simulate-load 30     # 模拟 30 秒的后端启动（演示长时间加载）
    .venv\\Scripts\\python.exe qt\\main.py --capture out.png --after 3000   # 定时截图后退出（自检用）
"""

from __future__ import annotations

from time import perf_counter, time

CLIENT_STARTED = perf_counter()

import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

QT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(QT_DIR))
sys.path.insert(0, str(QT_DIR.parent))

from automas_qt.backend_process import start_hidden_bridge  # noqa: E402

from app.services.startup_priority import prioritize_startup  # noqa: E402

if __name__ == "__main__":
    prioritize_startup()
_hidden_bridge = (
    start_hidden_bridge(QT_DIR.parent, sys.argv[1:]) if __name__ == "__main__" else None
)

from automas_qt.backend import BackendSupervisor, instance_id  # noqa: E402
from PySide6.QtCore import (  # noqa: E402
    QIODevice,
    QLockFile,
    QObject,
    QSaveFile,
    QStandardPaths,
    QSysInfo,
    QTimer,
    QUrl,
    qVersion,
)
from PySide6.QtGui import QGuiApplication, QIcon, QSurfaceFormat  # noqa: E402
from PySide6.QtNetwork import QLocalServer, QLocalSocket, QSslSocket  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AUTO-MAS Qt 客户端")
    parser.add_argument("--skip-boot", action="store_true", help="跳过启动动画")
    parser.add_argument(
        "--no-backend", action="store_true", help="不连接后端，仅预览界面"
    )
    parser.add_argument(
        "--no-browser",
        "--auto-start",
        "--headless",
        "--no-window",
        dest="hidden",
        action="store_true",
        help="仅启动托盘和后端",
    )
    parser.add_argument("--auto-run", action="store_true", help="启动默认队列")
    parser.add_argument("--run-queue", default="", help="启动指定队列")
    parser.add_argument("--run-script", default="", help="启动指定脚本")
    parser.add_argument(
        "--section", type=int, default=0, help="启动后直接进入第 N 个一级界面"
    )
    parser.add_argument("--theme", choices=["system", "light", "dark"])
    parser.add_argument(
        "--motion",
        choices=["reduced", "standard", "enhanced"],
        default=None,
        help="动态效果挡位：减少 / 标准 / 增强（默认沿用上次的选择）",
    )
    parser.add_argument("--capture", type=Path, help="截图保存路径")
    parser.add_argument("--after", type=int, default=3000, help="截图延时（毫秒）")
    parser.add_argument(
        "--simulate-load",
        type=float,
        default=0,
        metavar="SECONDS",
        help="不连接后端，按真实阶段模拟一次耗时 N 秒的后端启动（演示长时间加载）",
    )
    parser.add_argument(
        "--return-after",
        type=int,
        default=0,
        metavar="MS",
        help="配合 --section：进入后 N 毫秒自动返回索引（自检返回过渡用）",
    )
    parser.add_argument("--size", help="窗口逻辑尺寸，如 1920x1080（分辨率适配测试用）")
    return parser.parse_args()


def seed_material_cache(directory: Path, revision: str) -> None:
    """为当前 Qt 版本初始化可再生成的材质缓存，采用与 Qt 写入器相同的锁。"""
    root = QStandardPaths.writableLocation(QStandardPaths.CacheLocation)
    if not root:
        return
    target = (
        Path(root) / f"q3dshadercache-{QSysInfo.buildAbi()}" / "q3dshadercache.qsbc"
    )
    marker = target.with_name(f"{revision}.ready")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if marker.exists() and target.is_file():
            return
        lock = QLockFile(str(target) + ".lck")
        if not lock.tryLock(0):
            return
        data = (directory / "array.qsbc").read_bytes()
        output = QSaveFile(str(target))
        if (
            output.open(QIODevice.WriteOnly)
            and output.write(data) == len(data)
            and output.commit()
        ):
            marker.touch()
    except OSError:
        # 只读环境仍可使用 Qt 自带的运行时编译。
        return


def configure_graphics_cache(*, child_session: bool = False) -> None:
    """首次运行使用随包着色器，后续启动复用本机积累的渲染管线。"""
    cache = QT_DIR.parent / "config" / "QtPipelineCache.bin"
    seed = None
    if (
        sys.platform == "win32"
        and QSysInfo.buildAbi() == "x86_64-little_endian-llp64"
        and os.environ.get("QSG_RHI_BACKEND", "d3d11").lower() == "d3d11"
    ):
        # 创建分身时 Windows 会切换显示设备。避免 D3D11 的翻转交换链在此
        # 期间阻塞渲染线程，保留垂直同步、多重采样及用户指定的图形设置。
        if child_session:
            os.environ.setdefault("QT_D3D_NO_FLIP", "1")
        directory = QT_DIR / "assets3d" / "shaders" / f"d3d11-{qVersion()}-x64"
        if (directory / "array.pipeline").is_file():
            seed = directory / "array.pipeline"
            revision = f"QtArrayPipeline-{qVersion()}-v6-rhine"
            cache = cache.with_name(revision + ".bin")
            seed_material_cache(directory, revision)
    source = cache if cache.is_file() else seed
    save = True
    if seed and source == cache:
        # 同一版的完整管线不必每次退出都重写。首次、更新、缓存过小以及
        # 超过一天后首次运行仍让 Qt 保存，以吸收新材质或显卡环境的变化。
        try:
            local, bundled = cache.stat(), seed.stat()
            stale = local.st_size < bundled.st_size or local.st_mtime < bundled.st_mtime
            save = stale or not 0 <= time() - local.st_mtime < 86400
            if stale:
                source = seed
        except OSError:
            source = seed
    if save:
        os.environ.setdefault("QSG_RHI_PIPELINE_CACHE_SAVE", str(cache))
    elif "QSG_RHI_PIPELINE_CACHE_SAVE" not in os.environ:
        # 只去掉 SAVE 会令 Qt 在 AppData 再写一份。禁用自动管线缓存，
        # 仍通过下方显式 LOAD 读取已验证的本地版本。
        os.environ.setdefault("QSG_RHI_DISABLE_DISK_CACHE", "1")
    if source:
        os.environ.setdefault("QSG_RHI_PIPELINE_CACHE_LOAD", str(source))


def configure_windows_tls() -> None:
    if sys.platform != "win32":
        return
    # Qt 选择 Schannel 时也会探测 OpenSSL。探测期间优先使用 Python 自带的
    # DLL 对，避免活动封面与 httpx 活动请求在同一进程加载不同版本。
    runtime_dlls = Path(sys.base_prefix) / "DLLs"
    old_path = os.environ.get("PATH")
    try:
        os.environ["PATH"] = (
            f"{runtime_dlls}{os.pathsep}{old_path}" if old_path else str(runtime_dlls)
        )
        QSslSocket.setActiveBackend("schannel")
    finally:
        if old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = old_path


def main() -> int:
    global _hidden_bridge
    args = parse_args()
    if sys.stderr is None or sys.stdout is None:
        log = QT_DIR.parent / "debug/qt-client.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        output = log.open("a", encoding="utf-8", buffering=1)
        sys.stderr = sys.stderr or output
        sys.stdout = sys.stdout or output
    # 显式要求垂直同步：交换链按显示器刷新节拍呈现，避免圆环等大幅运动时撕裂
    fmt = QSurfaceFormat.defaultFormat()
    fmt.setSwapInterval(1)
    # 4× 多重采样：旋转的玻璃卡、透视卡带、斜线等边缘不再出现锯齿
    fmt.setSamples(4)
    QSurfaceFormat.setDefaultFormat(fmt)
    app = QApplication(sys.argv)
    app.setApplicationName("AUTO-MASS")
    app.setOrganizationName("AUTO-MAS")

    live = not (args.no_backend or args.simulate_load > 0)
    server = None
    if live and not args.capture:
        name = "AUTO-MAS-Qt-" + instance_id()[:24]
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(500):
            socket.write(
                (
                    json.dumps(
                        {
                            "show": not args.hidden,
                            "ack": True,
                            "queue": args.run_queue,
                            "script": args.run_script,
                            "auto": args.auto_run,
                        }
                    )
                    + "\n"
                ).encode()
            )
            # 后端可能先于首次 QML 加载就绪。Windows 管道的写入完成不代表
            # 主进程已读取，过早断开会丢掉唤起或任务请求。只等待，不重发。
            socket.flush()
            if not socket.bytesAvailable():
                socket.waitForReadyRead(15_000)
            socket.disconnectFromServer()
            return 0
        QLocalServer.removeServer(name)
        server = QLocalServer(app)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(name):
            print("Qt 客户端已在启动，请稍后重试", file=sys.stderr)
            return 1

    configure_windows_tls()
    backend = BackendSupervisor()
    if args.auto_run:
        backend.startup_arguments.append("--auto-run")
    if args.run_queue:
        backend.startup_arguments.extend(["--run-queue", args.run_queue])
    if args.run_script:
        backend.startup_arguments.extend(["--run-script", args.run_script])
    # 单实例确认后，后端与首次加载图形资源并行。重复唤起不再初始化渲染缓存。
    if live:
        if _hidden_bridge is None:
            backend.start()
        else:
            backend.watch_hidden_bridge(_hidden_bridge)
            if _hidden_bridge.release is not None:
                _hidden_bridge.release()
            _hidden_bridge = None
        if os.getenv("AUTO_MAS_STARTUP_TRACE") == "1":
            print(
                f"[startup] backend-{backend.status} {(perf_counter() - CLIENT_STARTED) * 1000:.0f} ms",
                file=sys.stderr,
                flush=True,
            )
    # 重复唤起已有实例时不需要加载界面依赖。
    from automas_qt.activity import ActivityFeed
    from automas_qt.client import ClientController
    from automas_qt.desktop_tools import DesktopTools
    from automas_qt.enhanced import (
        EnhancedComponent,
        preload_libraries_async,
        saved_motion,
    )
    from automas_qt.exeicon import ExeIconCache

    # QML 创建窗口前注册 Qt Quick 包装类型。事后再包装已缓存的 QWindow
    # 可能仍得到不支持 grabWindow 的基类。正常启动不预载测试依赖。
    if args.capture:
        from PySide6.QtQuick import QQuickWindow

    motion = args.motion or saved_motion()
    # 增强挡位：后台线程先把 3D 相关 DLL 映射进来，之后预加载 3D 阵列时主线程不再为读盘卡顿
    if motion == "enhanced":
        preload_libraries_async()
    icon = QT_DIR.parent / "res" / "icons" / "AUTO-MAS.ico"
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))
    enhanced = EnhancedComponent()
    # 网络活动任务可能晚于界面释放完成，服务归应用所有，重建界面时继续复用。
    feeds = ActivityFeed(app)
    locations = DesktopTools(app)
    client = ClientController(backend, app) if live and not args.capture else None
    configure_graphics_cache(child_session=bool(client and client.child_session_enabled))
    app.setQuitOnLastWindowClosed(client is None)
    engine = None
    window = None
    measurement = (
        QTimer(app) if live and os.getenv("AUTO_MAS_STARTUP_TRACE") == "1" else None
    )
    opened_at = CLIENT_STARTED
    restore_window_priority = None

    def prioritize_window() -> None:
        # 后端就绪时窗口仍在合成首屏。托盘再次打开也需要重建页面，
        # 只给这段工作短暂加速，关闭窗口时立即恢复。
        nonlocal restore_window_priority
        if restore_window_priority:
            restore_window_priority()
        restore_window_priority = prioritize_startup(duration=5.0)

    def measure_open() -> None:
        if measurement is None:
            return
        if (
            not window
            or not window.isVisible()
            or backend.status == "error"
            or perf_counter() - opened_at > 120
        ):
            measurement.stop()
            return
        if (
            backend.status != "ready"
            or not backend.connected
            or not window.property("booted")
        ):
            return
        hub = window.findChild(QObject, "hub")
        sections = window.findChild(QObject, "sections")
        if hub and sections and hub.property("intro") >= 1:
            measurement.stop()
            mode = "cold" if opened_at == CLIENT_STARTED else "warm"
            print(
                f"[startup] {mode} home-ready {(perf_counter() - opened_at) * 1000:.0f} ms",
                file=sys.stderr,
                flush=True,
            )

    if measurement:
        measurement.timeout.connect(measure_open)

    def prepare_shell(*, standby: bool) -> bool:
        nonlocal engine, window
        if window is not None:
            return True
        engine = QQmlApplicationEngine()
        icons = ExeIconCache(engine)
        app.aboutToQuit.connect(icons.close)
        engine.warnings.connect(
            lambda warnings: [
                print(w.toString(), file=sys.stderr, flush=True) for w in warnings
            ]
        )
        engine.rootContext().setContextProperty("fileLocations", locations)
        engine.rootContext().setContextProperty("activityFeed", feeds)
        engine.rootContext().setContextProperty("exeIcons", icons)
        # Python 包装器也保留到引擎销毁，避免上下文对象被提前回收。
        engine._services = (locations, feeds, icons)
        engine.setInitialProperties(
            {
                "backend": backend,
                "client": client,
                "skipBoot": args.skip_boot,
                "standby": standby,
                "backendEnabled": live,
                "simulateLoad": args.simulate_load,
                "initialSection": args.section,
                "returnAfter": args.return_after,
                "themeMode": args.theme or "",
                "motionMode": motion,
                "enhanced": enhanced,
            }
        )
        engine.load(QUrl.fromLocalFile(str(QT_DIR / "qml/Main.qml")))
        if not engine.rootObjects():
            return False
        window = engine.rootObjects()[0]
        if args.size:
            width, height = (int(v) for v in args.size.lower().split("x"))
            window.resize(width, height)
        return True

    def show_frontend() -> None:
        nonlocal opened_at
        warm = bool(client and backend.status == "ready" and not args.skip_boot)
        if not window or not window.property("frontendOpen"):
            if measurement:
                opened_at = perf_counter() if backend.status == "ready" else CLIENT_STARTED
                measurement.start(20)
            if warm:
                prioritize_window()
        if not prepare_shell(standby=warm):
            if client:
                client.errorOccurred.emit("窗口创建失败，请查看 debug/qt-client.log 后重试。")
            return
        if client and client.window is None:
            client.set_window(window)
        window.openFrontend(warm)

    def release_frontend() -> None:
        if restore_window_priority:
            restore_window_priority()
        if measurement:
            measurement.stop()
        if client:
            client.set_window(None)
        window.releaseFrontend()

    if client:
        client.showRequested.connect(show_frontend)
        client.releaseRequested.connect(release_frontend)
        client.quitRequested.connect(app.quit)
        if server:

            def watch_activation(connection: QLocalSocket) -> None:
                connection.disconnected.connect(connection.deleteLater)

                def received() -> None:
                    if not connection.canReadLine():
                        return
                    try:
                        message = json.loads(bytes(connection.readLine()).decode())
                        if not isinstance(message, dict):
                            return
                        for key, flag in (
                            ("queue", "--run-queue"),
                            ("script", "--run-script"),
                        ):
                            if isinstance(message.get(key), str) and message[key]:
                                backend.startup_arguments.extend([flag, message[key]])
                        if message.get("auto") is True:
                            backend.startup_arguments.append("--auto-run")
                        backend.submit_startup()
                        if message.get("ack") is True:
                            connection.write(b"1")
                            connection.flush()
                        if message.get("show") is True:
                            client.show_window()
                    except (ValueError, UnicodeDecodeError):
                        pass
                    finally:
                        connection.disconnectFromServer()

                connection.readyRead.connect(received)
                received()

            def activate_existing() -> None:
                while server.hasPendingConnections():
                    watch_activation(server.nextPendingConnection())

            server.newConnection.connect(activate_existing)
            # 建立监听到接入托盘期间也可能已有请求排队。
            QTimer.singleShot(0, activate_existing)
    if client and (args.hidden or client.start_hidden):
        # 登录到托盘时利用等待后端的时间编译 QML，首次打开仍由 Loader
        # 创建页面。后台不实例化业务控件，也不订阅页面数据或启动动画。
        if sys.platform == "win32":
            # 保留已有 QML 缓存，静默启动时避免在首次唤起路径上写入大量小文件。
            # 预编译组件由引擎持有，后续打开仍复用。尊重显式的 Qt 环境设置。
            os.environ.setdefault("QML_DISK_CACHE", "aot,qmlc-read")
        if prepare_shell(standby=True):
            if sys.platform == "win32":
                # 仅预建隐藏的原生窗口，避免首次唤起时同步创建窗口句柄。
                window.create()
            engine._frontend_component = QQmlComponent(
                engine,
                QUrl.fromLocalFile(str(QT_DIR / "qml/FrontendContent.qml")),
                QQmlComponent.CompilationMode.Asynchronous,
                engine,
            )
    else:
        show_frontend()
        if window is None:
            return 1

    app.aboutToQuit.connect(backend.shutdown)

    if args.capture:
        def capture() -> None:
            try:
                if not isinstance(window, QQuickWindow):
                    raise RuntimeError("无法获取 Qt Quick 窗口")
                if not window.grabWindow().save(str(args.capture)):
                    raise RuntimeError("无法保存窗口截图")
            except (OSError, RuntimeError, ValueError) as error:
                print(f"截图失败，{error}", file=sys.stderr, flush=True)
                app.exit(1)
            else:
                app.quit()

        QTimer.singleShot(abs(args.after), capture)

    return QGuiApplication.exec()


if __name__ == "__main__":
    sys.exit(main())
