$ErrorActionPreference = 'Stop'
$TaskName = 'TaiCaiTracker-Coverage'

$action = New-ScheduledTaskAction -Execute 'cmd.exe' `
    -Argument '/c ".venv\Scripts\python.exe -m outputs.tai_cai_tracker.cli coverage-report --days 7 >> work\logs\coverage-daily.log 2>&1"' `
    -WorkingDirectory 'D:\TaiCaiTracker'

$trigger = New-ScheduledTaskTrigger -Daily -At '09:30'

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal | Out-Null

Write-Host "Registered $TaskName"
