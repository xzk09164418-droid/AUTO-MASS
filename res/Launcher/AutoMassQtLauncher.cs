using System;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Windows.Forms;

// Portable Qt entry point. All paths are relative to this executable.
internal static class AutoMassQtLauncher
{
    // 普通双击只唤起本目录的托盘实例。任务和其他命令行参数仍由 Qt 解析。
    private static bool ShowExisting(string root)
    {
        try
        {
            string canonical = Path.GetFullPath(root).Replace('\\', '/').TrimEnd('/').ToLowerInvariant();
            string name;
            using (var hash = SHA256.Create())
            {
                var digest = hash.ComputeHash(Encoding.UTF8.GetBytes(canonical));
                name = "AUTO-MAS-Qt-" + BitConverter.ToString(digest, 0, 12).Replace("-", "").ToLowerInvariant();
            }
            using (var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut,
                PipeOptions.Asynchronous, TokenImpersonationLevel.Identification))
            {
                pipe.Connect(10);
                byte[] message = Encoding.UTF8.GetBytes("{\"show\":true,\"ack\":true}\n");
                pipe.Write(message, 0, message.Length);
                byte[] answer = new byte[1];
                var read = pipe.ReadAsync(answer, 0, 1);
                return read.Wait(350) && read.Result == 1 && answer[0] == (byte)'1';
            }
        }
        catch (TimeoutException) { return false; }
        catch (IOException) { return false; }
        catch (UnauthorizedAccessException) { return false; }
        catch (AggregateException) { return false; }
        catch (CryptographicException) { return false; }
    }

    private static string Quote(string value)
    {
        var result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in value)
        {
            if (c == '\\') { slashes++; continue; }
            if (c == '"') result.Append('\\', slashes * 2 + 1);
            else result.Append('\\', slashes);
            result.Append(c);
            slashes = 0;
        }
        result.Append('\\', slashes * 2);
        return result.Append('"').ToString();
    }

    [STAThread]
    private static void Main(string[] args)
    {
        try
        {
            string root = AppDomain.CurrentDomain.BaseDirectory;
            if (args.Length == 0 && ShowExisting(root)) return;
            string python = Path.Combine(root, "python", "pythonw.exe");
            if (!File.Exists(python)) python = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
            string entry = Path.Combine(root, "qt", "main.py");
            if (!File.Exists(python) || !File.Exists(entry))
                throw new FileNotFoundException("Extract the complete package before starting AUTO-MASS.");
            var command = new StringBuilder("-I " + Quote(entry));
            foreach (string arg in args) command.Append(" " + Quote(arg));
            var start = new ProcessStartInfo(python, command.ToString());
            start.WorkingDirectory = root;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            foreach (string name in new[] { "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "QT_PLUGIN_PATH", "QML2_IMPORT_PATH" })
                start.EnvironmentVariables.Remove(name);
            start.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            // 登录高峰时，仅等 Python 加载到启动调度模块就可能花数秒。
            // 将这一段也纳入 Qt 已有的临时优先级窗口，由 Qt 在就绪后恢复。
            start.EnvironmentVariables["AUTO_MAS_STARTUP_BOOST"] = "1";
            using (var client = Process.Start(start))
            {
                if (client == null) return;
                try
                {
                    var priority = client.PriorityClass;
                    if (priority == ProcessPriorityClass.Normal || priority == ProcessPriorityClass.BelowNormal)
                        client.PriorityClass = ProcessPriorityClass.AboveNormal;
                }
                catch (InvalidOperationException) { /* 已将请求转交到托盘，进程已退出。 */ }
                catch (System.ComponentModel.Win32Exception) { /* 无权调整时保留系统调度。 */ }
            }
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "AUTO-MASS", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }
}
