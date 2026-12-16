using System;
using System.Threading.Tasks;

namespace BetterGenshinImpact.Service.ChildSession
{
    // 一次连接只对应一个结果，窗口自动连接与 HTTP 请求共享进行中的尝试。
    internal sealed class ChildSessionConnectionAttempt
    {
        private readonly object _gate = new object();
        private Task<bool> _pending;

        internal Task<bool> Run(Func<Task<bool>> connect)
        {
            TaskCompletionSource<bool> attempt;
            lock (_gate)
            {
                if (_pending != null && !_pending.IsCompleted) return _pending;

                // ActiveX 的 Connect 会在返回前处理窗口消息。同一 UI 线程可重入
                // lock，因此必须先发布共享结果，再调用 COM，避免第二次发起连接。
                attempt = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                _pending = attempt.Task;
            }
            var unused = CompleteAsync(attempt, connect);
            return attempt.Task;
        }

        private static async Task CompleteAsync(TaskCompletionSource<bool> attempt, Func<Task<bool>> connect)
        {
            try
            {
                attempt.TrySetResult(await connect().ConfigureAwait(false));
            }
            catch (OperationCanceledException)
            {
                attempt.TrySetCanceled();
            }
            catch (Exception ex)
            {
                attempt.TrySetException(ex);
            }
        }
    }
}
