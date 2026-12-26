"""Zero-dependency Chrome DevTools Protocol (CDP) client for headless E2E tests.

Uses only Python 3.8+ standard library modules so the suite runs out of the box
on Windows, macOS, and Linux (including GitHub Actions) without npm or pip installs.
"""

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request


class CDPError(RuntimeError):
    """Raised when Chrome DevTools Protocol reports an error."""


def find_chrome_binary():
    """Locate a Chrome, Chromium, or Edge executable on the current OS."""
    env_override = os.environ.get("CHROME_BIN")
    if env_override and os.path.isfile(env_override):
        return env_override

    candidates = [
        # Windows
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        # macOS
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        # Linux / GitHub Actions
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found

    raise FileNotFoundError(
        "No se encontró Google Chrome/Chromium/Edge. Instalá Chrome o definí CHROME_BIN."
    )


class _SimpleWebSocket:
    """Minimal RFC 6455 client for local ws://127.0.0.1 CDP connections."""

    def __init__(self, ws_url, timeout=15.0):
        assert ws_url.startswith("ws://"), f"Unsupported WS URL: {ws_url}"
        rest = ws_url[5:]
        host_port, path = rest.split("/", 1)
        path = "/" + path
        if ":" in host_port:
            host, port_s = host_port.split(":", 1)
            port = int(port_s)
        else:
            host, port = host_port, 80

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._handshake(host, port, path)

    def _handshake(self, host, port, path):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CDPError("WebSocket closed during handshake")
            self._buf.extend(chunk)

        header_end = self._buf.index(b"\r\n\r\n") + 4
        header_bytes = bytes(self._buf[:header_end])
        del self._buf[:header_end]

        header_text = header_bytes.decode("latin1")
        status_line = header_text.split("\r\n", 1)[0]
        if " 101 " not in status_line:
            raise CDPError(f"WebSocket handshake failed: {status_line}")

        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept not in header_text:
            raise CDPError("Invalid Sec-WebSocket-Accept header")

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise CDPError("WebSocket connection closed unexpectedly")
            self._buf.extend(chunk)
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def send_text(self, text):
        payload = text.encode("utf-8")
        length = len(payload)
        mask = os.urandom(4)

        header = bytearray([0x81])  # FIN + text frame
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)

        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _send_pong(self, payload):
        mask = os.urandom(4)
        header = bytearray([0x8A, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def recv_text(self):
        chunks = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F

            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8))

            mask_key = self._read_exact(4) if masked else None
            payload = self._read_exact(length)
            if mask_key:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                raise CDPError("WebSocket closed by browser")
            if opcode == 0x9:  # ping
                self._send_pong(payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x0):
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8")

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


class HeadlessChrome:
    """Manages a headless Chrome process and communicates over CDP."""

    def __init__(self, timeout=15.0):
        self.timeout = timeout
        self._proc = None
        self._profile_dir = None
        self._ws = None
        self._next_id = 1
        self.exceptions = []
        self.console_errors = []

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()

    def start(self):
        chrome = find_chrome_binary()
        self._profile_dir = tempfile.mkdtemp(prefix="pos_test_chrome_")
        args = [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-background-networking",
            "--remote-debugging-port=0",
            f"--user-data-dir={self._profile_dir}",
            "about:blank",
        ]
        self._proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        port_file = os.path.join(self._profile_dir, "DevToolsActivePort")
        port = None
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise CDPError(f"Chrome terminó prematuramente (exit={self._proc.returncode})")
            try:
                with open(port_file, "r", encoding="utf-8") as f:
                    first = f.readline().strip()
                if first:
                    port = int(first)
                    break
            except (OSError, ValueError):
                time.sleep(0.05)

        if port is None:
            raise CDPError("No se pudo obtener el puerto DevTools de Chrome")

        # Find the first page target
        targets = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                page_targets = [t for t in targets if t.get("type") == "page"]
                if page_targets:
                    ws_url = page_targets[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.05)
        else:
            raise CDPError("No se encontró un tab de página en Chrome headless")

        self._ws = _SimpleWebSocket(ws_url, timeout=self.timeout)
        self.send("Page.enable")
        self.send("Runtime.enable")

    def stop(self):
        if self._ws:
            self._ws.close()
            self._ws = None
        if self._proc:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._profile_dir:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None

    def _record_event(self, msg):
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails", {})
            desc = (
                details.get("exception", {}).get("description")
                or details.get("text")
                or str(details)
            )
            self.exceptions.append(desc)
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = []
            for arg in params.get("args", []):
                parts.append(str(arg.get("value", arg.get("description", ""))))
            self.console_errors.append(" ".join(parts))

    def send(self, method, params=None):
        msg_id = self._next_id
        self._next_id += 1
        payload = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.send_text(json.dumps(payload))

        while True:
            raw = self._ws.recv_text()
            msg = json.loads(raw)
            if "id" in msg and msg["id"] == msg_id:
                if "error" in msg:
                    raise CDPError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})
            self._record_event(msg)

    def clear_errors(self):
        self.exceptions.clear()
        self.console_errors.clear()

    def navigate_and_wait(self, url, timeout=10.0):
        self.send("Page.navigate", {"url": url})
        deadline = time.time() + timeout
        while time.time() < deadline:
            state = self.eval_js("document.readyState", await_promise=False)
            if state == "complete":
                return
            time.sleep(0.05)
        raise CDPError(f"Timeout esperando carga de {url}")

    def eval_js(self, expression, await_promise=True):
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            desc = (
                details.get("exception", {}).get("description")
                or details.get("text")
                or str(details)
            )
            raise CDPError(f"JS exception: {desc}")
        return result.get("result", {}).get("value")
