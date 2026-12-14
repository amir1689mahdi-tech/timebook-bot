$ErrorActionPreference = 'Stop'
Unregister-ScheduledTask -TaskName 'TimeBook Windows Agent' -Confirm:$false -ErrorAction SilentlyContinue
Write-Host 'TimeBook Windows Agent scheduled task removed.'
