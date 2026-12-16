# Windows 本地回归测试

使用已安装项目依赖及 Qt 的 Python 3.12。若使用随程序提供的运行时，在仓库根目录运行以下命令。

```powershell
.\python\python.exe -I -B -X utf8 tests\run.py
```

入口在临时工作目录中运行测试。Qt 使用离屏模式，C# 测试使用 Windows 自带的 x64 .NET Framework 编译器。缺少此编译器时，对应测试显示为跳过。

- `test_bugfix_regression.py` 覆盖队列、桌面恢复、外部借用、托盘和本地接口访问控制。
- `test_child_session_runtime.py` 使用模拟回执核对关闭时限，并编译运行 `ChildSessionRuntimeTests.cs`，验证重入连接、并发请求和登录与桌面就绪之间的先后关系。
- `test_runtime_persistence.py` 验证原子替换失败后的原文件、取消保存、历史日志发布和队列快照的隐私字段。

测试使用临时样本，不会主动建立、注销 Windows 子会话或执行真实游戏任务。高负载实测另见[启动与交互](../docs/testing/startup.md)和[退出与显示设备](../docs/testing/exit.md)。
