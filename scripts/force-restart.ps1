#Requires -Version 5.1
param([Parameter(Mandatory=$true)][string]$Root, [switch]$PlanOnly, [ValidateSet('Qt')][string]$Frontend = 'Qt', [switch]$CleanRecovery)
$ErrorActionPreference = 'Stop'
# 预检查失败也必须可见，避免助手尚未进入清理阶段就静默退出。
trap {
    if (!$PlanOnly -and $CleanRecovery -and $rootPath) {
        $detail = $_.Exception.Message
        try {
            $dir = Join-Path $rootPath 'debug'
            $file = Join-Path $dir 'force-restart.log'
            foreach ($p in @($dir, $file)) {
                if ((Test-Path -LiteralPath $p) -and ((Get-Item -Force -LiteralPath $p).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Linked diagnostic path' }
            }
            [IO.Directory]::CreateDirectory($dir) | Out-Null
            [IO.File]::WriteAllText($file, ('保留配置重置预检查失败：' + $detail))
        } catch { Write-Warning $detail }
    }
    if (!$PlanOnly -and !$CleanRecovery) {
        Add-Type -AssemblyName System.Windows.Forms
        [Windows.Forms.MessageBox]::Show(('强制重启预检查失败：' + $_.Exception.Message), 'AUTO-MAS') | Out-Null
    }
    throw $_
}
$rootPath = (Resolve-Path -LiteralPath $Root).Path.TrimEnd('\')
$launcher = Join-Path $rootPath 'AUTO-MAS.exe'
$recovery = Join-Path $rootPath 'data\desktop_recovery'
$request = Join-Path $recovery 'clean-restart.json'
function Test-RecoveryRequest {
    if (!(Test-Path -LiteralPath $request -PathType Leaf)) { return $false }
    $reason = (Get-Content -Raw -Encoding UTF8 -LiteralPath $request | ConvertFrom-Json).reason
    return $reason -in @('queue_restore_failed', 'desktop_paused')
}
if (Test-RecoveryRequest) { $CleanRecovery = $true }
$logDir = Join-Path $rootPath 'debug'
$runtimeNames = @('external-processes', 'desktop_recovery', 'child_session_jobs', 'queue-control-notices', 'hotkey-capture.json', 'hotkey-capture-relay.json', 'hotkey-relay-status.json', 'hotkey-relay-status.tmp')
$runtimePaths = @($runtimeNames | ForEach-Object { Join-Path $rootPath ('data\' + $_) })
$configPath = Join-Path $rootPath 'config\Config.json'
$config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
$rdpEnabled = $config.ChildSession.Enabled -eq $true
# 只认本安装的完整入口路径，不按通用进程名结束其他软件。
$entries = @((Join-Path $rootPath 'main.py'), (Join-Path $rootPath 'qt\main.py'))
$hostExe = Join-Path $rootPath 'res\ChildSessionHost\AutoMas.ChildSessionHost.exe'
$inventory = @(Get-CimInstance Win32_Process)
$selected = @{}
$python = @((Join-Path $rootPath 'python\python.exe'), (Join-Path $rootPath '.venv\Scripts\python.exe')) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (!$python) { throw 'Python runtime required for external occupancy cleanup' }
if ($Frontend -eq 'Qt' -and !(Test-Path -LiteralPath (Join-Path $rootPath 'qt\main.py') -PathType Leaf)) { throw 'Missing Qt frontend' }
$stateTool = Join-Path $PSScriptRoot 'force-restart-state.py'
$cleanTool = Join-Path $PSScriptRoot 'recovery-clean-state.py'
$externalPlan = @{processes=@(); warnings=@()}
if (!$CleanRecovery) {
    $planText = & $python $stateTool plan --root $rootPath
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect external occupancy records' }
    $externalPlan = ($planText -join [Environment]::NewLine) | ConvertFrom-Json
}
$externalWarnings = @($externalPlan.warnings)
$protectedIds = @($PID)
$ancestorId = $PID
while ($ancestorId) {
    $ancestor = $inventory | Where-Object { $_.ProcessId -eq $ancestorId } | Select-Object -First 1
    if (!$ancestor -or !$ancestor.ParentProcessId -or $protectedIds -contains [int]$ancestor.ParentProcessId) { break }
    $ancestorId = [int]$ancestor.ParentProcessId
    $protectedIds += $ancestorId
}
# 已登记身份必须同时匹配 PID、创建时间和会话，不能按调用方名称猜测进程。
foreach ($identity in $externalPlan.processes) {
    $item = $inventory | Where-Object { $_.ProcessId -eq $identity.pid } | Select-Object -First 1
    if (!$item) { continue }
    $created = ([DateTimeOffset]$item.CreationDate).ToUnixTimeMilliseconds() / 1000.0
    if ([Math]::Abs($created - [double]$identity.createdAt) -gt 0.01 -or $item.SessionId -ne $identity.sessionId -or $item.SessionId -eq 0 -or $protectedIds -contains [int]$item.ProcessId -or $item.Name -match '^(mumuremote|uuconsolegate)' -or $item.ExecutablePath -eq $launcher) {
        $externalWarnings += ('未结束外部程序（身份不一致或属于保护进程）：' + $identity.caller)
        continue
    }
    $selected[[int]$item.ProcessId] = $item
}
foreach ($item in $inventory) {
    $owned = $item.ExecutablePath -eq $launcher -or ($rdpEnabled -and $item.ExecutablePath -eq $hostExe)
    if ($item.Name -match '^(pythonw?|node)\.exe$') {
        foreach ($entry in $entries) {
            if ($item.CommandLine -match ('(?:^|[\s"])' + [regex]::Escape($entry) + '(?:"|\s|$)')) { $owned = $true }
        }
    }
    if ($owned) { $selected[[int]$item.ProcessId] = $item }
}
# 快照扩展进程树，排除独立助手自身；先停父进程，避免继续派生或回写恢复记录。
do {
    $added = $false
    foreach ($item in $inventory) {
        if ($protectedIds -contains [int]$item.ProcessId -or $item.Name -match '^(mumuremote|uuconsolegate)' -or $selected.ContainsKey([int]$item.ProcessId)) { continue }
        if ($selected.ContainsKey([int]$item.ParentProcessId)) {
            $parent = $selected[[int]$item.ParentProcessId]
            if ($item.CreationDate -ge $parent.CreationDate) {
                $selected[[int]$item.ProcessId] = $item
                $added = $true
            }
        }
    }
} while ($added)
foreach ($directory in (@($logDir, (Join-Path $rootPath 'data'), (Join-Path $rootPath 'data\force-restart-backups')) + $runtimePaths)) {
    if ((Test-Path -LiteralPath $directory) -and ((Get-Item -LiteralPath $directory).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Recovery paths must not be symbolic links or junctions' }
}
if ($PlanOnly) {
    [pscustomobject]@{root=$rootPath;rdpEnabled=$rdpEnabled;processIds=@($selected.Keys);recovery=$recovery;warnings=$externalWarnings} | ConvertTo-Json
    exit 0
}
$mutex = New-Object Threading.Mutex($false, ('Local\AUTO-MAS-force-' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($rootPath)).Replace('\','_').Replace('/','_')))
try { $locked = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
if (!$locked) { $mutex.Dispose(); exit 0 }
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
try {
    if ($CleanRecovery) {
        if (!(Test-Path -LiteralPath $request -PathType Leaf)) { return }
        if (!(Test-RecoveryRequest)) {
            throw '没有有效的桌面恢复重置请求'
        }
    }
    if (!(Test-Path -LiteralPath $cleanTool -PathType Leaf)) { throw '缺少运行状态重置助手' }
    $stopping = @()
    foreach ($item in @($selected.Values | Sort-Object CreationDate)) {
        $proc = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
        if (!$proc) { continue }
        try {
            $null = $proc.Handle
            if ($proc.HasExited -or [Math]::Abs(($proc.StartTime - $item.CreationDate).TotalMilliseconds) -gt 1) {
                $proc.Dispose()
                continue
            }
            Stop-Process -InputObject $proc -Force -ErrorAction Stop
            $stopping += $proc
        } catch {
            # Qt 或包装器退出时子进程可能已经自行结束。只把同一进程仍在运行视作失败。
            $proc.Dispose()
            $remaining = Get-CimInstance Win32_Process -Filter "ProcessId=$($item.ProcessId)"
            if ($remaining -and $remaining.CreationDate -eq $item.CreationDate) { throw }
        }
    }
    foreach ($proc in $stopping) {
        try {
            if (!$proc.WaitForExit(10000)) { throw "Process did not exit: $($proc.Id)" }
        } finally { $proc.Dispose() }
    }
    # 自动重置仅重启本安装。取消强制注销或 实机测试回退保护未就绪时也不得由助手代为注销。
    if (Test-RecoveryRequest) { $CleanRecovery = $true }
    if ($rdpEnabled -and !$CleanRecovery) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class MasForceSession {
 [DllImport("wtsapi32.dll", SetLastError=true)] public static extern bool WTSGetChildSessionId(out uint id);
 [DllImport("wtsapi32.dll", SetLastError=true)] public static extern bool WTSLogoffSession(IntPtr server,uint id,bool wait);
}
"@
        [uint32]$sessionId = 0
        if ([MasForceSession]::WTSGetChildSessionId([ref]$sessionId)) {
            if ($sessionId -ne [uint32]::MaxValue -and ![MasForceSession]::WTSLogoffSession([IntPtr]::Zero,$sessionId,$true)) { throw 'Cannot log off MAS child session' }
        } elseif ([Runtime.InteropServices.Marshal]::GetLastWin32Error() -ne 1168) { throw 'Cannot query MAS child session' }
    }
    if ($CleanRecovery) {
        $target = & $python $cleanTool clean --root $rootPath 2>&1
        if ($LASTEXITCODE -ne 0) { throw ("队列恢复重置失败：" + ($target -join [Environment]::NewLine)) }
        $result = "Desktop recovery reset completed; configuration backup: $target"
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    } else {
        $backup = Join-Path $rootPath ('data\force-restart-backups\' + [Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $backup -Force | Out-Null
        & $python $stateTool reset --root $rootPath --backup $backup
        if ($LASTEXITCODE -ne 0) { throw 'External occupancy reset failed; old state retained in backup' }
        # 托盘强制重启沿用原来的归档范围。
        foreach ($runtimePath in $runtimePaths) {
            if (!(Test-Path -LiteralPath $runtimePath)) { continue }
            $resolved = (Resolve-Path -LiteralPath $runtimePath).Path
            if ($resolved -ne $runtimePath -or ((Get-Item -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Unsafe runtime state path' }
            Move-Item -LiteralPath $resolved -Destination (Join-Path $backup (Split-Path $runtimePath -Leaf))
        }
        $result = 'Force restart completed; old runtime state archived.'
    }
    # 不转发旧启动参数和恢复环境变量；正常启动及普通重启完全不走本路径。
    Remove-Item Env:AUTO_MAS_DESKTOP_RECOVERY -ErrorAction SilentlyContinue
    $pythonw = Join-Path (Split-Path $python -Parent) 'pythonw.exe'
    if (!(Test-Path -LiteralPath $pythonw)) { $pythonw = $python }
    Start-Process -FilePath $pythonw -ArgumentList ('"' + (Join-Path $rootPath 'qt\main.py') + '"') -WorkingDirectory $rootPath -WindowStyle Hidden
    $health = & $python $cleanTool wait-ready --root $rootPath 2>&1
    if ($LASTEXITCODE -ne 0) { throw ("已重新启动 Qt，后端未就绪：" + ($health -join [Environment]::NewLine)) }
    (@($result, 'Backend ready.') + $externalWarnings) | Set-Content -LiteralPath (Join-Path $logDir 'force-restart.log') -Encoding UTF8
    if ($externalWarnings.Count -gt 0) {
        Add-Type -AssemblyName System.Windows.Forms
        [Windows.Forms.MessageBox]::Show(("占用已清除并重新启动，但以下外部程序未能确认结束：`n" + ($externalWarnings -join "`n")), 'AUTO-MAS 强制重启报告') | Out-Null
    }
} catch {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    $_ | Out-String | Set-Content -LiteralPath (Join-Path $logDir 'force-restart.log') -Encoding UTF8
    if (!$CleanRecovery) {
        Add-Type -AssemblyName System.Windows.Forms
        [Windows.Forms.MessageBox]::Show(('强制重启未完成，请查看 debug\force-restart.log。' + [Environment]::NewLine + $_.Exception.Message),'AUTO-MAS') | Out-Null
    }
    exit 1
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
