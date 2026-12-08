"""Per-account HTTP/SOCKS5 proxies, `{account}` session templates, upstream front-proxy chaining,
and a loopback authentication relay for Chromium & native protocol sockets."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ipaddress
import re
import selectors
import socket
import socketserver
import threading
import time
from urllib.parse import quote, unquote, urlsplit


def normalize_server(value: str) -> str:
    """Accept HTTP or SOCKS5 proxy origins; credentials use separate fields."""
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port if parsed.port is not None else (1080 if parsed.scheme in ("socks5", "socks5h") else 80)
        host = parsed.hostname
        if (parsed.scheme not in ("http", "socks5", "socks5h") or not host or parsed.username is not None
                or parsed.password is not None or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or not 1 <= port <= 65535
                or any(c.isspace() or ord(c) < 32 for c in value)
                or any(c in host for c in "/\\@%")):
            raise ValueError
        host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
        return f"{parsed.scheme}://{host}:{port}"
    except (ValueError, UnicodeError):
        raise ValueError("Use http://host:port, socks5://host:port or socks5h://host:port") from None


def split_proxy_url(value: dict) -> dict:
    """Normalize a pasted proxy URL before field validation; URL credentials take precedence."""
    raw = value.get("server")
    if not isinstance(raw, str):
        return value
    try:
        parsed = urlsplit(raw.strip())
        if parsed.username is None and parsed.password is None:
            return value
        origin = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]).geturl()
        return {**value, "server": normalize_server(origin),
                "username": unquote(parsed.username or "", errors="strict"),
                "password": unquote(parsed.password or "", errors="strict")}
    except (ValueError, UnicodeError):
        raise ValueError("Invalid proxy URL; use http://user:password@host:port or socks5://user:password@host:port") from None


def public_proxy(proxy: dict | None) -> dict | None:
    if not proxy or not proxy.get("server"):
        return None
    out = {
        "server": proxy["server"],
        "username": proxy.get("username", ""),
        "has_password": bool(proxy.get("password")),
    }
    if proxy.get("use_front_proxy"):
        out["use_front_proxy"] = True
    return out


def _sanitize_account_token(raw: str) -> str:
    """将账号 ID/邮箱前缀清洗为仅含字母、数字、下划线和短横线的代理会话标识。"""
    tok = re.sub(r"[^A-Za-z0-9_-]", "", str(raw or "").strip())
    return (tok[:48] if tok else "default")


def expand_proxy_template(
    proxy: dict | None,
    account_id: str = "",
    email: str = "",
    front_proxy: dict | None = None,
) -> dict | None:
    """展开 Resin 等动态会话代理模板中的 `{account}` / `{account_id}` 占位符，并按需挂接全局前置中转链。

    不会修改入参 dict；若 proxy 为空则返回 None。
    """
    if not proxy or not proxy.get("server"):
        return None
    out = dict(proxy)
    # 优先使用稳定唯一的 account_id，其次回退到邮箱前缀
    base_token = _sanitize_account_token(account_id or (email.split("@", 1)[0] if email else ""))
    email_token = _sanitize_account_token(email.split("@", 1)[0] if email else account_id)

    for key in ("username", "password"):
        val = out.get(key)
        if isinstance(val, str) and "{" in val:
            out[key] = (
                val.replace("{account}", base_token)
                   .replace("{account_id}", base_token)
                   .replace("{email_user}", email_token)
            )
    # 若已附带上游前置代理链且账号启用了 use_front_proxy，则固化到 resolved dict 中
    if front_proxy and front_proxy.get("enabled") and front_proxy.get("server") and out.get("use_front_proxy"):
        fp_clean = {
            "server": normalize_server(front_proxy["server"]),
            "username": str(front_proxy.get("username") or ""),
            "password": str(front_proxy.get("password") or ""),
        }
        # 避免前置与落地指向同一地址形成自环
        if fp_clean["server"] != out.get("server"):
            out["upstream_chain"] = fp_clean
    elif "upstream_chain" in out and not out.get("use_front_proxy"):
        out.pop("upstream_chain", None)
    return out


def _proxy_spec(proxy: dict) -> tuple[str, str, int, bytes, bytes, bytes | None]:
    """解析单个代理配置为 (scheme, host, port, user_bytes, pass_bytes, basic_auth_header)。"""
    parsed = urlsplit(normalize_server(proxy["server"]))
    scheme = parsed.scheme
    host = parsed.hostname or ""
    port = int(parsed.port or (1080 if scheme in ("socks5", "socks5h") else 80))
    username = str(proxy.get("username") or "").encode("latin-1")
    password = str(proxy.get("password") or "").encode("latin-1")
    if scheme in ("socks5", "socks5h") and (len(username) > 255 or len(password) > 255):
        raise ValueError("SOCKS5 credentials must not exceed 255 bytes")
    auth_hdr = None
    if username or password:
        auth_hdr = b"Basic " + base64.b64encode(username + b":" + password)
    return scheme, host, port, username, password, auth_hdr


def _read_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError("Proxy closed the connection unexpectedly")
        data.extend(chunk)
    return bytes(data)


def _read_http_header_block(sock: socket.socket, max_bytes: int = 32768) -> bytes:
    head = bytearray()
    while not head.endswith(b"\r\n\r\n"):
        b = sock.recv(1)
        if not b:
            raise OSError("HTTP proxy closed the connection during CONNECT")
        head.extend(b)
        if len(head) > max_bytes:
            raise OSError("HTTP proxy response header too large")
    return bytes(head)


def _socks5_handshake(sock: socket.socket, username: bytes, password: bytes, target_host: str, target_port: int):
    """在已建立的 TCP/隧道 socket 上执行标准 SOCKS5 握手并 CONNECT 到目标主机端口。"""
    method = 2 if (username or password) else 0
    sock.sendall(bytes((5, 1, method)))
    if _read_exact(sock, 2) != bytes((5, method)):
        raise OSError("SOCKS5 authentication method rejected")
    if method == 2:
        sock.sendall(bytes((1, len(username))) + username + bytes((len(password),)) + password)
        if _read_exact(sock, 2) != bytes((1, 0)):
            raise OSError("SOCKS5 authentication failed")
    try:
        address = ipaddress.ip_address(target_host)
    except ValueError:
        domain = target_host.encode("idna")
        if not 1 <= len(domain) <= 255:
            raise OSError("SOCKS5 hostname is invalid")
        destination = bytes((3, len(domain))) + domain
    else:
        destination = bytes((1 if address.version == 4 else 4,)) + address.packed
    sock.sendall(bytes((5, 1, 0)) + destination + int(target_port).to_bytes(2, "big"))
    reply = _read_exact(sock, 4)
    if reply[:3] != bytes((5, 0, 0)):
        raise OSError(f"SOCKS5 connection rejected (code={reply[1]})")
    length = {1: 4, 4: 16}.get(reply[3])
    if reply[3] == 3:
        length = _read_exact(sock, 1)[0]
    if length is None:
        raise OSError("SOCKS5 response is invalid")
    _read_exact(sock, length + 2)


def _http_connect_handshake(sock: socket.socket, auth_hdr: bytes | None, target_host: str, target_port: int):
    """在已建立的 TCP/隧道 socket 上发送 HTTP CONNECT 隧道握手。"""
    host_str = f"[{target_host}]" if ":" in target_host else target_host
    authority = f"{host_str}:{int(target_port)}".encode("ascii")
    lines = [
        b"CONNECT " + authority + b" HTTP/1.1",
        b"Host: " + authority,
        b"Proxy-Connection: keep-alive",
    ]
    if auth_hdr:
        lines.append(b"Proxy-Authorization: " + auth_hdr)
    sock.sendall(b"\r\n".join(lines) + b"\r\n\r\n")
    resp = _read_http_header_block(sock)
    status_line = resp.split(b"\r\n", 1)[0]
    parts = status_line.split(b" ", 2)
    if len(parts) < 2 or not parts[1].isdigit() or not (200 <= int(parts[1]) < 300):
        code = parts[1].decode("ascii", "replace") if len(parts) >= 2 else "unknown"
        raise OSError(f"HTTP proxy CONNECT rejected (status={code})")


def _open_chained_transport(landing_proxy: dict, timeout: float = 15.0) -> socket.socket:
    """连接到落地代理的 TCP 端点；若配置了 upstream_chain（全局前置代理），则先经前置代理打通隧道再连落地代理，绝不回退直连。"""
    _, land_host, land_port, _, _, _ = _proxy_spec(landing_proxy)
    upstream_chain = landing_proxy.get("upstream_chain")
    if not isinstance(upstream_chain, dict) or not upstream_chain.get("server"):
        return socket.create_connection((land_host, land_port), timeout=timeout)

    up_scheme, up_host, up_port, up_user, up_pass, up_auth = _proxy_spec(upstream_chain)
    sock = socket.create_connection((up_host, up_port), timeout=timeout)
    try:
        if up_scheme in ("socks5", "socks5h"):
            _socks5_handshake(sock, up_user, up_pass, land_host, land_port)
        else:
            _http_connect_handshake(sock, up_auth, land_host, land_port)
        return sock
    except Exception:
        sock.close()
        raise


def connect_via_proxy(target_host: str, target_port: int, proxy: dict | None, timeout: float = 15.0) -> socket.socket:
    """建立到 (target_host, target_port) 的原始 TCP 隧道（支持直连、HTTP 代理、SOCKS5 代理、以及 前置→落地 二级链式代理）。"""
    if not proxy or not proxy.get("server"):
        return socket.create_connection((target_host, int(target_port)), timeout=timeout)
    scheme, _, _, username, password, auth_hdr = _proxy_spec(proxy)
    sock = _open_chained_transport(proxy, timeout=timeout)
    try:
        if scheme in ("socks5", "socks5h"):
            _socks5_handshake(sock, username, password, target_host, int(target_port))
        else:
            _http_connect_handshake(sock, auth_hdr, target_host, int(target_port))
        return sock
    except Exception:
        sock.close()
        raise


def request_proxies(proxy: dict | None) -> dict:
    if not proxy or not proxy.get("server"):
        return {}
    parsed = urlsplit(proxy["server"])
    auth = ""
    if proxy.get("username") or proxy.get("password"):
        auth = quote(proxy.get("username", ""), safe="") + ":" + quote(proxy.get("password", ""), safe="") + "@"
    url = f"http://{auth}{parsed.netloc}"
    return {"proxies": {"http": url, "https": url}}


@contextmanager
def request_proxy_context(proxy: dict | None):
    """requests uses its native HTTP path, or a short-lived local relay for SOCKS5 / two-hop upstream chains."""
    needs_relay = bool(
        proxy and proxy.get("server") and (
            urlsplit(proxy["server"]).scheme in ("socks5", "socks5h")
            or isinstance(proxy.get("upstream_chain"), dict) and proxy["upstream_chain"].get("server")
        )
    )
    if needs_relay:
        relay = HTTPProxyRelay(proxy)
        try:
            yield {"proxies": {"http": relay.url, "https": relay.url}}
        finally:
            relay.close()
    else:
        yield request_proxies(proxy)


class _RelayServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        # Socket errors must never print headers or credentials.
        pass


class _RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        relay = self.server.relay
        client = self.request
        upstream = None
        established = False
        try:
            if not relay.track(client):
                return
            client.settimeout(15)
            # Read exactly through the header boundary: TLS bytes after CONNECT
            # must remain available for the bidirectional tunnel.
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                byte = client.recv(1)
                if not byte:
                    return
                head.extend(byte)
                if len(head) > 65536:
                    return
            lines = bytes(head[:-4]).split(b"\r\n")
            method, target, version = lines[0].split(b" ", 2)
            if method != b"CONNECT" and urlsplit(target.decode("ascii")).scheme != "http":
                return
            headers = [line for line in lines[1:]
                       if line.split(b":", 1)[0].lower() not in
                       (b"proxy-authorization", b"proxy-connection", b"connection")]
            if relay.scheme in ("socks5", "socks5h"):
                parsed = urlsplit(("//" if method == b"CONNECT" else "") + target.decode("ascii"))
                host = parsed.hostname
                port = parsed.port or (443 if method == b"CONNECT" else 80)
                if not host or parsed.username is not None or not 1 <= port <= 65535:
                    return
                upstream = relay.connect_socks(host, port)
                if not relay.track(upstream):
                    return
                if method == b"CONNECT":
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    established = True
                else:
                    path = parsed.path or "/"
                    if parsed.query:
                        path += "?" + parsed.query
                    request_line = b" ".join((method, path.encode("ascii"), version))
                    headers.append(b"Connection: close")
                    upstream.sendall(b"\r\n".join([request_line, *headers]) + b"\r\n\r\n")
                    established = True
            else:
                upstream = relay.open_landing_socket(timeout=15)
                if not relay.track(upstream):
                    return
                if relay.authorization:
                    headers.append(b"Proxy-Authorization: " + relay.authorization)
                if method != b"CONNECT":
                    headers.append(b"Connection: close")
                upstream.sendall(b"\r\n".join([lines[0], *headers]) + b"\r\n\r\n")
                established = True
            client.settimeout(600)
            upstream.settimeout(600)
            sel = selectors.DefaultSelector()
            try:
                sel.register(client, selectors.EVENT_READ, upstream)
                sel.register(upstream, selectors.EVENT_READ, client)
                last_active = time.monotonic()
                idle_limit = 600.0
                while not relay.closed and len(sel.get_map()) == 2:
                    events = sel.select(timeout=1.0)
                    if not events:
                        if time.monotonic() - last_active >= idle_limit:
                            break
                        continue
                    last_active = time.monotonic()
                    for key, _ in events:
                        source = key.fileobj
                        peer = key.data
                        data = source.recv(65536)
                        if not data:
                            try:
                                peer.shutdown(socket.SHUT_WR)
                            except OSError:
                                pass
                            try:
                                sel.unregister(source)
                            except (KeyError, ValueError):
                                pass
                            break
                        peer.sendall(data)
                # 若一侧已半关闭，短时间内排空另一侧残余在途响应
                if not relay.closed and len(sel.get_map()) == 1:
                    rem_key = next(iter(sel.get_map().values()))
                    rem_sock = rem_key.fileobj
                    peer = rem_key.data
                    rem_sock.settimeout(2)
                    for _ in range(16):
                        if relay.closed:
                            break
                        if not sel.select(timeout=0.25):
                            break
                        chunk = rem_sock.recv(65536)
                        if not chunk:
                            break
                        peer.sendall(chunk)
            finally:
                sel.close()
        except (OSError, ValueError, UnicodeError):
            # 仅在隧道尚未建立前向客户端返回 502，严禁把明文 HTTP 头写进已建立的 TLS 隧道
            if not established:
                try:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass
        finally:
            for sock in (client, upstream):
                if sock:
                    relay.untrack(sock)
                    sock.close()


class HTTPProxyRelay:
    """Forward Chrome/requests traffic to one authenticated HTTP/SOCKS5 proxy (with optional upstream chain), never direct."""
    def __init__(self, proxy: dict):
        self._proxy = dict(proxy)
        scheme, host, port, username, password, auth_hdr = _proxy_spec(self._proxy)
        self.address = (host, port)
        self.scheme = scheme
        self.username = username
        self.password = password
        self.authorization = auth_hdr
        # 若配置了前置中转链，立即校验其格式避免运行期才抛错
        up = self._proxy.get("upstream_chain")
        if isinstance(up, dict) and up.get("server"):
            _proxy_spec(up)
        self.closed = False
        self._sockets = set()
        self._lock = threading.Lock()
        self.server = _RelayServer(("127.0.0.1", 0), _RelayHandler)
        self.server.relay = self
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    @staticmethod
    def _read_exact(sock, size):
        return _read_exact(sock, size)

    def open_landing_socket(self, timeout: float = 15.0) -> socket.socket:
        return _open_chained_transport(self._proxy, timeout=timeout)

    def connect_socks(self, host, port):
        sock = self.open_landing_socket(timeout=15.0)
        try:
            _socks5_handshake(sock, self.username, self.password, host, int(port))
            return sock
        except Exception:
            sock.close()
            raise

    def track(self, sock):
        with self._lock:
            if self.closed:
                sock.close()
                return False
            self._sockets.add(sock)
            return True

    def untrack(self, sock):
        with self._lock:
            self._sockets.discard(sock)

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            for sock in self._sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            self._sockets.clear()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
