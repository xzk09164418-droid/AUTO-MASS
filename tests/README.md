# Windows 本地回归测试

在源码目录运行，需要 Python 3.12、后端依赖及 PySide6。下方使用本地便携解释器，也可将路径换成已安装这些依赖的 `.venv\Scripts\python.exe`。

```powershell
.\python\python.exe -I -B -X utf8 tests\run.py
.\python\python.exe -I -B -X utf8 tests\run.py --suite backend --suite flow
.\python\python.exe -I -B -X utf8 tests\run.py --repeat 3 --shots dist\test-shots
```

| 测试组 | 可观察的结果 |
| --- | --- |
| `core` | 后端重试、托盘、桌面分身的借用与释放、任务恢复、退出保存、回执超时和历史隐私 |
| `backend` | 真实 HTTP 路由读写临时配置及数据库。覆盖托管、用户、模拟器绑定、实例互斥、队列执行与停止、签到、活动、历史、通知、外部控制及备份 |
| `qt` | 点击全部入口、滚轮、快捷键、换页、快速返回、确认弹窗、关闭及托盘重开，另测端口冲突与分身提示倒计时 |
| `flow` | Qt 表单经正式请求序列化进入 FastAPI，核验实际保存、回读、回退、失败重试、过期响应、分身弹窗的手动选择与最小化、队列运行中的编辑锁 |
| `enhanced` | Windows Direct3D 11 实际绘制 3D 阵列，检查模型区、预加载、选中和详情页 |

每组、每轮均创建单独的目录和子进程。临时配置、日志、历史及数据库在进程退出后清理。只有指定 `--shots` 才会保留截图，重复运行时同名截图保留最后一轮。不要直接从实际安装目录调用某个测试模块，统一走 `tests/run.py`。

界面操作由 Qt 测试事件驱动。增强模式用不接收焦点的屏幕外原生窗口。缺少 Qt Quick 3D 时跳过增强组，缺少系统 x64 .NET Framework 编译器时跳过 C# 编译测试。请检查输出中的 `skipped` 及进程退出码。

模拟队列使用实际调度器和临时账号，只替换外部用户任务、登录、通知等系统操作。测试不会登录真实游戏、建立或注销实际分身，也不发送通知。测试方法见[界面与后端联调](../docs/testing/e2e.md)。完整进程性能另见[启动](../docs/testing/startup.md)和[退出](../docs/testing/exit.md)。

## 验证发行产物

对已在本机构建的 ZIP，可单独运行 [`verify_portable.py`](verify_portable.py)。这会从新的临时路径实际执行包内文件，并校验当前 Git 提交及校验和。操作见[便携包说明](../docs/QT-PORTABLE.md#发行前从-zip-复验)。
