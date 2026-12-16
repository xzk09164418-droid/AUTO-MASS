using System;
using System.Threading;
using System.Threading.Tasks;
using BetterGenshinImpact.Service.ChildSession;

// 只编译会话状态和连接协调逻辑，不创建 ActiveX 窗口或 Windows 子会话。
internal static class ChildSessionRuntimeTests
{
    private static void Check(bool condition, string message)
    {
        if (!condition) throw new InvalidOperationException(message);
    }

    private static async Task CheckReentryAsync()
    {
        var attempts = new ChildSessionConnectionAttempt();
        var login = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        Task<bool> reentered = null;
        int calls = 0;
        Func<Task<bool>> second = () =>
        {
            Interlocked.Increment(ref calls);
            return Task.FromResult(false);
        };

        // 模拟 Connect 返回前，Windows 在同一 UI 线程派发另一条连接请求。
        var first = attempts.Run(() =>
        {
            Interlocked.Increment(ref calls);
            reentered = attempts.Run(second);
            return login.Task;
        });
        Check(ReferenceEquals(first, reentered), "Reentrant connection started twice");
        Parallel.For(0, 16, i =>
            Check(ReferenceEquals(first, attempts.Run(second)), "Concurrent login was not shared"));
        Check(calls == 1 && !first.IsCompleted, "Unexpected connection attempt");
        login.SetResult(true);
        Check(await first && await reentered, "Login result not forwarded");
        Check(!await attempts.Run(second) && calls == 2, "Next login was suppressed");

        bool failed = false;
        try
        {
            await attempts.Run(() => { throw new InvalidOperationException("expected"); });
        }
        catch (InvalidOperationException ex)
        {
            failed = ex.Message == "expected";
        }
        Check(failed, "Connection failure was lost");
        var cancelled = new TaskCompletionSource<bool>();
        cancelled.SetCanceled();
        try
        {
            await attempts.Run(() => cancelled.Task);
            throw new InvalidOperationException("Cancellation was lost");
        }
        catch (OperationCanceledException) { }
        Check(await attempts.Run(() => Task.FromResult(true)), "Retry after cancellation failed");
    }

    private static async Task CheckDesktopAsync(bool ready)
    {
        var desktop = new ChildSessionDesktop();
        var first = desktop.WaitAsync();
        var second = desktop.WaitAsync();
        Check(!first.IsCompleted && !second.IsCompleted, "Disconnected before login");
        desktop.Bind(null);
        desktop.Bind(12);
        desktop.Bind(13);
        Check(desktop.SessionId == 12, "A different login replaced the original");
        Check(!first.IsCompleted && desktop.RemainingMs > 0, "Login was mistaken for desktop readiness");
        desktop.Complete(ready);
        desktop.Complete(!ready);
        Check(await first == ready && await second == ready, "Readiness result changed");
        Check(desktop.RemainingMs == 0 && await desktop.WaitAsync() == ready, "Repeated wait was rearmed");
    }

    private static void Main()
    {
        CheckReentryAsync().GetAwaiter().GetResult();
        CheckDesktopAsync(true).GetAwaiter().GetResult();
        CheckDesktopAsync(false).GetAwaiter().GetResult();
    }
}
