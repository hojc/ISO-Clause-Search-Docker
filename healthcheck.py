"""Docker 健康檢查:先試 HTTPS (略過憑證驗證,只是檢查本機服務有沒有活著),再試 HTTP。
啟用 PROXY protocol 時,連線必須先送 PROXY 標頭,這裡一併處理。"""
import os
import socket
import ssl
import sys

PROXY = os.environ.get("ISMS_PROXY_PROTOCOL") == "1"


def healthy(use_tls):
    s = socket.create_connection(("127.0.0.1", 8765), timeout=4)
    try:
        if PROXY:
            s.sendall(b"PROXY UNKNOWN\r\n")
        if use_tls:
            s = ssl._create_unverified_context().wrap_socket(s, server_hostname="127.0.0.1")
        s.sendall(b"GET /healthz HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
        status_line = s.recv(256).split(b"\r\n", 1)[0]
        return status_line.startswith(b"HTTP/1.") and b" 200" in status_line
    finally:
        s.close()


for tls in (True, False):
    try:
        if healthy(tls):
            sys.exit(0)
    except Exception:
        pass
sys.exit(1)
