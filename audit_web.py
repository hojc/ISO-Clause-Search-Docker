# -*- coding: utf-8 -*-
"""
ISMS 程序書條文檢索 —— 網頁版 (支援 HTTPS 與帳號登入)

只在本機使用 (預設,不需登入):
    python3 audit_web.py                 → http://127.0.0.1:8765

啟用登入與 HTTPS:
    python3 audit_web.py --add-user admin --role admin     (建立帳號,會提示輸入密碼)
    python3 audit_web.py --https                            → https://127.0.0.1:8765 (自動產生自簽憑證)
    python3 audit_web.py --https --cert 公司憑證.crt --key 公司憑證.key

帳號管理:  --add-user 名稱 [--role admin|user] [--password-stdin]   (已存在的帳號則是改密碼)
           --del-user 名稱     --list-users
詳細說明見 README。檢索核心沿用 audit_core.py,不需要 Tkinter。
"""
import argparse
import base64
import getpass
import ipaddress
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import time
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

import audit_auth as auth
import audit_core as core
import audit_queue as aq

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
DATA_DIR = core.BASE_DIR
MAX_UPLOAD = 50 * 1024 * 1024          # 單檔上限 50 MB (掃描 PDF 常有數 MB 到十幾 MB)
MAX_BATCH = 64 * 1024 * 1024           # 單次請求的總大小上限 64 MB (網頁會自動分批)
LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]"}
COOKIE = "isms_session"
ADMIN_PATHS = {"/api/reindex", "/api/import", "/api/delete", "/api/users/save", "/api/users/delete", "/api/cache/clear", "/api/embed/switch"}
MAX_USERS = 200

system = None


def _env_num(name, default, cast=int):
    try:
        return cast(os.environ.get(name, default))
    except ValueError:
        return cast(default)


# 同時分析人數要與 Ollama 的 OLLAMA_NUM_PARALLEL 一致 (預設 1);超過的人在這裡排隊並看得到前面還有幾人
SCHED = aq.QueryScheduler(slots=_env_num("ISMS_MAX_PARALLEL", 1), max_queue=_env_num("ISMS_MAX_QUEUE", 20),
                          max_wait=_env_num("ISMS_QUEUE_TIMEOUT", 900, float))
CACHE = None                             # 語意快取;系統啟動後建立 (需要嵌入模型)
job = {"running": False, "name": "", "message": "", "ok": True}
job_lock = threading.Lock()

users = auth.UserStore(os.path.join(DATA_DIR, "users.json"))
sessions = auth.SessionStore(float(os.environ.get("ISMS_SESSION_HOURS", "8")))
throttle = auth.LoginThrottle()
login_slots = threading.BoundedSemaphore(4)
alog = auth.AccessLog(os.path.join(DATA_DIR, "access.log"))
CFG = {"require_auth": os.environ.get("ISMS_REQUIRE_AUTH") == "1", "tls": False, "hsts": False,
       "allowed": set(LOCAL_HOSTNAMES), "allow_ip": os.environ.get("ISMS_ALLOW_IP_HOSTS") == "1",
       "proxy_protocol": os.environ.get("ISMS_PROXY_PROTOCOL") == "1", "cert_custom": False, "tls_info": None, "bind": ("?", 0)}

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def auth_enabled():
    """已建立任何帳號,或明確要求 (ISMS_REQUIRE_AUTH=1 / --require-auth) 時才啟用登入。"""
    return CFG["require_auth"] or users.has_users()


def audit(event, user="", ip="", **detail):
    if auth_enabled():
        alog.write(event, user, ip, **detail)


