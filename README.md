# lan-lazarus

Panel web que corre en una Raspberry Pi. Muestra qué PCs de la LAN están encendidos, los enciende con Wake-on-LAN y los apaga. Incluye un panel opcional para Windows. Usa solo la librería estándar de Python.

![Panel de la Raspberry Pi](docs/lan-light.png)

| Buscar en la red | Apagar |
|---|---|
| ![Buscar en la red](docs/scan-dark.png) | ![Apagar](docs/shutdown-light.png) |

## Raspberry Pi (`app.py`)

- Lista de PCs con su estado (ping y puertos 22/445/3389/135). El sistema se deduce del TTL del ping: 64 es Linux y 128 es Windows.
- **Encender:** envía un paquete mágico de Wake-on-LAN.
- **Apagar:**
  - con el panel de Windows, si está instalado;
  - por `ssh` + `sudo` en Linux;
  - con `net rpc shutdown` en Windows sin panel.
- **Buscar en la red:** hace ping a la `/24`, lee la tabla ARP y permite agregar los equipos encontrados.
- **Iniciar sesión en Windows** por RDP sin pantalla (`xvfb-run xfreerdp`), para que arranque el panel de Windows después de encender el PC.
- Las contraseñas se piden en cada uso y no se guardan.

Requisitos: `python3`. Opcionales: `samba-common-bin` (para `net rpc shutdown`), `xvfb` y `freerdp2-x11` (para el inicio de sesión por RDP).

```bash
echo 'RPI_HOST=mi-raspberry' > deploy.env
./install.sh
```

Se instala en `/opt/rpi-wol` como el servicio `rpi-wol` en el puerto 8080. La lista de PCs se guarda en `/var/lib/rpi-wol/pcs.json` y el registro del panel en `/var/lib/rpi-wol/events.jsonl` (últimos 1000 eventos; al llenarse rota a `events.jsonl.1`). El detalle completo queda en el journal: `journalctl -u rpi-wol`. Si tu red no es `192.168.1.0/24`, cambia `LAN_CIDR` en `rpi-wol.service`. Por defecto escucha solo en la IP de Tailscale (`BIND=tailscale`); con `BIND=0.0.0.0` también queda abierto a la LAN.

## Windows (`windows/`, opcional)

![Panel del PC](docs/panel-light.png)

- Lista los puertos en escucha, incluidos los de WSL. Puede abrirlos, exponer a Tailscale los que solo escuchan en `localhost` y detener el proceso.
- Ejecuta los accesos directos del escritorio.
- Apagar, reiniciar y cancelar.

Se instala desde WSL. Esto crea una regla de firewall y una tarea programada al iniciar sesión, y pide permisos de administrador:

```bash
./windows/install.sh --setup
```

Configuración opcional en `%LOCALAPPDATA%\PcRemote\config.json`:

```json
{ "bind_ip": "100.x.y.z", "port": 8090, "rpi_url": "http://100.a.b.c:8080/" }
```

El panel solo escucha en la IP de Tailscale. Si usas ACLs en Tailscale, la Pi necesita acceso a `tcp:8090` del PC.

- `windows/rdp-setup.ps1 -Allow <ips-de-la-pi>` abre el puerto 3389 solo a la Pi. Ejecútalo como administrador.
- `check-pc.ps1` revisa la configuración de Wake-on-LAN en Windows.

## Notas

- Los paneles no tienen login. Están pensados para usarse solo a través de Tailscale.
- Wake-on-LAN también tiene que estar activado en la BIOS.

## Licencia

MIT
