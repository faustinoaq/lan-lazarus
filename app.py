#!/usr/bin/env python3
"""Wake-on-LAN y estado de varios PCs de la LAN. Solo librería estándar.

La lista de PCs vive en $STATE_DIRECTORY/pcs.json (systemd StateDirectory=rpi-wol).
Las contraseñas (RDP, SSH, RPC) se piden en cada uso y no se guardan nunca.
"""
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# BIND=tailscale escucha solo en la IPv4 de Tailscale (no accesible desde la LAN).
BIND = os.environ.get("BIND", "tailscale")
PORT = int(os.environ.get("PORT", "8080"))
LAN = os.environ.get("LAN_CIDR", "192.168.1.0/24")
DEFAULT_BCAST = str(ipaddress.ip_network(LAN, strict=False).broadcast_address)
TCP_PORTS = [int(p) for p in os.environ.get("CHECK_TCP_PORTS", "22,445,3389,135").split(",") if p]
LOGIN_TIMEOUT = int(os.environ.get("LOGIN_TIMEOUT", "90"))
POLL = float(os.environ.get("POLL_SECONDS", "4"))

STATIC = Path(__file__).resolve().parent / "static"
STATE = Path(os.environ.get("STATE_DIRECTORY", Path(__file__).resolve().parent / "state"))
STATE.mkdir(parents=True, exist_ok=True)
PCS_FILE = STATE / "pcs.json"
KNOWN_HOSTS = STATE / "known_hosts"
EVENTS_FILE = STATE / "events.jsonl"   # registro del panel; rota a events.jsonl.1
EVENTS_MAX = int(os.environ.get("EVENTS_MAX", "1000"))

# Equipos iniciales opcionales (solo si aún no existe pcs.json): JSON en $SEED_FILE
SEED_FILE = os.environ.get("SEED_FILE", "")
SEED = json.loads(Path(SEED_FILE).read_text()) if SEED_FILE and Path(SEED_FILE).exists() else []

_lock = threading.RLock()
_pcs: list[dict] = []
_status: dict[str, dict] = {}       # id -> último estado
_wake: dict[str, str] = {}          # id -> hora del último WoL
_login: dict[str, dict] = {}        # id -> {state, msg, at}
_shut: dict[str, dict] = {}         # id -> {state, msg, at}
_scan = {"state": "idle", "at": None, "hosts": []}
_events: deque = deque(maxlen=EVENTS_MAX)   # registro visible en el panel (los últimos EVENTS_MAX)
_ev_lock = threading.Lock()
_ev_lines = 0                               # líneas en EVENTS_FILE (para rotar)

MAC_RE = re.compile(r"^([0-9A-F]{2}[:-]){5}[0-9A-F]{2}$|^[0-9A-F]{12}$")
USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@-]{0,63}$")


def now():
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- persistencia
def norm_mac(mac: str) -> str:
    h = re.sub(r"[^0-9A-Fa-f]", "", mac or "").upper()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2)) if len(h) == 12 else ""


def clean_pc(d: dict, pid: str | None = None) -> dict:
    """Valida y normaliza un PC venido del formulario. Lanza ValueError con un mensaje legible."""
    name = str(d.get("name") or "").strip()[:40]
    if not name:
        raise ValueError("falta el nombre")
    try:
        ip = str(ipaddress.IPv4Address(str(d.get("ip") or "").strip()))
    except ValueError:
        raise ValueError("IP inválida")
    mac = str(d.get("mac") or "").strip()
    if mac and not MAC_RE.match(mac.upper()):
        raise ValueError("MAC inválida (formato AA:BB:CC:DD:EE:FF)")
    bc = str(d.get("broadcast") or "").strip()
    if bc:
        try:
            bc = str(ipaddress.IPv4Address(bc))
        except ValueError:
            raise ValueError("broadcast inválido")
    panel = str(d.get("panel_url") or "").strip()
    if panel and not re.match(r"^https?://[^\s/]+(/\S*)?$", panel):
        raise ValueError("URL del panel inválida (http://…)")
    if panel and not panel.endswith("/"):
        panel += "/"
    out = {"id": pid or d.get("id") or secrets.token_hex(4), "name": name, "ip": ip, "mac": norm_mac(mac),
           "broadcast": bc, "panel_url": panel}
    for k in ("user", "rdp_user", "rdp_domain"):
        v = str(d.get(k) or "").strip()
        if v and not USER_RE.match(v):
            raise ValueError(f"valor inválido en {k}")
        out[k] = v
    out["note"] = str(d.get("note") or "").strip()[:120]
    return out