def start_job(name, fn):
    """重建索引 / 匯入 / 刪除:背景執行,前端輪詢 /api/job。"""
    with job_lock:
        if job["running"]:
            return False
        job.update(running=True, name=name, message="", ok=True, total=0, done=0, results=[], note="")

    def run():
        try:
            msg = fn()
            job.update(message=str(msg), ok=not str(msg).startswith(("錯誤", "刪除失敗", "發生錯誤", "⚠ 切換失敗")))
        except Exception as e:
            job.update(message=f"發生錯誤:{e}", ok=False)
        finally:
            job["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return True


def ollama_state():
    """即時偵測 Ollama 目前安裝的模型 (每次呼叫都重新查,不快取)。"""
    try:
        r = requests.get(core.OLLAMA_TAGS_URL, timeout=3)
        r.raise_for_status()
        names = [m["name"] for m in r.json().get("models", [])]
    except Exception as e:
        return {"ollama_ok": False, "ollama_url": core.OLLAMA_BASE, "ollama_error": type(e).__name__,
                "models": [], "embed_ok": False, "embed_model": system.embed_model if system else core.EMBED_MODEL}
    chat = [n for n in names if not re.search(r'embed|bge|minilm|rerank', n, re.IGNORECASE)]
    em = system.embed_model if system else core.EMBED_MODEL
    embed_ok = any(n == em or n.startswith(em + ":") for n in names)
    return {"ollama_ok": True, "ollama_url": core.OLLAMA_BASE, "models": chat, "embed_ok": embed_ok,
            "embed_model": em}


def status_payload(sess):
    docs = system.list_docs()
    try:
        chunks = system.collection.count()
    except Exception:
        chunks = 0
    out = {"docs": docs, "folders": system.list_folders(), "chunks": chunks, "ready": chunks > 0, "job": dict(job),
           "busy": SCHED.stats()["running"] > 0, "queue": SCHED.stats(),
           "cache": CACHE.stats() if CACHE else {"enabled": False},
           "auth": {"enabled": not sess.get("anon"), "user": "" if sess.get("anon") else sess["user"],
                    "role": sess["role"],
                    "password": {"days_left": (sess.get("pw") or {}).get("days_left"),
                                 "expires": (sess.get("pw") or {}).get("expires", ""),
                                 "max_days": auth.PASSWORD_MAX_DAYS, "warn_days": auth.PASSWORD_WARN_DAYS}}}
    out.update(ollama_state())
    try:
        out["embed"] = system.embed_overview()
    except Exception as e:
        out["embed"] = {"current": system.embed_model, "models": [], "error": str(e), "maintenance": system.maintenance}
    return out


def users_payload(sess):
    rows = []
    for key, role in users.list():
        u = users.get(key) or {}
        pw = auth.password_state(u)
        rows.append({"username": u.get("name", key), "role": role, "created": u.get("created", ""),
                     "me": bool(sess.get("user")) and key == sess["user"].lower(),
                     "pw_required": pw["required"], "pw_expires": pw["expires"], "pw_days_left": pw["days_left"]})
    return {"enabled": auth_enabled(), "users": rows, "min_password": auth.MIN_PASSWORD_LEN, "max_days": auth.PASSWORD_MAX_DAYS,
            "initial_days": auth.INITIAL_PASSWORD_DAYS,
            "admins": sum(1 for r in rows if r["role"] == "admin")}


def users_save(data, sess, ip):
    """管理員新增使用者、改角色、重設密碼。回傳 (狀態碼, 內容)。"""
    if not auth_enabled():
        return 400, {"error": "尚未啟用登入,請先用指令建立第一個管理員帳號 (--add-user)"}
    name = str(data.get("username", "")).strip()
    role = str(data.get("role", "")).strip()
    password = str(data.get("password", ""))
    default_pw = bool(data.get("default_password"))      # 預設密碼 = 帳號,首次登入必須變更
    if default_pw:
        password = name
    existing = users.get(name)
    is_self = name.lower() == (sess.get("user") or "").lower()
    try:
        if not auth.NAME_RE.match(name):
            return 400, {"error": "帳號只能用英數字與 . _ @ -,最長 64 字元"}
        if default_pw and is_self:
            return 400, {"error": "不能把自己的密碼設成預設密碼"}
        if existing:
            role = role or existing.get("role", "user")
            if password:
                if not default_pw:
                    problem = auth.check_password_strength(password)
                    if problem:
                        return 400, {"error": problem}
                # 管理員替別人設定或重設的密碼,管理員自己知道,所以對方首次登入必須變更
                users.set_user(name, password, role, must_change=not is_self)
            else:
                users.set_role(name, role)
            audit("user_updated", sess["user"], ip, target=name, role=role, password_changed=bool(password),
                  default_password=default_pw, must_change=bool(password) and not is_self)
            return 200, {"ok": True, "updated": True, "relogin": bool(password) and is_self}
        if role not in auth.ROLES:
            return 400, {"error": "請選擇角色"}
        if not password:
            return 400, {"error": "新增使用者必須設定密碼,或勾選使用預設密碼"}
        if not default_pw:
            problem = auth.check_password_strength(password)
            if problem:
                return 400, {"error": problem}
        if len(users.list()) >= MAX_USERS:
            return 400, {"error": f"帳號數量已達上限 {MAX_USERS}"}
        users.set_user(name, password, role, must_change=True)
        audit("user_created", sess["user"], ip, target=name, role=role, default_password=default_pw, must_change=True)
        return 200, {"ok": True, "created": True, "must_change": True}
    except ValueError as e:
        return 400, {"error": str(e)}


def users_delete(data, sess, ip):
    if not auth_enabled():
        return 400, {"error": "尚未啟用登入"}
    name = str(data.get("username", "")).strip()
    if name.lower() == (sess.get("user") or "").lower():
        return 400, {"error": "不能刪除自己目前登入的帳號"}
    try:
        users.delete(name)
    except ValueError as e:
        return 400, {"error": str(e)}
    audit("user_deleted", sess["user"], ip, target=name)
    return 200, {"ok": True}


def settings_payload(client_ip, host_header):
    """管理員用的「目前連線設定」:每一項附上對應的環境變數,並對有風險的組合提出提醒。只讀、不含密碼與私鑰。"""
    en = auth_enabled()
    bind_host, bind_port = CFG.get("bind", ("?", 0))
    local_bind = bind_host in ("127.0.0.1", "localhost", "::1")
    accts = users.list()
    n_admin = sum(1 for _, r in accts if r == "admin")
    tls, ti = CFG["tls"], CFG.get("tls_info") or {}
    ip_eff = CFG["allow_ip"] and en
    local_names = sorted(LOCAL_HOSTNAMES)
    extra_names = sorted(CFG["allowed"] - LOCAL_HOSTNAMES)
    try:
        log_size = os.path.getsize(alog.path)
    except OSError:
        log_size = 0
    now = time.strftime("%Y-%m-%d %H:%M:%S %z")
    docker_gw = False
    try:
        ipa = ipaddress.ip_address(client_ip)
        docker_gw = ipa in ipaddress.ip_network("172.16.0.0/12") and str(ipa).endswith(".1")
    except ValueError:
        pass

    def row(label, value, env="", state="info"):
        return {"label": label, "value": value, "env": env, "state": state}
    groups = [
        {"title": "連線方式", "rows": [
            row("通訊協定", "HTTPS (TLS 1.2 以上)" if tls else "HTTP (未加密)", "ISMS_HTTPS", "ok" if tls else "warn"),
            row("憑證來源", ("自備憑證" if CFG["cert_custom"] else "自簽憑證 (瀏覽器會顯示警告)") if tls else "—",
                "ISMS_TLS_CERT / ISMS_TLS_KEY", "ok" if CFG["cert_custom"] else "info"),
            row("憑證到期日", f"{ti.get('not_after', '—')} (剩 {ti.get('days_left')} 天)" if ti else "—", "",
                "warn" if ti and ti.get("days_left", 999) < 30 else "info"),
            row("憑證指紋 (SHA-256)", ti.get("fingerprint", "—"), "", "info"),
            row("憑證涵蓋的名稱", "、".join(ti.get("san", [])) or "—", "ISMS_TLS_HOSTS", "info"),
            row("伺服器綁定", f"{bind_host}:{bind_port}" + ("　(僅本機)" if local_bind else "　(所有網路介面;對外開放範圍由 docker 的 -p 決定)"),
                "--host / --port", "info")]},
        {"title": "存取控制", "rows": [
            row("登入", "已啟用" if en else "未啟用 (連得到的人都能使用)", "ISMS_REQUIRE_AUTH",
                "ok" if en else ("bad" if not local_bind else "warn")),
            row("強制登入", "是 (沒有帳號時沒有人能使用)" if CFG["require_auth"] else "否 (建立帳號後自動啟用)", "ISMS_REQUIRE_AUTH", "info"),
            row("帳號", f"{len(accts)} 個 (管理員 {n_admin}、一般使用者 {len(accts) - n_admin})", "", "info"),
            row("登入逾時", f"閒置 {sessions.idle / 3600:g} 小時", "ISMS_SESSION_HOURS", "info"),
            row("失敗鎖定", f"同一帳號連續失敗 {throttle.free} 次後鎖 {throttle.base} 秒,之後倍增,最長 {throttle.cap // 60} 分鐘", "", "info")]},
        {"title": "網路範圍", "rows": [
            row("允許任何 IP 連線",
                "是 (生效中)" if ip_eff else ("已設定,但目前沒有啟用登入,所以未生效" if CFG["allow_ip"] else "否"),
                "ISMS_ALLOW_IP_HOSTS", "ok" if ip_eff else ("warn" if CFG["allow_ip"] else "info")),
            row("允許的主機名稱", "、".join(local_names + extra_names), "ISMS_ALLOWED_HOSTS", "info"),
            row("真實來源位址", "由代理提供 (PROXY protocol)" if CFG["proxy_protocol"] else "直接連線位址", "ISMS_PROXY_PROTOCOL", "info")]},
        {"title": "檢索模型", "rows": [
            row("嵌入模型", f"{system.embed_model}　({ {'saved': '管理員在畫面上選的', 'env': '環境變數指定', 'default': '預設', 'legacy': '沿用舊版建立的索引'}.get(system.embed_source, '') })",
                "EMBED_MODEL (畫面上切換後以畫面為準)", "info"),
            row("查詢前綴", repr(system.profile["query_prefix"]) if system.profile["query_prefix"] else "不需要", "", "info"),
            row("「程序書沒寫」距離門檻", f"反向 {system.max_dist:g}、正向 {system.max_dist_fwd:g}"
                + ("" if system.profile.get("known") else "　(未知模型,沿用預設值,建議先校準)"),
                "MAX_VECTOR_DISTANCE / MAX_VECTOR_DISTANCE_FORWARD", "info" if system.profile.get("known") else "warn")]},
        {"title": "多人同時查詢", "rows": [
            row("同時分析人數", f"{SCHED.slots} 人 (其餘排隊;需與 Ollama 的 OLLAMA_NUM_PARALLEL 一致)", "ISMS_MAX_PARALLEL", "info"),
            row("最多排隊人數", f"{SCHED.max_queue} 人,超過會被拒絕;排隊逾 {SCHED.max_wait / 60:g} 分鐘放棄", "ISMS_MAX_QUEUE / ISMS_QUEUE_TIMEOUT", "info"),
            row("目前狀態", f"分析中 {SCHED.stats()['running']} 人、排隊 {SCHED.stats()['waiting']} 人", "", "info"),
            row("語意快取", (f"啟用:相似度 >= {CACHE.threshold * 100:.0f}% 直接回答並標明為快取;保留 {CACHE.ttl / 3600:g} 小時,最多 {CACHE.max_entries} 筆"
                           if CACHE and CACHE.enabled else "關閉"), "ISMS_CACHE / ISMS_CACHE_SIMILARITY / ISMS_CACHE_TTL_HOURS", "info"),
            row("快取使用情形", (f"目前 {CACHE.stats()['entries']} 筆,命中 {CACHE.stats()['hits']} 次、未命中 {CACHE.stats()['misses']} 次;"
                              "匯入、刪除或重建索引後自動清空") if CACHE and CACHE.enabled else "—", "", "info")]},
        {"title": "目前這個連線與記錄", "rows": [
            row("伺服器看到你的位址", client_ip + ("　(看起來是 Docker 閘道,不是你的真實位址)" if docker_gw and not CFG["proxy_protocol"] else ""),
                "", "warn" if docker_gw and not CFG["proxy_protocol"] else "info"),
            row("你使用的網址 (Host)", host_header or "—", "", "info"),
            row("伺服器時間", f"{now}", "TZ", "info"),
            row("稽核記錄", f"{alog.path}　(目前檔案 {log_size / 1024:.0f} KB,輪替保留 {alog.KEEP} 份舊檔)", "", "info")]},
    ]
    warnings = []
    if not en and not local_bind:
        warnings.append({"level": "bad", "text": "沒有啟用登入,伺服器綁定在所有網路介面。請確認埠號只發佈到 127.0.0.1,或立即建立帳號。"})
    if en and not tls:
        warnings.append({"level": "warn", "text": "已啟用登入但沒有 HTTPS:密碼會以明文在網路上傳送。"})
    if CFG["allow_ip"] and not en:
        warnings.append({"level": "warn", "text": "已設定允許任何 IP,但目前沒有啟用登入,這個設定不會生效。"})
    if ti and ti.get("days_left", 999) < 30:
        warnings.append({"level": "warn", "text": f"憑證將在 {ti['days_left']} 天內到期。"})
    if docker_gw and not CFG["proxy_protocol"]:
        warnings.append({"level": "info", "text": "伺服器看到的來源位址像是 Docker 閘道,稽核記錄無法分辨真實來源。做法見 README「登入紀錄」。"})
    return {"groups": groups, "warnings": warnings}


def _hostname(netloc):
    """'localhost:8765' → 'localhost' (不比對埠號:容器對外埠號可能與容器內不同)。"""
    h = (netloc or "").strip().lower()
    if h.startswith("["):
        return h.split("]")[0] + "]"
    return h.rsplit(":", 1)[0] if ":" in h else h


def host_allowed(netloc):
    """連線網址的主機部分是否允許。
    - 名單內的名稱 (本機名稱 + ISMS_ALLOWED_HOSTS) 一律允許。
    - 開啟 ISMS_ALLOW_IP_HOSTS 且已啟用登入時,任何「IP 位址」都允許:IP 位址不是 DNS 名稱,
      DNS rebinding 攻擊用不上,所以電腦的 IP 變動 (DHCP) 時不必改設定。主機名稱仍須在名單內。"""
    h = _hostname(netloc)
    if h in CFG["allowed"]:
        return True
    if CFG["allow_ip"] and auth_enabled():
        try:
            ipaddress.ip_address(h.strip("[]"))
            return True
        except ValueError:
            return False
    return False


class Handler(BaseHTTPRequestHandler):
    server_version = "ISMSSearch/2"
    timeout = 120           # 讀取逾時:也涵蓋 TLS 握手,避免連線卡住

    def setup(self):
        """啟用 PROXY protocol 時,先讀前置標頭取得真實來源位址,再做 TLS 握手 (標頭是明文,在握手之前)。"""
        if CFG["proxy_protocol"]:
            src = auth.read_proxy_header(self.request)
            if src:
                self.client_address = src
            ctx = getattr(self.server, "ssl_ctx", None)
            if ctx:
                self.request = ctx.wrap_socket(self.request, server_side=True, do_handshake_on_connect=False)
        super().setup()

    def log_message(self, fmt, *args):
        pass

    # ---- Host / Origin:只接受設定允許的名稱 (擋 DNS rebinding 與跨站請求) ----
    def _check_host(self):
        if not host_allowed(self.headers.get("Host")):
            self._send(403, {"error": "forbidden host (若從其他電腦連線,請設定 ISMS_ALLOWED_HOSTS 或 ISMS_ALLOW_IP_HOSTS=1)"})
            return False
        return True

    def _check_origin(self):
        origin = self.headers.get("Origin")
        if origin and not host_allowed(urlparse(origin).netloc):
            self._send(403, {"error": "forbidden origin"})
            return False
        return True

    def _ip(self):
        return self.client_address[0]

    def _session(self):
        """回傳目前登入者;未啟用登入時視為本機管理員;未登入回傳 None。"""
        if not auth_enabled():
            return {"user": "", "role": "admin", "anon": True, "token": None}
        try:
            c = SimpleCookie(self.headers.get("Cookie", ""))
            tok = c[COOKIE].value if COOKIE in c else None
        except Exception:
            tok = None
        s = sessions.get(tok)
        if not s:
            return None
        u = users.get(s["user"])
        if not u:
            sessions.destroy(tok)
            return None
        if s.get("ph") != u["hash"]:           # 密碼被改過 → 舊連線階段失效
            sessions.destroy(tok)
            return None
        pw = auth.password_state(u)
        if pw["required"] == "initial_expired":
            sessions.destroy(tok)
            return None
        s["pw"], s["pwreq"] = pw, pw["required"]      # 非空 = 必須先變更密碼才能使用其他功能
        s["role"] = u.get("role", "user")
        s["token"] = tok
        return s

    def _send(self, code, obj, ctype="application/json; charset=utf-8", headers=None):
        body = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        if CFG["hsts"]:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to):
        self._send(302, b"", "text/plain", {"Location": to})

    def _cookie(self, value, clear=False):
        parts = [f"{COOKIE}={value}", "HttpOnly", "SameSite=Strict", "Path=/"]
        if CFG["tls"]:
            parts.append("Secure")
        if clear:
            parts.append("Max-Age=0")
        return "; ".join(parts)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BATCH * 2:
            raise ValueError("內容過大")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def _page(self, name):
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            return self._send(200, f.read(), "text/html; charset=utf-8")

    # ---- GET ----
    def do_GET(self):
        if not self._check_host():
            return
        u = urlparse(self.path)
        path = u.path
        if path == "/healthz":
            return self._send(200, {"ok": True})
        if path == "/api/auth/info":
            return self._send(200, {"enabled": auth_enabled(), "configured": users.has_users(), "https": CFG["tls"]})
        sess = self._session()
        if path == "/login":
            if sess:                        # 已登入,或未啟用登入
                return self._redirect("/change-password" if sess.get("pwreq") else "/")
            return self._page("login.html")
        if sess is None:
            if path in ("/", "/index.html", "/change-password"):
                return self._redirect("/login")
            return self._send(401, {"error": "請先登入", "login": True})
        if path == "/change-password":
            if sess.get("anon"):
                return self._redirect("/")
            return self._page("change_password.html")
        if path == "/api/password/info":
            pw = sess.get("pw") or {}
            return self._send(200, {"user": sess["user"], "required": sess.get("pwreq", ""), "days_left": pw.get("days_left"),
                                    "expires": pw.get("expires", ""), "max_days": auth.PASSWORD_MAX_DAYS,
                                    "min_password": auth.MIN_PASSWORD_LEN})
        if sess.get("pwreq"):               # 必須先變更密碼:其他頁面與 API 一律不開放
            if path in ("/", "/index.html"):
                return self._redirect("/change-password")
            return self._send(403, {"error": "請先變更密碼", "password_change_required": True})
        if path in ("/", "/index.html"):
            return self._page("index.html")
        if path == "/api/status":
            return self._send(200, status_payload(sess))
        if path == "/api/job":
            return self._send(200, dict(job))
        if path == "/api/settings":
            if sess["role"] != "admin":
                return self._send(403, {"error": "需要管理員權限"})
            return self._send(200, settings_payload(self._ip(), self.headers.get("Host")))
        if path == "/api/users":
            if sess["role"] != "admin":
                return self._send(403, {"error": "需要管理員權限"})
            return self._send(200, users_payload(sess))
        if path == "/api/examples":
            q = parse_qs(u.query)
            mode = (q.get("mode") or ["search"])[0]
            model = (q.get("model") or [""])[0]
            return self._send(200, {"examples": system.generate_dynamic_examples(
                "search" if mode == "search" else "verify", model)})
        self._send(404, {"error": "not found"})

    # ---- POST ----
    def do_POST(self):
        if not (self._check_host() and self._check_origin()):
            return
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._send(415, {"error": "json only"})
        try:
            data = self._body()
        except Exception as e:
            return self._send(400, {"error": str(e)})
        path = urlparse(self.path).path
        if path == "/api/login":
            return self._login(data)
        sess = self._session()
        if sess is None:
            return self._send(401, {"error": "請先登入", "login": True})
        if path == "/api/logout":
            sessions.destroy(sess.get("token"))
            audit("logout", sess["user"], self._ip())
            return self._send(200, {"ok": True}, headers={"Set-Cookie": self._cookie("", clear=True)})
        if path == "/api/password/change":
            return self._password_change(data, sess)
        if sess.get("pwreq"):
            return self._send(403, {"error": "請先變更密碼", "password_change_required": True})
        if path in ADMIN_PATHS and sess["role"] != "admin":
            return self._send(403, {"error": "需要管理員權限"})
        try:
            if path == "/api/query":
                return self._query(data, sess)
            if path == "/api/cancel":
                qid = str(data.get("qid", ""))[:64]
                if not qid:                                  # 舊版前端:取消自己所有的查詢
                    SCHED.cancel_user(sess["user"])
                    return self._send(200, {"ok": True})
                r = SCHED.cancel(qid, sess["user"], sess["role"] == "admin")
                if r == "forbidden":
                    return self._send(403, {"error": "這個查詢不是你送出的"})
                return self._send(200, {"ok": True, "found": r == "ok"})
            if path == "/api/cache/clear":
                n = CACHE.clear() if CACHE else 0
                audit("cache_cleared", sess["user"], self._ip(), entries=n)
                return self._send(200, {"ok": True, "cleared": n})
            if path == "/api/embed/switch":
                code, body = aq.embed_switch(system, SCHED, CACHE, start_job, data.get("model", ""))
                if code == 200 and body.get("started"):
                    audit("embed_switch", sess["user"], self._ip(), model=str(data.get("model", ""))[:80])
                return self._send(code, body)
            if path == "/api/reindex":
                audit("reindex", sess["user"], self._ip())
                ok = start_job("重建索引", system.init_all_documents)
                return self._send(200 if ok else 409, {"started": ok})
            if path == "/api/import":
                return self._import(data, sess)
            if path == "/api/delete":
                names = data.get("filenames")
                if names is None:
                    names = [data.get("filename", "")]
                if not isinstance(names, list) or not names:
                    return self._send(400, {"error": "沒有選取要刪除的檔案"})
                names = list(dict.fromkeys(str(n) for n in names))        # 去重並保留順序
                existing = set(system.list_docs())
                missing = [n for n in names if n not in existing]
                if missing:
                    return self._send(404, {"error": "找不到檔案:" + "、".join(missing[:5])})
                audit("delete", sess["user"], self._ip(), count=len(names), files=names[:50])

                def work():
                    job.update(total=len(names), done=0, results=[])
                    msg, res = system.delete_documents(names, progress=lambda i, n: job.update(done=i))
                    job["results"] = res
                    return msg
                ok = start_job(f"刪除 {len(names)} 份", work)
                return self._send(200 if ok else 409, {"started": ok})
            if path == "/api/users/save":
                code, body = users_save(data, sess, self._ip())
                return self._send(code, body)
            if path == "/api/users/delete":
                code, body = users_delete(data, sess, self._ip())
                return self._send(code, body)
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def _login(self, data):
        ip = self._ip()
        if not auth_enabled():
            return self._send(400, {"error": "尚未啟用登入"})
        if not users.has_users():
            return self._send(503, {"error": "尚未建立任何帳號。請在伺服器上執行:python audit_web.py --add-user <帳號> --role admin",
                                    "no_users": True})
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        k_user = f"u|{ip}|{username.lower()[:64]}"          # 只鎖「來源位址 + 帳號」,不影響其他帳號
        ctx = {"ua": (self.headers.get("User-Agent") or "")[:120], "host": (self.headers.get("Host") or "")[:100]}
        wait = throttle.remaining(k_user)
        if wait:
            audit("login_locked", username[:64], ip, retry=wait, **ctx)      # 被鎖定而拒絕的嘗試也要留下紀錄
            return self._send(429, {"error": f"此帳號登入失敗次數過多,請 {wait} 秒後再試", "retry": wait},
                              headers={"Retry-After": str(wait)})
        invalid = len(username) > 64 or len(password) > 256
        u = None if invalid else users.get(username)
        with login_slots:                                    # 同時最多 4 個密碼雜湊運算,避免大量嘗試拖垮 CPU
            if u:
                ok = auth.verify_password(password, u["hash"])
            else:
                auth.burn_time(password[:256])
                ok = False
        if not ok:
            throttle.fail(k_user)
            # 紀錄內註明原因 (只給管理員看);回給使用者的訊息一律相同,避免被拿來探測帳號是否存在
            audit("login_fail", username[:64], ip,
                  reason="invalid_input" if invalid else ("bad_password" if u else "unknown_user"), **ctx)
            return self._send(401, {"error": "帳號或密碼錯誤"})
        throttle.ok(k_user)
        name, role = u.get("name", username), u.get("role", "user")
        pw = auth.password_state(u)
        if pw["required"] == "initial_expired":
            audit("login_fail", name, ip, reason="initial_password_expired", **ctx)
            return self._send(403, {"error": f"初始密碼已超過 {auth.INITIAL_PASSWORD_DAYS} 天未使用,已失效。請洽管理員重設密碼。"})
        tok = sessions.create(name, role, ph=u["hash"])
        audit("login_ok", name, ip, password_change=pw["required"] or None, **ctx)
        self._send(200, {"ok": True, "user": name, "role": role, "password_change": pw["required"]},
                   headers={"Set-Cookie": self._cookie(tok)})

    def _password_change(self, data, sess):
        """使用者自己變更密碼 (一般變更、首次登入、90 天到期都走這裡)。需輸入目前的密碼。"""
        ip = self._ip()
        if sess.get("anon") or not sess.get("user"):
            return self._send(400, {"error": "尚未啟用登入,沒有密碼可變更"})
        name = sess["user"]
        u = users.get(name)
        cur, new = str(data.get("current", "")), str(data.get("new", ""))
        if len(cur) > 256 or len(new) > 256:
            return self._send(400, {"error": "密碼過長"})
        key = f"p|{ip}|{name.lower()}"
        wait = throttle.remaining(key)
        if wait:
            audit("password_change_locked", name, ip, retry=wait)
            return self._send(429, {"error": f"嘗試次數過多,請 {wait} 秒後再試", "retry": wait})
        with login_slots:
            ok = bool(u) and auth.verify_password(cur, u["hash"])
        if not ok:
            throttle.fail(key)
            audit("password_change_fail", name, ip, reason="bad_current")
            return self._send(400, {"error": "目前的密碼不正確"})
        problem = auth.check_new_password(name, new, cur)
        if problem:
            return self._send(400, {"error": problem})
        throttle.ok(key)
        users.set_password(name, new, must_change=False)
        sessions.destroy_user(name)                       # 其他地方的登入一律失效
        u2 = users.get(name)
        tok = sessions.create(u2.get("name", name), u2.get("role", "user"), ph=u2["hash"])
        audit("password_changed", name, ip, reason=sess.get("pwreq") or "voluntary")
        self._send(200, {"ok": True}, headers={"Set-Cookie": self._cookie(tok)})

    def _import(self, data, sess):
        """一次匯入多個檔案:{"files":[{"filename":..,"content":base64},...]};單檔舊格式也接受。"""
        files = data.get("files")
        if files is None:
            files = [{"filename": data.get("filename", ""), "content": data.get("content", "")}]
        if not isinstance(files, list) or not files:
            return self._send(400, {"error": "沒有收到檔案"})
        tmp_dir = tempfile.mkdtemp(prefix="isms_upload_")
        accepted, rejected, total = {}, [], 0
        for f in files:
            name = os.path.basename(str(f.get("filename", "")).replace("\\", "/"))
            try:
                folder = system.clean_folder(f.get("folder", data.get("folder", "")))
            except ValueError as e:
                rejected.append({"name": name or "(無檔名)", "ok": False, "msg": f"略過:{e}"})
                continue
            rel = f"{folder}/{name}" if folder else name
            if name.startswith(("~$", ".")):
                rejected.append({"name": name, "ok": False, "msg": "略過:Office 暫存檔 / 隱藏檔"})
                continue
            if not name.lower().endswith(core.SUPPORTED_EXTS):
                rejected.append({"name": name or "(無檔名)", "ok": False,
                                 "msg": "略過:只支援 .md / .txt / .docx / .pdf / .xlsx / .xlsm / .xls(舊版 .doc 請先另存為 .docx)"})
                continue
            try:
                raw = base64.b64decode(f.get("content", ""), validate=True)
            except Exception:
                rejected.append({"name": name, "ok": False, "msg": "略過:檔案內容無法解析"})
                continue
            if not raw.strip():
                rejected.append({"name": name, "ok": False, "msg": "略過:檔案是空的"})
                continue
            if len(raw) > MAX_UPLOAD:
                rejected.append({"name": name, "ok": False, "msg": "略過:單檔超過 50 MB"})
                continue
            total += len(raw)
            if total > MAX_BATCH:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return self._send(400, {"error": "單次請求總大小超過 64 MB"})
            sub = os.path.join(tmp_dir, str(len(accepted)))          # 每個檔案一個子目錄,不同目錄的同名檔不會互相覆蓋
            os.makedirs(sub, exist_ok=True)
            path = os.path.join(sub, name)
            with open(path, "wb") as out:
                out.write(raw)
            accepted[rel] = (path, folder)          # 同一目錄、同名檔案以最後一個為準
        if not accepted:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return self._send(400, {"error": "沒有可匯入的檔案", "results": rejected})
        audit("import", sess["user"], self._ip(), files=list(accepted)[:50])

        def work():
            job.update(total=len(accepted) + len(rejected), done=len(rejected), results=list(rejected))
            try:
                for name, (path, folder) in accepted.items():
                    try:
                        msg = system.add_or_update_document(path, progress=lambda s, n=name: job.update(note=f"{n}:{s}"),
                                                            folder=folder)
                        ok = msg.startswith("✅")
                    except Exception as e:
                        msg, ok = f"失敗:{e}", False
                    job["results"].append({"name": name, "ok": ok, "msg": msg})
                    job["done"] += 1
                    job["note"] = ""
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            n_ok = sum(1 for r in job["results"] if r["ok"])
            n = len(job["results"])
            return f"{'完成' if n_ok == n else '⚠️ 部分完成'}:成功匯入 {n_ok} / {n} 份"
        ok = start_job(f"批次匯入 {len(accepted)} 份", work)
        if not ok:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        self._send(200 if ok else 409, {"started": ok, "accepted": len(accepted), "rejected": rejected})

    def _query(self, data, sess):
        mode = "search" if data.get("mode") == "search" else "verify"
        question = str(data.get("query", "")).strip()
        model = str(data.get("model", "")).strip()
        if system.maintenance:
            return self._send(503, {"error": f"系統維護中({system.maintenance}),請稍候再試"})
        if not question:
            return self._send(400, {"error": "請輸入提問"})
        if len(question) > 4000:
            return self._send(400, {"error": "提問過長 (上限 4000 字)"})
        if not system.is_db_ready():
            return self._send(409, {"error": "尚無索引,請先匯入程序書或重建索引"})
        scope = data.get("folders")
        if scope is not None:
            if not isinstance(scope, list):
                return self._send(400, {"error": "folders 格式錯誤"})
            valid = {f["name"] for f in system.list_folders()}
            scope = {str(x) for x in scope}
            if not scope <= valid:
                return self._send(400, {"error": "檢索範圍包含不存在的目錄,請重新整理頁面"})
            if not scope:
                scope = None
        qid = str(data.get("qid", ""))[:64] or None
        user, ip = sess["user"], self._ip()
        scope_txt = "all" if scope is None else f"{len(scope)} folders"
        aq.serve_query(
            self, system, SCHED, CACHE, mode=mode, question=question, model=model, scope=scope, user=user, qid=qid,
            no_cache=bool(data.get("no_cache")),
            audit=lambda **d: audit("query", user, ip, mode=mode, model=model, scope=scope_txt, **d))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    ssl_ctx = None

    def get_request(self):
        sock, addr = self.socket.accept()
        if self.ssl_ctx and not CFG["proxy_protocol"]:      # 握手延後到工作執行緒第一次讀取,慢速連線不會卡住 accept
            sock = self.ssl_ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ssl.SSLError, OSError)):      # 握手失敗、連線中斷:不印堆疊
            return
        super().handle_error(request, client_address)


