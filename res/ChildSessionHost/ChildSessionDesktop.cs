using System;
using System.Diagnostics;
using System.Threading.Tasks;

namespace BetterGenshinImpact.Service.ChildSession
{
    // 仅在宿主 UI 线程读写。登录完成可启动后端，但 Windows 此时可能还在建立桌面。
    internal sealed class ChildSessionDesktop
    {
        private const int MaxWaitMs = 40000;
        private readonly Stopwatch _age = Stopwatch.StartNew();
        private readonly TaskCompletionSource<bool> _ready =
            new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        internal uint? SessionId { get; private set; }

        internal void Bind(uint? sessionId)
        {
            if (!SessionId.HasValue) SessionId = sessionId;
        }

        internal int RemainingMs
        {
            get
            {
                if (_ready.Task.IsCompleted) return 0;
                // 通知丢失时也只保护首次连接的前 40 秒，重试不重新计时。
                return (int)Math.Max(0L, MaxWaitMs - _age.ElapsedMilliseconds);
            }
        }

        internal void Complete(bool ready)
        {
            _ready.TrySetResult(ready);
        }

        internal async Task<bool> WaitAsync()
        {
            int remaining = RemainingMs;
            if (remaining > 0)
            {
                await Task.WhenAny(_ready.Task, Task.Delay(remaining));
            }
            return !_ready.Task.IsCompleted || _ready.Task.Result;
        }
    }
}
