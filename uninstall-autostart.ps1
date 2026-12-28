# Stops the background bot and removes the logon task created by install-autostart.ps1.
#
#   powershell -ExecutionPolicy Bypass -File .\uninstall-autostart.ps1
$taskName = "SMC15mTelegramBot"

$task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Task '$taskName' removed."
} else {
    Write-Host "Task '$taskName' was not registered."
}

# stop any background --loop process left over from this folder
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'smc_bot\.py' -and $_.CommandLine -match '--loop' } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped background bot PID $($_.ProcessId)."
    }

Write-Host "Done. Check with: python smc_bot.py --status"