def manage_users(a):
    """帳號管理指令;回傳 True 表示已處理 (程式不再啟動伺服器)。"""
    if a.list_users:
        rows = users.list()
        print("尚未建立任何帳號。" if not rows else "\n".join(f"{n}\t{r}" for n, r in rows))
        return True
    if a.del_user:
        try:
            users.delete(a.del_user)
        except ValueError as e:
            sys.exit(f"失敗:{e}")
        alog.write("user_deleted", "(cli)", "", target=a.del_user)
        print(f"已刪除帳號 {a.del_user}")
        return True
    if a.add_user:
        name = a.add_user.strip()
        existing = users.get(name)
        role = a.role or (existing or {}).get("role") or ("admin" if users.admin_count() == 0 else "user")
        if a.default_password:
            pw = name
        elif a.password_stdin:
            pw = sys.stdin.readline().rstrip("\r\n")
        else:
            if not sys.stdin.isatty():
                sys.exit("失敗:這個指令要在互動式終端機輸入密碼。用 Docker 時請在指令加上 -it (例如 docker exec -it ...);"
                         "要從腳本傳入密碼,請改用 --password-stdin。")
            try:
                pw = getpass.getpass(f"{'更新' if existing else '新增'}帳號 {name} 的密碼 (至少 {auth.MIN_PASSWORD_LEN} 字元): ")
                if pw != getpass.getpass("再輸入一次: "):
                    sys.exit("兩次輸入不一致,未變更。")
            except (EOFError, KeyboardInterrupt):
                sys.exit("已取消,未變更。")
        problem = "" if a.default_password else auth.check_password_strength(pw)
        if problem:
            sys.exit(f"失敗:{problem}")
        try:
            users.set_user(name, pw, role, must_change=a.default_password)
        except ValueError as e:
            sys.exit(f"失敗:{e}")
        alog.write("user_set", "(cli)", "", target=name, role=role, updated=bool(existing))
        print(f"已{'更新' if existing else '建立'}帳號 {name} (角色:{role})"
              + (f"\n預設密碼與帳號相同,首次登入必須變更;{auth.INITIAL_PASSWORD_DAYS} 天內未登入變更即失效。" if a.default_password else ""))
        return True
    return False


