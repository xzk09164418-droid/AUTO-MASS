# Qt 客户端测试工具

## 隔离自检

六个 `selftest_*.py` 保留原调用参数，统一转到源码仓库的 `tests/run.py`。保存测试不连接运行中的后端。每项以断言和退出码判断结果，截图只包含样本数据。增强模式要求 Windows、Direct3D 11 和已安装的 Qt Quick 3D，缺少该可选组件时会明确跳过。

```powershell
$python = ".\python\python.exe"
& $python -I -B -X utf8 qt\tools\selftest_save.py .
& $python -I -B -X utf8 qt\tools\selftest_section.py . dist\test-shots
& $python -I -B -X utf8 qt\tools\selftest_chain.py . dist\test-shots 2
& $python -I -B -X utf8 qt\tools\selftest_array.py . dist\test-shots
& $python -I -B -X utf8 qt\tools\selftest_preload.py . move
& $python -I -B -X utf8 qt\tools\selftest_stall.py . 300 1 enhanced
```

`chain` 的入口序号从 1 开始，需选择存在多个条目的页面。`stall` 接受从窗口打开开始的延迟毫秒数、从 0 开始的入口序号和动态效果。入口尚未显示时，等可点击后再计量。`preload` 的 `move` 仅向临时测试窗口发送鼠标事件。

全部用例见[回归测试](../../tests/README.md)。

## 性能（`perf_qt.py`）

启动 Qt 客户端（不连后端），跑完启动动画并停在一级索引，采样：

- CPU：客户端进程的单核百分比（psutil，每秒一次）
- GPU：`\GPU Engine(pid_*engtype_3D)\Utilization Percentage`（typeperf）
- 呈现：PresentMon 记录 PresentMode / SyncInterval / 帧间隔，用来确认垂直同步与撕裂

PresentMon 需自行从官方发布页下载（GameTechDev/PresentMon，v2.6.0 x64 控制台版），放到 `<tools_dir>`：

```bash
.venv/Scripts/python.exe qt/tools/perf_qt.py . <tools_dir> <out_dir>
```

## 分辨率与缩放

离屏渲染 + `QT_SCALE_FACTOR` 模拟 200% 缩放，`--size` 给逻辑尺寸：

```bash
QT_QPA_PLATFORM=offscreen QT_QPA_FONTDIR="C:\Windows\Fonts" QT_SCALE_FACTOR=2 .venv/Scripts/python.exe qt/main.py --no-backend --skip-boot --size 960x540 --capture out.png --after 4500
```

覆盖组合：1080p / 1440p / 4K × 100% / 200%（逻辑尺寸 1920×1080、960×540、2560×1440、1280×720、3840×2160、1920×1080）。