def save():
    tmp = PCS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_pcs, indent=2, ensure_ascii=False))
    tmp.replace(PCS_FILE)


def load():
    global _pcs
    if PCS_FILE.exists():
        _pcs = [clean_pc(p, p.get("id")) for p in json.loads(PCS_FILE.read_text())]
    else:
        _pcs = [clean_pc(p) for p in SEED]
        save()


def load_events():
    """Carga los últimos EVENTS_MAX eventos de events.jsonl.1 + events.jsonl."""
    global _ev_lines
    for f in (EVENTS_FILE.with_name(EVENTS_FILE.name + ".1"), EVENTS_FILE):
        try:
            lines = f.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                _events.append(json.loads(line))
            except ValueError:
                pass
        if f == EVENTS_FILE:
            _ev_lines = len(lines)


def event(msg: str, pc: dict | None = None, level: str = "info"):
    """Añade una línea al registro del panel (persistente) y al journal de systemd.
    Nunca pasar contraseñas aquí."""
    global _ev_lines
    e = {"id": 0, "at": now(), "level": level,
         "pc": pc["name"] if pc else "", "msg": msg}
    print(f"[{level}] {e['pc'] + ': ' if e['pc'] else ''}{msg}", flush=True)
    with _ev_lock:
        e["id"] = (_events[-1]["id"] + 1) if _events else 1
        _events.append(e)
        try:
            if _ev_lines >= EVENTS_MAX:  # rotación: el actual pasa a .1 (se pierde el .1 anterior)
                EVENTS_FILE.replace(EVENTS_FILE.with_name(EVENTS_FILE.name + ".1"))
                _ev_lines = 0
            with EVENTS_FILE.open("a") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
            _ev_lines += 1
        except OSError as err:
            print(f"no se pudo escribir {EVENTS_FILE}: {err}", flush=True)


def get_pc(pid) -> dict | None:
    with _lock:
        return next((p for p in _pcs if p["id"] == pid), None)


# ---------------------------------------------------------------- red
def magic_packet(mac: str) -> bytes:
    h = norm_mac(mac).replace(":", "")
    if len(h) != 12:
        raise ValueError(f"MAC inválida: {mac}")
    return b"\xff" * 6 + bytes.fromhex(h) * 16


def send_wol(mac: str, bcast: str) -> int:
    pkt, sent = magic_packet(mac), 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for addr in {bcast or DEFAULT_BCAST, "255.255.255.255"}:
            for port in (9, 7):
                for _ in range(3):
                    s.sendto(pkt, (addr, port))
                    sent += 1
    return sent


def ping(ip: str):
    """-> (latencia_ms, ttl) o (None, None)"""
    t0 = time.monotonic()
    try:
        r = subprocess.run(["ping", "-n", "-c", "1", "-W", "1", ip], capture_output=True, text=True, timeout=3)
        if r.returncode == 0:
            m = re.search(r"ttl=(\d+)", r.stdout)
            return round((time.monotonic() - t0) * 1000), int(m.group(1)) if m else None
    except Exception:
        pass
    return None, None


def port_open(ip: str, port: int, timeout=0.6) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def os_hint(ttl, ports: set) -> str:
    # TTL inicial: Linux/macOS 64, Windows 128 (el router no resta saltos en la misma LAN)
    if ttl:
        if ttl <= 64:
            return "linux"
        if ttl <= 128:
            return "windows"
    if ports & {445, 135, 3389}:
        return "windows"
    if 22 in ports:
        return "linux"
    return ""


