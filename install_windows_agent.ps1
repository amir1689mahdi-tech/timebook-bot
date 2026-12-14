$ErrorActionPreference = 'Stop'
$Project = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = (Get-Command python -ErrorAction Stop).Source
$TaskName = 'TimeBook Windows Agent'

Write-Host 'Installing Python dependencies...'
& $Python -m pip install -r (Join-Path $Project 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'pip install failed.' }

$Action = New-ScheduledTaskAction -Execute $Python -Argument "`"$(Join-Path $Project 'windows_agent.py')`"" -WorkingDirectory $Project
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Installed and started '$TaskName'. It starts automatically when this Windows user logs in."
Write-Host 'Before starting, create .env.sync beside this script using .env.sync.example and enter the server URL and secrets.'
