#!/usr/bin/env bash
# Copia PcRemote a %LOCALAPPDATA%\PcRemote y (si --setup) registra firewall + tarea (pide UAC).
set -euo pipefail
cd "$(dirname "$0")"
WIN_DIR="$(cmd.exe /c "echo %LOCALAPPDATA%" 2>/dev/null | tr -d '\r')\\PcRemote"
DST="$(wslpath "$WIN_DIR")"
mkdir -p "$DST/static"
cp pc_remote.py desktop.ps1 listen.ps1 setup.ps1 rdp-setup.ps1 "$DST/"
cp static/index.html "$DST/static/"
if [[ "${1:-}" == "--setup" ]]; then
  powershell.exe -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','$WIN_DIR\setup.ps1'"
  cat "$DST/setup.log"
else
  # reinicia la tarea para cargar el código nuevo
  powershell.exe -NoProfile -Command "Stop-ScheduledTask PcRemote; Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | ? CommandLine -like '*pc_remote.py*' | % { Stop-Process -Id \$_.ProcessId -Force }; Start-Sleep 1; Start-ScheduledTask PcRemote"
fi