def panel_up(url: str) -> bool:
    if not url:
        return False
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/info", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def check(pc: dict) -> dict:
    lat, ttl = ping(pc["ip"])
    with ThreadPoolExecutor(len(TCP_PORTS)) as ex:
        res = dict(zip(TCP_PORTS, ex.map(lambda p: port_open(pc["ip"], p), TCP_PORTS)))
    ports = {p for p, ok in res.items() if ok}
    online = lat is not None or bool(ports)
    method = "icmp" if lat is not None else (f"tcp/{min(ports)}" if ports else None)
    osn = os_hint(ttl, ports) if online else ""
    panel = online and panel_up(pc.get("panel_url"))
    # métodos de apagado disponibles ahora mismo
    shut = []
    if panel:
        shut.append("panel")
    if online and 22 in ports and osn != "windows":
        shut.append("ssh")
    if online and 445 in ports and osn == "windows":
        shut.append("rpc")
    return {"online": online, "method": method, "latency_ms": lat, "ttl": ttl, "os": osn,
            "ports": sorted(ports), "panel": panel, "shutdown": shut, "checked_at": now()}


def poller():
    while True:
        with _lock:
            pcs = list(_pcs)
        if pcs:
            with ThreadPoolExecutor(min(16, len(pcs))) as ex:
                for pc, st in zip(pcs, ex.map(check, pcs)):
                    prev = _status.get(pc["id"])
                    _status[pc["id"]] = st
                    if prev and prev["online"] != st["online"] and get_pc(pc["id"]):
                        event("encendido (responde en la red)" if st["online"] else "apagado (ya no responde)", pc)
        time.sleep(POLL)


# ---------------------------------------------------------------- acciones
def rdp_login(pc: dict, password: str):
    """Abre una sesión RDP sin pantalla (Xvfb) para que Windows inicie sesión, espera a que el
    panel del PC responda y desconecta: la sesión queda viva pero bloqueada/desconectada."""
    L = _login[pc["id"]] = {"state": "running", "msg": "conectando por RDP…", "at": now()}
    cmd = ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24", "xfreerdp", f"/v:{pc['ip']}",
           f"/u:{pc['rdp_user']}", f"/d:{pc.get('rdp_domain') or ''}", "/from-stdin:force", "/cert:ignore",
           "/sec:nla", "/size:1280x720", "-wallpaper", "/log-level:ERROR"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    out = []
    threading.Thread(target=lambda: out.extend(l.decode("utf-8", "replace") for l in proc.stdout),
                     daemon=True).start()
    try:
        proc.stdin.write((password + "\n").encode())
        proc.stdin.close()
    except OSError:
        pass
    password = None
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < LOGIN_TIMEOUT:
            time.sleep(2)
            if panel_up(pc["panel_url"]):
                L.update(state="ok", msg="sesión iniciada; panel del PC activo")
                time.sleep(4)
                return
            if proc.poll() is not None:
                txt = "".join(out)
                if "LOGON_FAILURE" in txt or "AUTHENTICATION" in txt:
                    msg = "contraseña incorrecta"
                elif "ACCOUNT_RESTRICTION" in txt or "PASSWORD_MUST_CHANGE" in txt:
                    msg = "Windows rechazó la cuenta (¿sin contraseña?)"
                else:
                    msg = "RDP se cerró: " + (txt.strip().splitlines() or ["sin detalle"])[-1][-160:]
                L.update(state="error", msg=msg)
                print("login error:", txt[-800:], flush=True)  # detalle solo en el journal
                return
            L["msg"] = f"esperando al panel del PC ({int(time.monotonic() - t0)} s)…"
        L.update(state="error", msg="tiempo agotado esperando al panel del PC")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
        event(f"inicio de sesión RDP: {L['msg']}", pc, "info" if L["state"] == "ok" else "error")


ASKPASS = Path("/tmp/rpi-wol-askpass.sh")


def _askpass() -> str:
    if not ASKPASS.exists():
        ASKPASS.write_text('#!/bin/sh\nprintf "%s\\n" "$RPIWOL_PW"\n')
        ASKPASS.chmod(0o700)
    return str(ASKPASS)


