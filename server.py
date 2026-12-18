#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SKYLOONG 4.0 Console — servidor local com cache de thumbnails em SQLite.

Usa SOMENTE a biblioteca padrao do Python (http.server + sqlite3). Nada para instalar.

O teclado salva os arquivos com nomes numericos (ex.: 1781402560644.mpeg) e NAO devolve
o conteudo deles. Este servidor guarda, para cada arquivo, uma MINIATURA e um APELIDO,
para voce saber "quem e quem". Ao apagar um arquivo no teclado, o frontend tambem remove
o registro aqui.

Endpoints:
    GET    /api/health            -> {"ok": true}
    GET    /api/thumbs            -> { "<name>": {label,type,size,thumb,ts}, ... }
    PUT    /api/thumb   (JSON)    -> upsert {name,label?,type?,size?,thumb?}
    POST   /api/thumb   (JSON)    -> idem PUT
    DELETE /api/thumb?name=...    -> remove um registro

Tudo o mais e servido como arquivo estatico a partir da pasta deste script.
Banco: thumbnails.sqlite (ao lado deste arquivo).
"""
import http.server
import hashlib
import sqlite3
import json
import os
import re
import shutil
import subprocess
import threading
import ipaddress
import urllib.parse
import urllib.request
import urllib.error
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
# unico arquivo estatico servido (nao expoe server.py, thumbnails.sqlite, reverse/, etc.)
STATIC_PAGE = "/skyloong-ui.html"
STATIC_ALIASES = ("/", "/index.html", STATIC_PAGE)
MAX_BODY = 32 * 1024 * 1024  # teto p/ corpo de requisicao (upload de video ~ alguns MB)
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")
# a pagina so pode carregar scripts/workers/wasm da propria origem e so falar com a propria origem
# (o proxy /dev/ cuida do teclado) -> nada de CDN, nada de exfiltracao para fora
CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; "
       "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' data: blob:; "
       "font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; object-src 'none'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

VENDOR_DIR = os.path.join(ROOT, "vendor")
VENDOR_MANIFEST = os.path.join(ROOT, "vendor-manifest.json")
_VENDOR_MIME = {".js": "text/javascript; charset=utf-8", ".wasm": "application/wasm"}
VENDOR_OK = {}  # caminho relativo (ex.: "core/ffmpeg-core.wasm") -> caminho absoluto, SO se o SHA-256 bater


def load_vendor():
    """Confere vendor/ contra vendor-manifest.json; so arquivos com hash valido ficam servíveis."""
    VENDOR_OK.clear()
    try:
        with open(VENDOR_MANIFEST, encoding="utf-8") as f:
            files = json.load(f)["files"]
    except Exception:
        return 0, 0
    for rel, meta in files.items():
        path = os.path.join(VENDOR_DIR, *rel.split("/"))
        if not os.path.isfile(path):
            continue
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() == meta.get("sha256"):
            VENDOR_OK[rel] = path
        else:
            print("  AVISO   : vendor/%s com hash diferente do manifesto — NAO sera servido" % rel)
    return len(VENDOR_OK), len(files)
DB_PATH = os.path.join(ROOT, "thumbnails.sqlite")
SERIAL_PS1 = os.path.join(ROOT, "serial-ctl.ps1")
_PORT_RE = re.compile(r"^COM\d{1,3}$", re.IGNORECASE)


def _powershell():
    """pwsh (PowerShell 7+) de preferencia; cai pro powershell.exe do Windows."""
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell"


def serial_ctl(action, port="COM6", timeout=30):
    """Invoca serial-ctl.ps1 e devolve o dict do JSON que ele imprime no stdout.

    Mantem o server.py em stdlib pura: a parte serial fica no PowerShell/.NET
    (System.IO.Ports), que ja provamos funcionar com a telinha (USB-Serial-JTAG).
    NUNCA flasha nada — so envia teclas / le log.
    """
    if action not in ("ports", "force", "exit", "switch", "reset", "wakegif"):
        return {"ok": False, "error": "acao invalida"}
    if action != "ports" and not _PORT_RE.match(port or ""):
        return {"ok": False, "error": "porta invalida (esperado COMn)"}
    cmd = [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", SERIAL_PS1, "-Action", action]
    if action != "ports":
        cmd += ["-Port", port]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return {"ok": False, "error": "PowerShell nao encontrado"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout no serial-ctl"}
    out = (p.stdout or "").strip()
    try:
        return json.loads(out) if out else {"ok": False, "error": "sem saida", "stderr": (p.stderr or "")[:300]}
    except Exception:
        return {"ok": False, "error": "saida nao-JSON", "raw": out[:300], "stderr": (p.stderr or "")[:300]}
# porta: argumento na linha de comando tem prioridade (ex.: python server.py 8011), depois env PORT, senao 8000
PORT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else int(os.environ.get("PORT", "8000"))
# por seguranca escuta so em loopback; para abrir do celular: set HOST=0.0.0.0 (expoe o servidor na LAN!)
HOST = os.environ.get("HOST", "127.0.0.1")
_LOCK = threading.Lock()


def _split_host(host):
    """'192.168.1.5' ou '192.168.1.5:80' -> ip (str) ou None se nao for um IPv4 privado permitido."""
    h, _, port = (host or "").partition(":")
    if port and port != "80":
        return None
    try:
        ip = ipaddress.IPv4Address(h)
    except ValueError:
        return None
    if not ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return None
    return str(ip)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """O teclado responde 302 -> portal /wifi; so segue se o destino tambem for IP privado permitido."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _split_host(urllib.parse.urlparse(newurl).netloc) is None:
            raise urllib.error.HTTPError(newurl, 403, "redirect bloqueado", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirect)


