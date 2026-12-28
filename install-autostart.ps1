# Registers a Windows Scheduled Task that starts the bot in the background (no window)
# at every logon, and starts it right now. Logs go to bot.log in this folder.
#
#   powershell -ExecutionPolicy Bypass -File .\install-autostart.ps1
#
# Re-running is safe: the task is replaced and the single-instance lock prevents duplicates.
# Remove it again with .\uninstall-autostart.ps1
$ErrorActionPreference = "Stop"

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$bot = Join-Path $dir "smc_bot.py"
if (-not (Test-Path $bot)) { throw "smc_bot.py not found in $dir" }
if (-not (Test-Path (Join-Path $dir ".env"))) { Write-Host "WARNING: no .env in $dir - have you saved TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID?" }

$python = (Get-Command python -ErrorAction Stop).Source
$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found next to $python" }

$taskName = "SMC15mTelegramBot"
$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$bot`" --loop" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -User $me `
    -Description "SMC 15m strategy -> Telegram alerts (Yahoo Finance + Telegram). Scans 30s after every 15m candle close." `
    -Force | Out-Null

Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 5

$task = Get-ScheduledTask -TaskName $taskName
Write-Host "Task '$taskName' registered: state=$($task.State) | starts at logon as $me"
Write-Host "Check it now:  python smc_bot.py --status"
Write-Host "Log file:      $(Join-Path $dir 'bot.log')"
Write-Host "Stop/remove:   powershell -ExecutionPolicy Bypass -File .\uninstall-autostart.ps1"
