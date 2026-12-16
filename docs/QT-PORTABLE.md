# Qt 便携运行包

将本地便携 ZIP 或自解压包完整解压到有写入权限的目录，然后双击其中的 `AUTO-MAS.exe`。
请保留完整目录，不要只移动启动 EXE。自解压程序不注册系统服务、不配置自动登录，也不安装到系统目录。
建议解压至 `C:\Apps` 等短目录；过深目录可能导致 Qt 资源路径超过 Windows 260 字符限制，解压失败时应换短目录重试。
包内 `AUTO-MAS.exe` 是 Qt 启动器，桌面快捷方式和自启可以指向这个文件。

包含 Python 3.12、PySide6 Essentials 6.9.3、后端生产依赖、RDP 宿主与通知组件。
标准 Qt 界面无需另装 Python、Node.js 或 Git。增强 3D 是可选组件，未预装。
Windows x64 系统需要自带的 .NET Framework 和 RDP 组件；外部游戏和脚本需要自行安装。

发行包从脱敏源码与依赖文件清单构建，不携带用户配置、账号、密钥、日志、检查点或 Git 数据。
首次启动创建全新配置。没有迁移原电脑的自动登录、系统自启、通知协议注册或远程连接设置。

## 构建

准备一套已安装 `pyproject.toml` 生产依赖、`qt/requirements.txt` 和 pip 的 Python 3.12 环境。在本机的 x64 Native Tools 命令提示符执行以下命令，可生成本次实测使用的原生启动器。

```powershell
C:\build\python312\python.exe -I -B scripts\build-qt-portable.py --python-runtime C:\build\python312 --output C:\build\AUTO-MASS-Qt --native-launcher
```

构建机需 Git 和 Windows .NET Framework C# 编译器。`--native-launcher` 还需要本地 MSVC 及 Windows SDK 中的 `cl.exe` 和 `rc.exe`。省略该参数可使用 C# 启动器。两种入口都保留托盘唤起、原有命令行参数及单实例转交。构建过程只读本地源码与已安装依赖。

`--python-runtime` 指可搬移的完整 Python 3.12 运行时，含绝对路径的 venv 不适用。包内 `PACKAGE-MANIFEST.json` 记录启动器类型、构建基线、是否包含本地改动及依赖版本。
输出目录必须不存在。只按已跟踪源码白名单和生产依赖的安装清单复制文件，不复制本机配置。Qt 依赖从 `qt/requirements.txt` 读取，包括登录二维码所用的 qrcode。
发布时可传入 `--release-tag` 和发行标签。便携包的 `releaseTag` 和 `sourceCommit` 用于核对发行批次及对应源码，不改动应用内部的基础版本。下载 ZIP 后，用 `Get-FileHash -Algorithm SHA256` 核对同名校验文件。
构建最后使用本地 Python 3.12 从干净副本编译启动所需的 Python 模块，数量记录在 `PACKAGE-MANIFEST.json` 的 `startupBytecodeFiles`。请保留解压后的文件修改时间，以便 Python 校验缓存。

由 Qt 启动的本机后端、主桌面桥接和分身后端从 `python/mass-startup-cpython-312.zip` 集中读取字节码。该缓存仅供本目录的便携版解释器使用。桥接在进入监督流程前释放整包，任务后端就绪 5 秒后释放整包。分身中会暂存切页或生成通知时可能使用的未加载模块，每个模块首次读取后即释放。缺少缓存或无法读取时回退到普通导入。Python 仍检查源码修改时间和大小，不需要解压内层 ZIP。

若在原目录更新了 Python 源码，可在安装目录用本地解释器刷新缓存。此操作只替换上面的缓存包，不下载依赖、不改配置，也不修改源码时间。正在执行的任务无需重启，下一次新建任务后端时生效。

```powershell
.\python\python.exe -I -B scripts\build-qt-portable.py --refresh-startup-cache
```

启用桌面分身时，登录成功即可启动后端。若此时立即退出，宿主会等 Windows 发出桌面就绪通知再断开画面。分身已就绪时无需额外等待。更新时请一并替换包内的分身宿主与后端，避免旧宿主沿用旧的断开流程。

源码测试见[桌面联调](testing/e2e.md)。性能测试方法见[启动性能实测](testing/startup.md)和[完全退出与写入验证](testing/exit.md)。
用 7-Zip 的 `7z.sfx` 封装目录可得到自解压 EXE，分发时须附带 7-Zip 的许可证与来源。

## 验证范围

已在清理 Python、Node 和 Git 的 PATH 环境下验证包内依赖导入、配置读取/保存/回读、Qt EXE 自动拉起后端，以及中文和空格路径。
在 Windows 实机上分别测试了关闭分身和新建分身、空闲和运行模拟队列时的页面交互、托盘重开及完全退出。队列使用本地测试程序，未启动真实游戏。端口设置和故障恢复规则见[连接与自动恢复](../README-RELEASE.md#连接与自动恢复)。

## 发行前从 ZIP 复验

在源码目录为本地构建的 ZIP 和同名 `.sha256` 执行以下命令。将示例标签和路径替换为当前发行包。只在自己构建的文件上使用这条命令，它会运行解压出的 EXE 和解释器。

```powershell
.\python\python.exe -I -B -X utf8 tests\verify_portable.py .\dist\AUTO-MASS-0.3.0-Qt-windows-x64.zip --tag v0.3.0
```

校验程序会检查 SHA-256、发行标签、当前提交、未提交改动标记、启动缓存以及禁止携带的运行数据目录。随后在带中文和空格的临时目录里启动预览窗口，使用包内的 Python 生成登录二维码，写入并读回测试托管。测试只保留系统目录在 PATH 中，结束后清理解压副本。

首次从新目录启动时，若该目录未启用开机自启，会核对计划任务的可执行文件路径，避免删除另一份安装注册的同名任务。