def shutdown_ssh(pc: dict, user: str, password: str) -> tuple[bool, str]:
    """ssh con contraseña (vía SSH_ASKPASS, nunca en la línea de comandos) + sudo -S."""
    env = dict(os.environ, SSH_ASKPASS=_askpass(), SSH_ASKPASS_REQUIRE="force", DISPLAY=":0",
               RPIWOL_PW=password)
    cmd = ["ssh", "-o", "BatchMode=no", "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1",
           "-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "ConnectTimeout=6",
           "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
           "-l", user, pc["ip"], "--", "sudo -S -p '' systemctl poweroff"]
    try:
        r = subprocess.run(cmd, input=password + "\n", capture_output=True, text=True, env=env, timeout=25)
    except subprocess.TimeoutExpired:
        return False, "ssh no respondió a tiempo"
    err = (r.stderr or "").strip()
    # poweroff cierra la conexión: 255 con "closed by remote host" también es éxito
    if r.returncode == 0 or "closed by remote host" in err or "Connection to" in err and "closed" in err:
        return True, "orden de apagado enviada por SSH"
    if "Permission denied" in err:
        return False, "usuario o contraseña incorrectos"
    if "incorrect password" in err or "sudo:" in err:
        return False, "sudo rechazó la contraseña"
    if "REMOTE HOST IDENTIFICATION HAS CHANGED" in err:
        return False, "la clave SSH del equipo cambió (¿otro sistema en el dual boot?)"
    return False, (err.splitlines() or ["ssh falló"])[-1][-160:]


def shutdown_rpc(pc: dict, user: str, password: str) -> tuple[bool, str]:
    """Windows sin panel: InitiateSystemShutdown por RPC/SMB (net rpc). La contraseña va por $PASSWD."""
    env = dict(os.environ, PASSWD=password)
    cmd = ["net", "rpc", "shutdown", "-I", pc["ip"], "-U", user, "-f", "-t", "5", "-C", "Apagado desde la Raspberry Pi"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=25)
    except subprocess.TimeoutExpired:
        return False, "RPC no respondió a tiempo"
    txt = (r.stdout + r.stderr).strip()
    if r.returncode == 0 and "failed" not in txt.lower():
        return True, "orden de apagado enviada por RPC"
    if "LOGON_FAILURE" in txt:
        return False, "usuario o contraseña incorrectos"
    if "ACCESS_DENIED" in txt:
        return False, ("Windows denegó el acceso: con cuentas locales hace falta "
                       "LocalAccountTokenFilterPolicy=1, o usa el panel del PC")
    return False, (txt.splitlines() or ["net rpc falló"])[-1][-160:]