def init_db():
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            """CREATE TABLE IF NOT EXISTS thumbs(
                   name  TEXT PRIMARY KEY,
                   label TEXT,
                   type  TEXT,
                   size  INTEGER,
                   thumb TEXT,
                   ts    INTEGER
               )"""
        )
        con.commit()
    finally:
        con.close()


def db_run(fn):
    """Roda fn(con) com lock + commit + close. Serializa o acesso (servidor pequeno)."""
    with _LOCK:
        con = sqlite3.connect(DB_PATH)
        con.row_factory = sqlite3.Row
        try:
            out = fn(con)
            con.commit()
            return out
        finally:
            con.close()


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=ROOT, **k)

    # ---------- helpers ----------
    # Sem CORS de proposito: a pagina e servida pela mesma origem deste servidor, entao nao
    # precisa. Assim outros sites abertos no navegador nao conseguem ler/usar esta API.
    def _guard(self):
        """Bloqueia DNS-rebinding (Host) e requisicoes cross-origin (Origin). True = pode seguir."""
        host = self.headers.get("Host", "")
        if HOST in ("127.0.0.1", "localhost", "::1"):
            name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
            if name.lower() not in LOCAL_HOSTS:
                self._json({"error": "host nao permitido"}, 403)
                return False
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != host:
            self._json({"error": "origem nao permitida"}, 403)
            return False
        return True

    def _body_len(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return -1
        return n if 0 <= n <= MAX_BODY else -1

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = self._body_len()
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---------- verbs ----------
    def do_OPTIONS(self):
        # sem CORS: nao autoriza nenhum preflight cross-origin
        self.send_response(204)
        self.end_headers()

    # ---------- proxy para o teclado (evita CORS/preflight: a pagina fala só com este servidor) ----------
    def _proxy(self):
        # caminho: /dev/<ip-privado>/<resto>?<query>  ->  http://<ip-privado>/<resto>?<query>
        rest = self.path[len("/dev/"):]
        if "/" in rest:
            host, tail = rest.split("/", 1)
            tail = "/" + tail
        else:
            host, tail = rest, "/"
        ip = _split_host(host)
        if not ip:
            return self._json({"error": "host do device invalido (so IPv4 privado da LAN)"}, 400)
        target = "http://" + ip + tail
        n = self._body_len()
        if n < 0:
            return self._json({"error": "corpo grande demais"}, 413)
        body = self.rfile.read(n) if n else None
        req = urllib.request.Request(target, data=body, method=self.command)
        ct = self.headers.get("Content-Type")
        if ct:
            req.add_header("Content-Type", ct)
        try:
            with _OPENER.open(req, timeout=20) as r:
                data, code = r.read(), r.getcode()
                rct = r.headers.get("Content-Type", "application/octet-stream")
        except urllib.error.HTTPError as e:
            data, code = e.read(), e.code
            rct = e.headers.get("Content-Type", "text/plain")
        except Exception as e:
            return self._json({"error": "proxy: " + str(e)}, 502)
        self.send_response(code)
        self.send_header("Content-Type", rct)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_head(self):
        # allowlist: so a pagina do console e servida como estatico
        if urllib.parse.urlparse(self.path).path not in STATIC_ALIASES:
            self._json({"error": "nao encontrado"}, 404)
            return None
        self.path = STATIC_PAGE
        return super().send_head()

    def end_headers(self):
        if self.path == STATIC_PAGE:
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _vendor(self, path):
        rel = urllib.parse.unquote(path[len("/vendor/"):])
        full = VENDOR_OK.get(rel)  # lookup em allowlist: nada de path traversal
        if not full:
            return self._json({"error": "nao encontrado (rode: python fetch-vendor.py)"}, 404)
        size = os.path.getsize(full)
        self.send_response(200)
        self.send_header("Content-Type", _VENDOR_MIME.get(os.path.splitext(full)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        with open(full, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_HEAD(self):
        if self._guard():
            super().do_HEAD()

    def do_GET(self):
        if not self._guard():
            return
        if self.path.startswith("/dev/"):
            return self._proxy()
        if self.path.startswith("/vendor/"):
            return self._vendor(urllib.parse.urlparse(self.path).path)
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/health":
            return self._json({"ok": True})
        if path == "/api/serial/ports":
            return self._json(serial_ctl("ports"))
        if path == "/api/thumbs":
            rows = db_run(lambda c: c.execute("SELECT * FROM thumbs").fetchall())
            out = {}
            for r in rows:
                out[r["name"]] = {
                    "label": r["label"],
                    "type": r["type"],
                    "size": r["size"],
                    "thumb": r["thumb"],
                    "ts": r["ts"],
                }
            return self._json(out)
        return super().do_GET()  # arquivo estatico

    def _upsert(self):
        data = self._read_json()
        name = data.get("name")
        if not name:
            return self._json({"error": "name obrigatorio"}, 400)
        db_run(lambda c: c.execute(
            """INSERT INTO thumbs(name,label,type,size,thumb,ts)
               VALUES(:name,:label,:type,:size,:thumb,:ts)
               ON CONFLICT(name) DO UPDATE SET
                   label=COALESCE(excluded.label, thumbs.label),
                   type =COALESCE(excluded.type,  thumbs.type),
                   size =COALESCE(excluded.size,  thumbs.size),
                   thumb=COALESCE(excluded.thumb, thumbs.thumb),
                   ts   =excluded.ts""",
            {
                "name": name,
                "label": data.get("label"),
                "type": data.get("type"),
                "size": data.get("size"),
                "thumb": data.get("thumb"),
                "ts": data.get("ts") or 0,
            },
        ))
        return self._json({"ok": True})

    def do_PUT(self):
        if not self._guard():
            return
        if self.path.startswith("/dev/"):
            return self._proxy()
        if urllib.parse.urlparse(self.path).path == "/api/thumb":
            return self._upsert()
        return self._json({"error": "nao encontrado"}, 404)

    def do_POST(self):
        if not self._guard():
            return
        if self.path.startswith("/dev/"):
            return self._proxy()
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/thumb":
            return self._upsert()
        if path in ("/api/serial/force", "/api/serial/exit", "/api/serial/switch",
                    "/api/serial/reset", "/api/serial/wakegif"):
            port = (self._read_json().get("port") or "COM6").strip()
            action = path.rsplit("/", 1)[1]
            # wakegif faz reset + navegacao (boot ~7s + varias trocas) → precisa de mais tempo
            timeout = 60 if action == "wakegif" else 30
            return self._json(serial_ctl(action, port, timeout=timeout))
        return self._json({"error": "nao encontrado"}, 404)

    def do_DELETE(self):
        if not self._guard():
            return
        if self.path.startswith("/dev/"):
            return self._proxy()
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/thumb":
            name = (urllib.parse.parse_qs(u.query).get("name") or [None])[0]
            if not name:
                return self._json({"error": "name obrigatorio"}, 400)
            db_run(lambda c: c.execute("DELETE FROM thumbs WHERE name=?", (name,)))
            return self._json({"ok": True})
        return self._json({"error": "nao encontrado"}, 404)

    def log_message(self, *a):
        pass  # silencia o log de cada request


class QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # navegador que cancela/fecha a conexao (ex.: WinError 10053) nao e erro do servidor
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main():
    init_db()
    server = QuietServer((HOST, PORT), Handler)
    print("  SKYLOONG 4.0 Console")
    print("  ----------------------------------------")
    print("  Pasta   : %s" % ROOT)
    print("  Banco   : %s" % DB_PATH)
    ok, total = load_vendor()
    print("  Vendor  : %d/%d arquivos do ffmpeg.wasm verificados%s" % (
        ok, total, "" if ok == total and total else "  -> rode: python fetch-vendor.py (conversao de video)"))
    print("  Escuta  : %s:%d" % (HOST, PORT))
    print("  Abra    : http://localhost:%d/skyloong-ui.html" % PORT)
    if HOST not in ("127.0.0.1", "localhost", "::1"):
        print("  AVISO   : servidor exposto na rede (HOST=%s) e sem autenticacao!" % HOST)
    print("  Ctrl+C para parar.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Encerrado.")


if __name__ == "__main__":
    main()
