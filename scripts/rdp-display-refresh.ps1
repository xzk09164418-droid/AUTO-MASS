<#
.SYNOPSIS
查询桌面分身的刷新率，或为本机的远程桌面申请 60 Hz。
.DESCRIPTION
Status 只读。请在分身内运行以核对当前显示模式和桌面合成率。
Enable 和 Disable 需要管理员权限，影响整台主机后续的 RDP 连接。
Enable 写入 60，Disable 移除值为 60 的设置并交还系统管理。
两者都保留其他自定义值，不会自动重启、断开连接或注销会话。
设置后请等现有任务结束，释放分身画面并重新连接，再在分身里运行 Status。
远程显示驱动是否采纳请求取决于 Windows 版本。刷新率不代表游戏帧率。
.EXAMPLE
.\scripts\rdp-display-refresh.ps1 -Action Enable -WhatIf
.EXAMPLE
.\scripts\rdp-display-refresh.ps1 -Action Enable
.EXAMPLE
.\scripts\rdp-display-refresh.ps1 -Action Status
.EXAMPLE
.\scripts\rdp-display-refresh.ps1 -Action Disable
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidateSet('Status', 'Enable', 'Disable')]
    [string]$Action = 'Status'
)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw '此工具仅适用于 Windows。' }

if (-not ('AutoMas.RemoteDisplayTiming' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

namespace AutoMas
{
    public static class RemoteDisplayTiming
    {
        // dwmapi.h 按 1 字节对齐。保留完整的 DWM_TIMING_INFO 空间，只读取头部。
        [StructLayout(LayoutKind.Sequential, Pack = 1, Size = 292)]
        private struct Timing
        {
            public uint Size, RefreshNumerator, RefreshDenominator;
            public ulong RefreshPeriod;
            public uint ComposeNumerator, ComposeDenominator;
        }

        [DllImport("user32.dll")]
        private static extern int GetSystemMetrics(int index);

        [DllImport("dwmapi.dll")]
        private static extern int DwmGetCompositionTimingInfo(IntPtr window, ref Timing info);

        public static bool IsRemote()
        {
            const int SM_REMOTESESSION = 0x1000;
            return GetSystemMetrics(SM_REMOTESESSION) != 0;
        }

        public static double[] Read()
        {
            var info = new Timing { Size = (uint)Marshal.SizeOf(typeof(Timing)) };
            int result = DwmGetCompositionTimingInfo(IntPtr.Zero, ref info);
            Marshal.ThrowExceptionForHR(result);
            if (info.RefreshDenominator == 0 || info.ComposeDenominator == 0)
                throw new InvalidOperationException("桌面合成器未返回有效的计时数据。");
            return new double[] {
                (double)info.RefreshNumerator / info.RefreshDenominator,
                (double)info.ComposeNumerator / info.ComposeDenominator
            };
        }
    }
}
'@
}

$path = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations'
$name = 'DisplayRefreshRate'
$key = Get-Item -LiteralPath $path
$changed = $false
try {
    $value = $key.GetValue($name)
    if ($null -ne $value -and $key.GetValueKind($name) -ne [Microsoft.Win32.RegistryValueKind]::DWord) {
        throw 'DisplayRefreshRate 类型与 DWORD 不匹配，已保留原设置。'
    }
    if ($Action -ne 'Status' -and $null -ne $value -and $value -ne 60) {
        throw "检测到自定义刷新率 $value，已保留原设置。"
    }
    if ($Action -eq 'Enable' -and $null -eq $value -and $PSCmdlet.ShouldProcess($path, '为远程桌面设置 60 Hz')) {
        New-ItemProperty -LiteralPath $path -Name $name -PropertyType DWord -Value 60 | Out-Null
        $changed = $true
    }
    if ($Action -eq 'Disable' -and $value -eq 60 -and $PSCmdlet.ShouldProcess($path, '移除远程桌面的 60 Hz 设置')) {
        Remove-ItemProperty -LiteralPath $path -Name $name
        $changed = $true
    }
    $requested = $key.GetValue($name)
    if ($changed -and (($Action -eq 'Enable' -and $requested -ne 60) -or
        ($Action -eq 'Disable' -and $null -ne $requested))) {
        throw '读取到的设置与预期不符，请重新查询当前状态。'
    }
} finally {
    $key.Dispose()
}

$remote = [AutoMas.RemoteDisplayTiming]::IsRemote()
$refresh = $null
$compose = $null
if ($remote) {
    $rates = [AutoMas.RemoteDisplayTiming]::Read()
    $refresh = [Math]::Round($rates[0], 3)
    $compose = [Math]::Round($rates[1], 3)
}

[pscustomobject]@{
    Changed = $changed
    RequestedHz = $requested
    InRemoteSession = $remote
    CurrentRefreshHz = $refresh
    CurrentCompositionHz = $compose
    Hint = if ($changed) {
        '任务空闲后释放并重连分身画面，再在分身内运行 Status 核验。'
    } elseif (-not $remote) {
        '当前是本机桌面。请在分身内运行 Status 查看实际刷新率。'
    } elseif ($null -ne $requested -and ([Math]::Abs($refresh - $requested) -gt 0.1 -or [Math]::Abs($compose - $requested) -gt 0.1)) {
        '当前显示或合成率与请求值不一致。请检查是否已重连以及驱动是否支持。'
    } else {
        '读数仅代表当前远程桌面的显示和合成节奏。'
    }
}
