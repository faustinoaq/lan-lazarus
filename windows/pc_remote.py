"""PcRemote: panel web del PC por Tailscale.
Escritorio (lanzar accesos), puertos/apps web (abrir, exponer, detener) y energía.
Se ejecuta con pythonw.exe desde una tarea programada al iniciar sesión."""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
# Configuración local en config.json (no versionado), p. ej.
#   {"bind_ip": "100.x.y.z", "port": 8090, "rpi_url": "http://100.a.b.c:8080/"}
# Sin bind_ip se usa la IPv4 de Tailscale (tailscale ip -4).
CFG = {"bind_ip": "", "port": 8090, "rpi_url": ""}
if (BASE / "config.json").exists():
    CFG.update(json.loads((BASE / "config.json").read_text(encoding="utf-8")))
if not CFG["bind_ip"]:
    try:
        CFG["bind_ip"] = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.split()[0]
    except Exception:
        CFG["bind_ip"] = "127.0.0.1"
BIND_IP, PORT = CFG["bind_ip"], int(CFG["port"])
ICONS = BASE / "icons"
FWD_FILE = BASE / "forwards.json"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SKIP_PROCS = {"system", "svchost.exe", "lsass.exe", "wininit.exe", "services.exe", "spoolsv.exe", "idle", "tailscaled.exe"}

# pythonw no tiene consola: todo al log
if sys.stdout is None or not sys.stdout.isatty():
    _log = open(BASE / "server.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def ps_file(name, *args, timeout=30):
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(BASE / name), *args],
        capture_output=True, timeout=timeout, creationflags=NOWIN)
    out = r.stdout.decode("utf-8", "replace").strip()
    if not out:
        return []
    data = json.loads(out)
    return data if isinstance(data, list) else [data]


# ---------------------------------------------------------------- escritorio
_desk = {"at": 0, "items": []}


def desktop(refresh=False):
    if refresh or time.time() - _desk["at"] > 60:
        _desk["items"] = ps_file("desktop.ps1", str(ICONS))
        _desk["items"].sort(key=lambda i: (not i.get("dir"), i["name"].lower()))
        _desk["at"] = time.time()
    return _desk["items"]


