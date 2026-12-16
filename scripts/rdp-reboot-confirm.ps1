# 必须在主桌面运行；关闭窗口等同取消，不提前安排系统重启。
param([int]$LogoffSession = -1)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$form = New-Object Windows.Forms.Form
$logoff = $LogoffSession -gt 0
$form.Text = if ($logoff) { 'AUTO-MAS 强制注销桌面分身' } else { 'AUTO-MAS 恢复失败' }
$form.ClientSize = New-Object Drawing.Size(500, 195)
$form.StartPosition = 'CenterScreen'
$form.TopMost = $true
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$label = New-Object Windows.Forms.Label
$label.Location = New-Object Drawing.Point(20, 20)
$label.Size = New-Object Drawing.Size(460, 108)
$confirm = New-Object Windows.Forms.Button
$confirm.Text = if ($logoff) { '是，强制注销' } else { '确认，立即重启' }
$confirm.Location = New-Object Drawing.Point(90, 143)
$confirm.Size = New-Object Drawing.Size(140, 32)
$cancel = New-Object Windows.Forms.Button
$cancel.Text = if ($logoff) { '否，等待自行退出' } else { '取消重启' }
$cancel.Location = New-Object Drawing.Point(250, 143)
$cancel.Size = New-Object Drawing.Size(120, 32)
$confirm.Add_Click({ $form.DialogResult = [Windows.Forms.DialogResult]::OK; $form.Close() })
$cancel.Add_Click({ $form.DialogResult = [Windows.Forms.DialogResult]::Cancel; $form.Close() })
$form.CancelButton = $cancel
$form.AcceptButton = $confirm
$form.Controls.AddRange(@($label, $confirm, $cancel))
$clock = New-Object Diagnostics.Stopwatch
$timer = New-Object Windows.Forms.Timer
$timer.Interval = 200
$updateCountdown = {
    $seconds = [Math]::Max(0, 60 - [int][Math]::Floor($clock.Elapsed.TotalSeconds))
    if ($logoff) {
        $label.Text = "桌面分身会话 $LogoffSession 仍存在。是否强制注销？$seconds 秒后默认选择「是」。`r`n注销会关闭该会话内的程序。选择「否」将等待它自行退出。`r`n30 分钟内未重建，将备份配置、清理运行记录并重启 MASS。"
    } else {
        $label.Text = "桌面恢复失败，$seconds 秒后将自动重启电脑。`r`n未保存的其他程序内容可能丢失。`r`n取消后将尝试备份配置、清理运行记录并单独重启 MASS。"
    }
    if ($seconds -eq 0) { $form.DialogResult = [Windows.Forms.DialogResult]::OK; $form.Close() }
}
& $updateCountdown
$timer.Add_Tick($updateCountdown)
$form.Add_Shown({ $clock.Start(); $timer.Start() })
try { $result = $form.ShowDialog() }
finally { $timer.Stop(); $timer.Dispose(); $form.Dispose() }
if ($result -eq [Windows.Forms.DialogResult]::OK) { exit 0 }
exit 2