def shutdown_panel(pc: dict) -> tuple[bool, str]:
    req = urllib.request.Request(pc["panel_url"].rstrip("/") + "/api/power", method="POST",
                                 data=json.dumps({"action": "shutdown"}).encode(),
                                 headers={"X-Requested-With": "pc-remote", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            j = json.loads(r.read() or b"{}")
            return bool(j.get("ok")), "el panel apagará el PC en 5 s" if j.get("ok") else j.get("error", "error")
    except Exception as e:
        return False, f"el panel no respondió: {e}"


# ---------------------------------------------------------------- descubrimiento
def arp_table() -> dict:
    out = {}
    try:
        for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
            f = line.split()
            if len(f) >= 4 and f[3] != "00:00:00:00:00:00" and f[2] != "0x0":
                out[f[0]] = f[3].upper()
    except OSError:
        pass
    return out


def own_ips() -> set:
    try:
        r = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True, timeout=3)
        return set(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", r.stdout))
    except Exception:
        return set()


def nb_name(ip: str) -> str:
    try:
        r = subprocess.run(["nmblookup", "-A", ip], capture_output=True, text=True, timeout=3)
        m = re.search(r"^\s+(\S+)\s+<00>\s+-\s+[^<]*<ACTIVE>", r.stdout, re.M)
        return m.group(1) if m else ""
    except Exception:
        return ""


def rdns(ip: str) -> str:
    try:
        return socket.gethostbyaddr(ip)[0]
    except Exception:
        return ""


def scan():
    _scan.update(state="running", at=now())
    try:
        net = ipaddress.ip_network(LAN, strict=False)
        hosts = [str(h) for h in net.hosts()]
        with ThreadPoolExecutor(64) as ex:
            pings = dict(zip(hosts, ex.map(ping, hosts)))
        arp = arp_table()
        mine = own_ips()
        alive = [h for h in hosts if (pings[h][0] is not None or h in arp) and h not in mine]
        with ThreadPoolExecutor(32) as ex:
            names = dict(zip(alive, ex.map(lambda h: nb_name(h) or rdns(h), alive)))
            portsets = dict(zip(alive, ex.map(
                lambda h: {p for p in (22, 445, 3389, 80) if port_open(h, p, 0.4)}, alive)))
        with _lock:
            known = {p["ip"]: p["id"] for p in _pcs}
            kmac = {p["mac"]: p["id"] for p in _pcs if p["mac"]}
        res = []
        for h in alive:
            mac = arp.get(h, "")
            res.append({"ip": h, "mac": mac, "name": names[h], "ttl": pings[h][1],
                        "os": os_hint(pings[h][1], portsets[h]), "ports": sorted(portsets[h]),
                        "known": known.get(h) or kmac.get(mac)})
        res.sort(key=lambda r: tuple(int(x) for x in r["ip"].split(".")))
        _scan.update(state="done", hosts=res, at=now())
    except Exception as e:
        _scan.update(state="error", hosts=[], msg=str(e))


# ---------------------------------------------------------------- HTTP
def snapshot() -> dict:
    with _lock:
        pcs = [dict(p) for p in _pcs]
    for p in pcs:
        p["status"] = _status.get(p["id"])
        p["last_wake"] = _wake.get(p["id"])
        p["login"] = _login.get(p["id"], {"state": "idle", "msg": ""})
        p["shutdown_job"] = _shut.get(p["id"])
    return {"pcs": pcs, "lan": LAN, "time": now(), "events_rev": _events[-1]["id"] if _events else 0}


class Handler(BaseHTTPRequestHandler):
    server_version = "rpi-wol/2.0"

    def log_message(self, fmt, *args):
        if not any(x in (args[0] if args else "") for x in ("GET /api/pcs", "GET /api/scan", "GET /api/events")):
            print(f"{self.client_address[0]} {fmt % args}", flush=True)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/pcs":
            self._send(200, snapshot())
        elif self.path == "/api/scan":
            self._send(200, _scan)
        elif self.path == "/api/events":  # más reciente primero
            self._send(200, {"events": list(reversed(_events))})
        elif self.path == "/healthz":
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        # Evita disparos desde formularios de otros sitios (CSRF simple)
        if self.headers.get("X-Requested-With") != "rpi-wol":
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"ok": False, "error": "JSON inválido"})
        try:
            return self.route(body)
        except ValueError as e:
            acc = {"/api/wake": "encender", "/api/shutdown": "apagar", "/api/login": "iniciar sesión"}.get(self.path)
            if acc:
                event(f"no se pudo {acc}: {e}", get_pc(body.get("id")), "error")
            return self._send(400, {"ok": False, "error": str(e)})
        except Exception as e:
            event(f"error interno en {self.path}: {e!r}", None, "error")
            return self._send(500, {"ok": False, "error": str(e)})

    def route(self, body):
        path = self.path
        if path == "/api/scan":
            if _scan["state"] != "running":
                threading.Thread(target=scan, daemon=True).start()
            return self._send(200, {"ok": True})
        if path == "/api/pcs/save":
            pid = body.get("id")
            with _lock:
                if pid and not get_pc(pid):
                    return self._send(404, {"ok": False, "error": "no existe"})
                pc = clean_pc(body, pid)
                if any(p["ip"] == pc["ip"] and p["id"] != pc["id"] for p in _pcs):
                    raise ValueError(f"ya hay un equipo con la IP {pc['ip']}")
                if pid:
                    _pcs[:] = [pc if p["id"] == pid else p for p in _pcs]
                else:
                    _pcs.append(pc)
                save()
            _status[pc["id"]] = check(pc)
            event(f"{'editado' if pid else 'agregado'} ({pc['ip']})", pc)
            return self._send(200, {"ok": True, "id": pc["id"]})

        pc = get_pc(body.get("id"))
        if not pc:
            return self._send(404, {"ok": False, "error": "equipo no encontrado"})

        if path == "/api/pcs/delete":
            with _lock:
                _pcs[:] = [p for p in _pcs if p["id"] != pc["id"]]
                save()
            for d in (_status, _wake, _login, _shut):
                d.pop(pc["id"], None)
            event("quitado de la lista", pc)
            return self._send(200, {"ok": True})

        if path == "/api/wake":
            if not pc["mac"]:
                raise ValueError("este equipo no tiene MAC; edítalo para poder encenderlo")
            n = send_wol(pc["mac"], pc["broadcast"])
            _wake[pc["id"]] = now()
            event(f"paquete mágico enviado a {pc['mac']} ({n} paquetes)", pc)
            return self._send(200, {"ok": True, "packets": n, "at": _wake[pc["id"]]})

        if path == "/api/login":
            pw = body.get("password") or ""
            if not (pc["rdp_user"] and pc["panel_url"]):
                raise ValueError("este equipo no tiene inicio de sesión remoto configurado")
            if not pw:
                raise ValueError("falta la contraseña")
            if _login.get(pc["id"], {}).get("state") == "running":
                return self._send(409, {"ok": False, "error": "ya hay un inicio de sesión en curso"})
            if panel_up(pc["panel_url"]):
                return self._send(409, {"ok": False, "error": "ya hay una sesión iniciada"})
            event(f"iniciando sesión en Windows por RDP como {pc['rdp_user']}", pc)
            threading.Thread(target=rdp_login, args=(pc, pw), daemon=True).start()
            return self._send(200, {"ok": True})

        if path == "/api/shutdown":
            st = _status.get(pc["id"]) or check(pc)
            method = body.get("method") or (st["shutdown"] or [None])[0]
            if not st["online"]:
                raise ValueError("el equipo ya está apagado")
            if method not in st["shutdown"]:
                raise ValueError("no hay forma de apagar este equipo ahora "
                                 "(ni panel, ni SSH abierto, ni SMB/RPC de Windows)")
            if method == "panel":
                ok, msg = shutdown_panel(pc)
            else:
                user = str(body.get("user") or pc["user"] or "").strip()
                pw = body.get("password") or ""
                if not USER_RE.match(user):
                    raise ValueError("usuario inválido")
                if not pw:
                    raise ValueError("falta la contraseña")
                ok, msg = (shutdown_ssh if method == "ssh" else shutdown_rpc)(pc, user, pw)
                pw = None
            _shut[pc["id"]] = {"state": "ok" if ok else "error", "msg": msg, "method": method, "at": now()}
            event(f"apagar por {method}: {msg}", pc, "info" if ok else "error")
            return self._send(200 if ok else 502, {"ok": ok, "msg": msg, "error": None if ok else msg})

        return self._send(404, {"ok": False, "error": "not found"})


if __name__ == "__main__":
    load()
    load_events()
    event(f"servicio iniciado ({len(_pcs)} equipos)")
    threading.Thread(target=poller, daemon=True).start()
    while True:  # al arrancar, Tailscale puede tardar en tener IP
        ip = BIND
        try:
            if ip == "tailscale":
                ip = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True,
                                    timeout=10).stdout.split()[0]
            srv = ThreadingHTTPServer((ip, PORT), Handler)
        except Exception as e:
            print(f"no se pudo escuchar en {ip}:{PORT} ({e}); reintento en 5 s", flush=True)
            time.sleep(5)
            continue
        print(f"rpi-wol escuchando en {ip}:{PORT}; {len(_pcs)} equipos en {PCS_FILE}", flush=True)
        srv.serve_forever()
