# Habilita Escritorio remoto SOLO para la Raspberry Pi (sus IPs de LAN y Tailscale). Ejecutar elevado.
# Uso: rdp-setup.ps1 -Allow 192.168.1.10,100.64.1.2
param([Parameter(Mandatory)][string[]]$Allow)
$ErrorActionPreference = 'Stop'
Set-ItemProperty 'HKLM:\System\CurrentControlSet\Control\Terminal Server' -Name fDenyTSConnections -Value 0
Set-ItemProperty 'HKLM:\System\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp' -Name UserAuthentication -Value 1
Disable-NetFirewallRule -DisplayGroup 'Remote Desktop' -ErrorAction SilentlyContinue
Get-NetFirewallRule -DisplayName 'PcRemote RDP (solo RPi)' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName 'PcRemote RDP (solo RPi)' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 3389 `
  -RemoteAddress $Allow -Profile Any | Out-Null
"OK rdp" | Out-File "$env:LOCALAPPDATA\PcRemote\rdp-setup.log" -Encoding utf8
