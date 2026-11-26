# Instala PcRemote: regla de firewall (solo Tailscale) + tarea programada al iniciar sesión.
# Ejecutar elevado (admin). Los archivos ya deben estar en %LOCALAPPDATA%\PcRemote.
param([string]$Dir = "$env:LOCALAPPDATA\PcRemote", [string]$User = "$env:USERDOMAIN\$env:USERNAME")
$ErrorActionPreference = 'Stop'
$py = (& py -3 -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))").Trim()
if (-not (Test-Path $py)) { throw "No se encontró pythonw.exe" }

Get-NetFirewallRule -DisplayName 'PcRemote (Tailscale)' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName 'PcRemote (Tailscale)' -Direction Inbound -Action Allow -Protocol TCP `
  -Program $py -RemoteAddress 100.64.0.0/10 -Profile Any | Out-Null

$act = New-ScheduledTaskAction -Execute $py -Argument "`"$Dir\pc_remote.py`"" -WorkingDirectory $Dir
$trg = New-ScheduledTaskTrigger -AtLogOn -User $User
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$pri = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'PcRemote' -Action $act -Trigger $trg -Settings $set -Principal $pri -Force | Out-Null
Start-ScheduledTask -TaskName 'PcRemote'
"OK $py" | Out-File "$Dir\setup.log" -Encoding utf8