# ---------------------------------------------------------------- reenvíos TCP
class Forward:
    def __init__(self, lport, thost, tport):
        self.lport, self.thost, self.tport = lport, thost, tport
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind((BIND_IP, lport))
        self.sock.listen(64)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        try:
            u = socket.create_connection((self.thost, self.tport), timeout=5)
            u.settimeout(None)
        except OSError:
            c.close()
            return
        threading.Thread(target=self._pump, args=(c, u), daemon=True).start()
        self._pump(u, c)

    @staticmethod
    def _pump(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    def close(self):
        self.sock.close()


_fwd = {}          # target_port -> Forward
_fwd_wanted = set(json.loads(FWD_FILE.read_text()) if FWD_FILE.exists() else [])
_fwd_lock = threading.Lock()


def _save_wanted():
    FWD_FILE.write_text(json.dumps(sorted(_fwd_wanted)))


def start_forward(tport, thost):
    if tport in _fwd:
        return _fwd[tport]
    candidates = [tport] + [p for p in range(tport + 10000, tport + 10050) if p < 65536]
    for lp in candidates:
        try:
            f = Forward(lp, thost, tport)
            _fwd[tport] = f
            log(f"reenvío {BIND_IP}:{lp} -> {thost}:{tport}")
            return f
        except OSError:
            continue
    raise RuntimeError("no hay puerto libre para exponer")


def stop_forward(tport):
    f = _fwd.pop(tport, None)
    if f:
        f.close()
        log(f"reenvío cerrado para {tport}")


# ---------------------------------------------------------------- puertos
def http_probe(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.6) as s:
            s.settimeout(0.8)
            s.sendall(f"GET / HTTP/1.0\r\nHost: localhost:{port}\r\nUser-Agent: PcRemote\r\n\r\n".encode())
            buf = b""
            while len(buf) < 65536:
                chunk = s.recv(8192)
                if not chunk:
                    break
                buf += chunk
                if b"</title>" in buf.lower():
                    break
    except OSError:
        return None
    if not buf.startswith(b"HTTP/"):
        return None
    status = buf.split(b"\r\n", 1)[0].decode("latin-1")
    m = re.search(rb"<title[^>]*>(.*?)</title>", buf, re.I | re.S)
    title = m.group(1).decode("utf-8", "replace").strip()[:120] if m else ""
    return {"status": status.split(" ", 1)[1] if " " in status else status, "title": title}


WSL_SKIP_ADDRS = {"127.0.0.53", "127.0.0.54", "10.255.255.254"}
WSL_SCRIPT = r"""ss -tlnpH; echo ===; for p in $(ss -tlnpH | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do printf '%s\t' "$p"; tr '\0' ' ' < /proc/$p/cmdline; echo; done"""


def wsl_rows():
    """Puertos escuchando dentro de WSL (en modo mirrored no aparecen en Windows)."""
    try:
        r = subprocess.run(["wsl.exe", "-l", "--running", "-q"], capture_output=True, timeout=5,
                           creationflags=NOWIN)
        distros = [d.strip() for d in r.stdout.decode("utf-16-le", "ignore").replace("\x00", "").splitlines()
                   if d.strip()]
    except Exception:
        return []
    rows = []
    for distro in distros:  # solo distros ya arrancadas: nunca despierta WSL
        try:
            r = subprocess.run(["wsl.exe", "-d", distro, "-e", "sh", "-c", WSL_SCRIPT], capture_output=True,
                               timeout=8, creationflags=NOWIN)
        except Exception:
            continue
        ss_part, _, cmd_part = r.stdout.decode("utf-8", "replace").partition("===")
        cmds = dict(l.split("\t", 1) for l in cmd_part.strip().splitlines() if "\t" in l)
        for line in ss_part.strip().splitlines():
            f = line.split()
            if len(f) < 4:
                continue
            addr, _, port = f[3].rpartition(":")
            addr = addr.strip("[]").split("%")[0]
            if addr == "*":
                addr = "0.0.0.0"
            if addr in WSL_SKIP_ADDRS or not port.isdigit():
                continue
            m = re.search(r'\("([^"]+)",pid=(\d+)', line)
            pid = m.group(2) if m else ""
            rows.append({"addr": addr, "port": int(port), "pid": int(pid) if pid else 0,
                         "name": m.group(1) if m else "?", "cmd": cmds.get(pid, "").strip(), "wsl": distro})
    return rows


def all_rows():
    return ps_file("listen.ps1") + wsl_rows()


def listening():
    rows = all_rows()
    own = {f.lport for f in _fwd.values()} | {PORT}
    ports = {}
    for r in rows:
        if r["port"] in own and r["pid"] == os.getpid() and not r.get("wsl"):
            continue
        p = ports.setdefault(r["port"], {"port": r["port"], "pid": r["pid"], "name": r.get("name") or "?",
                                         "cmd": r.get("cmd") or "", "addrs": set(), "wsl": r.get("wsl")})
        p["addrs"].add(r["addr"])
    out = []

    def probe(p):
        a = p["addrs"]
        if a & {"0.0.0.0", "::", "127.0.0.1"}:
            host = "127.0.0.1"
        elif "::1" in a:
            host = "::1"
        else:
            host = sorted(a)[0]
        p["probe_host"] = host
        sysproc = not p["wsl"] and (p["name"].lower() in SKIP_PROCS or p["pid"] in (0, 4))
        p["http"] = None if sysproc else http_probe(host, p["port"])

    threads = [threading.Thread(target=probe, args=(p,)) for p in ports.values()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for p in sorted(ports.values(), key=lambda x: x["port"]):
        direct = bool(p["addrs"] & {"0.0.0.0", "::", BIND_IP})
        f = _fwd.get(p["port"])
        p.update({
            "addrs": sorted(p["addrs"]),
            "system": not p["wsl"] and (p["name"].lower() in SKIP_PROCS or p["pid"] in (0, 4)),
            "reach": "red" if direct else "local",
            "url": f"http://{BIND_IP}:{p['port']}/" if direct else None,
            "forward_url": f"http://{BIND_IP}:{f.lport}/" if f else None,
            "auto": p["port"] in _fwd_wanted,
        })
        out.append(p)
    return out


def watcher():
    """Mantiene los reenvíos 'siempre exponer': abre cuando la app aparece, cierra cuando desaparece."""
    while True:
        time.sleep(6)
        if not _fwd_wanted and not _fwd:
            continue
        try:
            rows = all_rows()
            live = {}
            for r in rows:
                if r["pid"] != os.getpid() or r.get("wsl"):
                    live.setdefault(r["port"], set()).add(r["addr"])
            with _fwd_lock:
                for tp in list(_fwd):
                    if tp not in live:
                        stop_forward(tp)
                for tp in _fwd_wanted:
                    if tp in live and tp not in _fwd:
                        host = "::1" if live[tp] == {"::1"} else "127.0.0.1"
                        try:
                            start_forward(tp, host)
                        except RuntimeError as e:
                            log(f"watcher: {e}")
        except Exception as e:
            log(f"watcher error: {e}")


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "PcRemote/1.0"

    def log_message(self, fmt, *args):
        log(f"{self.client_address[0]} {fmt % args}")

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store" if "json" in ctype or "html" in ctype else "max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            html = (BASE / "static" / "index.html").read_text(encoding="utf-8")
            html = html.replace("{{RPI_URL}}", CFG["rpi_url"]).replace("{{HOST}}", socket.gethostname())
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if path == "/api/desktop":
            return self._send(200, desktop("refresh" in query))
        if path == "/api/ports":
            return self._send(200, listening())
        if path == "/api/info":
            return self._send(200, {"host": socket.gethostname(), "ip": BIND_IP, "rpi_url": CFG["rpi_url"],
                                    "time": datetime.now().isoformat(timespec="seconds")})
        m = re.fullmatch(r"/icon/([0-9A-F]{16})\.png", path)
        if m and (ICONS / f"{m.group(1)}.png").exists():
            return self._send(200, (ICONS / f"{m.group(1)}.png").read_bytes(), "image/png")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.headers.get("X-Requested-With") != "pc-remote":
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        try:
            if self.path == "/api/launch":
                item = next((i for i in desktop() if i["id"] == body.get("id")), None)
                if not item:
                    return self._send(404, {"ok": False, "error": "no encontrado"})
                os.startfile(item["file"])
                log(f"lanzado: {item['file']}")
                return self._send(200, {"ok": True, "name": item["name"]})
            if self.path == "/api/expose":
                port, on = int(body["port"]), bool(body.get("on", True))
                with _fwd_lock:
                    if on:
                        f = start_forward(port, body.get("host") or "127.0.0.1")
                        _fwd_wanted.add(port)
                    else:
                        stop_forward(port)
                        _fwd_wanted.discard(port)
                    _save_wanted()
                return self._send(200, {"ok": True, "url": f"http://{BIND_IP}:{f.lport}/" if on else None})
            if self.path == "/api/kill":
                pid = int(body["pid"])
                if body.get("wsl"):
                    r = subprocess.run(["wsl.exe", "-d", str(body["wsl"]), "-e", "kill", str(pid)],
                                       capture_output=True, creationflags=NOWIN)
                else:
                    r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                                       creationflags=NOWIN)
                log(f"kill {pid}: rc={r.returncode}")
                return self._send(200, {"ok": r.returncode == 0,
                                        "error": r.stderr.decode("cp850", "replace").strip()})
            if self.path == "/api/power":
                action = body.get("action")
                flag = {"shutdown": "/s", "restart": "/r"}.get(action)
                if not flag:
                    return self._send(400, {"ok": False, "error": "acción inválida"})
                subprocess.Popen(["shutdown", flag, "/t", "5", "/c", "PcRemote (Tailscale)"], creationflags=NOWIN)
                log(f"energía: {action}")
                return self._send(200, {"ok": True})
            if self.path == "/api/power/cancel":
                subprocess.run(["shutdown", "/a"], creationflags=NOWIN)
                return self._send(200, {"ok": True})
        except Exception as e:
            log(f"error {self.path}: {e}")
            return self._send(500, {"ok": False, "error": str(e)})
        self._send(404, {"error": "not found"})


def serve(ip):
    while True:  # Tailscale puede tardar en levantar tras el inicio de sesión
        try:
            srv = ThreadingHTTPServer((ip, PORT), Handler)
            log(f"escuchando en http://{ip}:{PORT}/")
            srv.serve_forever()
        except OSError as e:
            log(f"no se pudo abrir {ip}:{PORT} ({e}); reintento en 5 s")
            time.sleep(5)


if __name__ == "__main__":
    ICONS.mkdir(exist_ok=True)
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=serve, args=("127.0.0.1",), daemon=True).start()
    serve(BIND_IP)
