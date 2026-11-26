# Valida en Windows que el PC está listo para Wake-on-LAN.
# Uso: powershell -ExecutionPolicy Bypass -File check-pc.ps1   (admin para ver todo)
$ErrorActionPreference = 'SilentlyContinue'
$nic = Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Where-Object MediaType -eq '802.3' | Select-Object -First 1
if (-not $nic) { Write-Host "[X] No hay adaptador Ethernet cableado activo (WoL necesita cable)" -ForegroundColor Red; exit 1 }
$ip = (Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4).IPAddress
Write-Host "Adaptador: $($nic.Name) ($($nic.InterfaceDescription))"
Write-Host "MAC: $($nic.MacAddress)  IP: $ip"

function Check($ok, $msg, $fix) {
  if ($ok) { Write-Host "[OK] $msg" -ForegroundColor Green } else { Write-Host "[X] $msg -> $fix" -ForegroundColor Yellow }
}
$adv = Get-NetAdapterAdvancedProperty -Name $nic.Name
$magic = $adv | Where-Object DisplayName -match 'Magic Packet'
Check ($magic.DisplayValue -match 'Enabled|Habilitado') "Wake on Magic Packet" "Activalo en propiedades avanzadas del adaptador"
$sd = $adv | Where-Object DisplayName -match 'Shutdown Wake'
if ($sd) { Check ($sd.DisplayValue -match 'Enabled|Habilitado') "Shutdown Wake-On-Lan" "Activalo para despertar desde apagado (S5)" }
$eee = $adv | Where-Object DisplayName -match 'Energy Efficient|Green Ethernet'
if ($eee) { Check ($eee.DisplayValue -notmatch 'Enabled|Habilitado') "Energy Efficient Ethernet desactivado" "Desactivalo si WoL falla" }
$pm = Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceWakeEnable | Where-Object InstanceName -like "*$($nic.PnPDeviceID.Split('\')[-1])*"
if ($pm) { Check $pm.Enable "Permitir que el dispositivo active el equipo" "Administrador de dispositivos > Admin. de energia" }
$fast = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power').HiberbootEnabled
Check ($fast -ne 1) "Inicio rapido desactivado" "powercfg /h off o Opciones de energia"
$icmp = Get-NetFirewallRule -DisplayName 'File and Printer Sharing (Echo Request - ICMPv4-In)' | Where-Object { $_.Enabled -eq 'True' }
Check ([bool]$icmp) "Ping (ICMPv4) permitido en firewall" "Enable-NetFirewallRule -DisplayName 'File and Printer Sharing (Echo Request - ICMPv4-In)'"
Write-Host "`nRecuerda: activar 'Wake on LAN / Power On by PCI-E' en la BIOS."