def show_log(a):
    """查看稽核記錄 (含已輪替的舊檔)。例:--show-log --log-event login_fail,login_locked --log-last 100"""
    if not a.show_log:
        return False
    events = {e.strip() for e in (a.log_event or "").split(",") if e.strip()}
    rows = [r for r in alog.read()
            if (not events or r.get("event") in events) and (not a.log_user or str(r.get("user", "")).lower() == a.log_user.lower())]
    rows = rows[-a.log_last:] if a.log_last > 0 else rows
    if not rows:
        print("沒有符合的記錄。")
        return True
    for r in rows:
        if a.log_json:
            print(json.dumps(r, ensure_ascii=False))
            continue
        extra = " ".join(f"{k}={v}" for k, v in r.items() if k not in ("time", "event", "user", "ip") and v != "")
        print(f"{r.get('time', '')}\t{r.get('event', '')}\t{r.get('user', '') or '-'}\t{r.get('ip', '') or '-'}\t{extra}")
    return True


def main():
    global system
    env = os.environ.get
    ap = argparse.ArgumentParser(description="ISMS 條文檢索網頁版")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--host", default="127.0.0.1",
                    help="綁定位址。預設只限本機;Docker 內須用 0.0.0.0,並由 docker 控制對外發佈的位址")
    ap.add_argument("--https", action="store_true", default=env("ISMS_HTTPS") == "1", help="啟用 HTTPS (環境變數 ISMS_HTTPS=1)")
    ap.add_argument("--cert", default=env("ISMS_TLS_CERT"), help="憑證檔 (PEM);未提供則自動產生自簽憑證")
    ap.add_argument("--key", default=env("ISMS_TLS_KEY"), help="私鑰檔 (PEM)")
    ap.add_argument("--tls-hosts", default=env("ISMS_TLS_HOSTS", ""),
                    help="自簽憑證要包含的主機名稱或 IP,逗號分隔 (環境變數 ISMS_TLS_HOSTS)")
    ap.add_argument("--allowed-hosts", default=env("ISMS_ALLOWED_HOSTS", ""),
                    help="允許的連線網址主機名稱,逗號分隔;從其他電腦連線時必填 (環境變數 ISMS_ALLOWED_HOSTS)")
    ap.add_argument("--allow-ip-hosts", action="store_true",
                    help="允許用任何 IP 位址連線 (電腦 IP 由 DHCP 配發、會變動時使用);僅在已啟用登入時生效 (環境變數 ISMS_ALLOW_IP_HOSTS=1)")
    ap.add_argument("--require-auth", action="store_true", help="強制登入:即使尚未建立帳號也不開放使用 (環境變數 ISMS_REQUIRE_AUTH=1)")
    ap.add_argument("--add-user", metavar="帳號", help="建立帳號,或對已存在的帳號改密碼")
    ap.add_argument("--role", choices=auth.ROLES, help="角色:admin 可匯入/刪除/重建索引,user 只能檢索 (預設:第一個帳號為 admin)")
    ap.add_argument("--password-stdin", action="store_true", help="從標準輸入讀密碼 (給腳本用;一般請不加,改用互動輸入)")
    ap.add_argument("--default-password", action="store_true",
                    help="搭配 --add-user:密碼設成與帳號相同,使用者首次登入必須變更 (初始密碼 7 天內未使用即失效)")
    ap.add_argument("--del-user", metavar="帳號")
    ap.add_argument("--list-users", action="store_true")
    ap.add_argument("--show-log", action="store_true", help="查看稽核記錄 (登入成功 / 失敗 / 鎖定、匯入、刪除…)")
    ap.add_argument("--log-event", metavar="事件", help="只看指定事件,逗號分隔,例如 login_fail,login_locked")
    ap.add_argument("--log-user", metavar="帳號", help="只看指定帳號")
    ap.add_argument("--log-last", type=int, default=50, metavar="N", help="只看最後 N 筆 (預設 50;0 = 全部)")
    ap.add_argument("--log-json", action="store_true", help="輸出 JSON 格式 (方便匯出或交給其他工具)")
    ap.add_argument("--proxy-protocol", action="store_true", default=os.environ.get("ISMS_PROXY_PROTOCOL") == "1",
                    help="連線前方有 HAProxy 這類代理並使用 send-proxy 時,取得真實來源位址 (環境變數 ISMS_PROXY_PROTOCOL=1)。"
                         "啟用後每個連線都必須先送 PROXY 標頭,埠號只能開放給代理本身")
    a = ap.parse_args()

    if manage_users(a) or show_log(a):
        return
    if a.proxy_protocol:
        CFG["proxy_protocol"] = True
    if a.require_auth:
        CFG["require_auth"] = True
    if a.allow_ip_hosts:
        CFG["allow_ip"] = True
    split = lambda s: [x.strip() for x in (s or "").split(",") if x.strip()]
    tls_hosts = split(a.tls_hosts)
    for h in split(a.allowed_hosts) + tls_hosts:
        h = h.lower()
        CFG["allowed"].add(f"[{h}]" if ":" in h and not h.startswith("[") else h)       # IPv6 要加方括號

    ssl_ctx, fp = None, ""
    if a.https or a.cert or a.key:
        try:
            if a.cert and a.key:
                cert, key = a.cert, a.key
                CFG["hsts"] = True          # 使用者自備的正式憑證才送 HSTS (自簽憑證送了會讓瀏覽器無法略過警告)
                CFG["cert_custom"] = True
            else:
                cert, key, fp = auth.ensure_self_signed(os.path.join(DATA_DIR, "tls"), tls_hosts)
            ssl_ctx = auth.make_ssl_context(cert, key)
            try:
                CFG["tls_info"] = auth.cert_info(cert)
            except Exception:
                CFG["tls_info"] = None
        except ImportError:
            sys.exit("產生自簽憑證需要 cryptography 套件:pip install cryptography (或用 --cert / --key 提供憑證)")
        except Exception as e:
            sys.exit(f"HTTPS 設定失敗:{e}")
        CFG["tls"] = True

    system = core.AuditComplianceSystem()
    global CACHE
    CACHE = aq.SemanticCache(
        lambda t: system.embedding_fn(t), threshold=aq.cache_threshold(system),
        max_entries=_env_num("ISMS_CACHE_MAX", 500), ttl_seconds=_env_num("ISMS_CACHE_TTL_HOURS", 24, float) * 3600,
        enabled=os.environ.get("ISMS_CACHE", "1") != "0")
    local_only = a.host in ("127.0.0.1", "localhost", "::1")
    if not local_only:
        if not auth_enabled():
            print(f"⚠️ 已綁定 {a.host} 且尚未啟用登入:請確認對外埠號只開放給本機 (docker 請用 127.0.0.1:埠號 發佈),或先建立帳號。")
        elif not CFG["tls"]:
            print("⚠️ 已啟用登入但沒有 HTTPS:密碼會以明文在網路上傳送,建議加上 --https。")
    if CFG["require_auth"] and not users.has_users():
        print("⚠️ 已要求登入但尚未建立帳號,目前沒有人能使用。請執行:python audit_web.py --add-user <帳號> --role admin")
    try:
        httpd = Server((a.host, a.port), Handler)
    except OSError as e:
        sys.exit(f"無法使用連接埠 {a.port}:{e}\n可改用 --port 其他數字,或確認是否已有另一個視窗在執行。")
    httpd.ssl_ctx = ssl_ctx
    CFG["bind"] = (a.host, a.port)
    scheme = "https" if ssl_ctx else "http"
    url = f"{scheme}://127.0.0.1:{a.port}"
    print(f"ISMS 條文檢索 (網頁版) 已啟動:{url}")
    print(f"  登入:{'已啟用 (' + str(len(users.list())) + ' 個帳號)' if auth_enabled() else '未啟用 (僅本機使用)'}"
          f"　HTTPS:{'已啟用' if ssl_ctx else '未啟用'}"
          f"　IP 連線:{'允許任何 IP' if CFG['allow_ip'] and auth_enabled() else '僅限名單內名稱'}"
          f"　真實來源位址:{'由代理 (PROXY protocol) 提供' if CFG['proxy_protocol'] else '直接連線位址'}")
    if fp:
        print(f"  自簽憑證指紋 (SHA-256):{fp}\n  瀏覽器會顯示「不安全」警告,核對指紋後可繼續;或改用 --cert/--key 提供公司憑證。")
    print(f"  同時分析:{SCHED.slots} 人 (其餘排隊,最多 {SCHED.max_queue} 人)"
          f"　語意快取:{'相似度 >= %.0f%%' % (CACHE.threshold * 100) if CACHE.enabled else '關閉'}")
    print("關閉此視窗或按 Ctrl+C 即可結束。")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
