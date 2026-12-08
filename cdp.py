"""极简 Chrome DevTools Protocol 客户端（仅依赖 websocket-client / requests）。"""
from __future__ import annotations

import json
import time

import threading

import requests
import websocket


class CDPError(RuntimeError):
    pass


class CDP:
    def __init__(self, ws_url: str, timeout: float = 90.0, max_size: int = 256 << 20):
        # 省略 Origin 头以兼容移除 --remote-allow-origins=* 后的 Chrome CDP 安全校验，同时阻止网页跨域连接
        self.ws = websocket.create_connection(
            ws_url, timeout=timeout, max_size=max_size, suppress_origin=True
        )
        self.timeout = timeout
        self._id = 0
        self._lock = threading.Lock()

    def is_connected(self) -> bool:
        return bool(getattr(self, "ws", None) and getattr(self.ws, "connected", False))

    def send(self, method: str, params: dict | None = None, timeout: float | None = None):
        with self._lock:
            self._id += 1
            mid = self._id
            eff_timeout = float(timeout) if timeout is not None else float(self.timeout)
            deadline = time.time() + max(0.05, eff_timeout)
            try:
                self.ws.settimeout(min(max(0.05, eff_timeout), float(self.timeout)))
                self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    self.ws.settimeout(max(0.05, min(remaining, float(self.timeout))))
                    try:
                        raw = self.ws.recv()
                        if not raw:
                            raise CDPError(f"CDP {method} 连接已关闭")
                        msg = json.loads(raw)
                    except websocket.WebSocketTimeoutException:
                        continue
                    except (json.JSONDecodeError, ValueError):
                        continue
                    except (websocket.WebSocketConnectionClosedException, OSError) as exc:
                        raise CDPError(f"CDP {method} 连接中断: {exc}") from exc
                    if msg.get("id") == mid:
                        if "error" in msg:
                            raise CDPError(f"{method}: {msg['error']}")
                        return msg
            finally:
                try:
                    self.ws.settimeout(self.timeout)
                except Exception:  # noqa: BLE001
                    pass
            raise TimeoutError(f"CDP {method} 超时")

    def js(self, expr: str, await_promise: bool = False, timeout: float | None = None):
        r = self.send("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": await_promise}, timeout)
        res = r.get("result", {}).get("result", {})
        if "value" in res:
            return res["value"]
        return r.get("result")

    def pump(self, seconds: float, on_event=None, sock_timeout: float = 2.0):
        """在 seconds 秒内持续读取事件，交给回调处理。"""
        end = time.time() + seconds
        self.ws.settimeout(sock_timeout)
        while time.time() < end:
            try:
                raw = self.ws.recv()
                if not raw:
                    raise CDPError("CDP 事件流连接已关闭")
                ev = json.loads(raw)
            except websocket.WebSocketTimeoutException:
                continue
            except (json.JSONDecodeError, ValueError):
                continue
            except (websocket.WebSocketConnectionClosedException, OSError) as exc:
                raise CDPError(f"CDP 事件流连接中断: {exc}") from exc
            if on_event and "method" in ev:
                on_event(ev)

    def close(self):
        with self._lock:
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass


def http_json(url: str, timeout: float = 5.0):
    return requests.get(url, timeout=timeout).json()
