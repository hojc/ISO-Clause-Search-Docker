# -*- coding: utf-8 -*-
"""
帳號驗證、連線階段 (session)、登入節流、稽核記錄與自簽 HTTPS 憑證。
只用標準函式庫;產生自簽憑證時才需要 cryptography。
"""
import base64
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import ssl
import threading
import time

PBKDF2_ITER = 600_000
MIN_PASSWORD_LEN = 10
ROLES = ("admin", "user")


def _env_days(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


PASSWORD_MAX_DAYS = _env_days("ISMS_PASSWORD_MAX_DAYS", 90)          # 密碼使用上限天數;0 = 不強制定期更換
PASSWORD_WARN_DAYS = 14                                              # 到期前幾天開始提醒
INITIAL_PASSWORD_DAYS = _env_days("ISMS_INITIAL_PASSWORD_DAYS", 7)   # 管理員給的初始密碼有效天數;0 = 不限
NAME_RE = re.compile(r'^[A-Za-z0-9._@-]{1,64}$')


def _b64(b):
    return base64.b64encode(b).decode("ascii")


def hash_password(password, iterations=PBKDF2_ITER):
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        calc = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt), int(it))
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except Exception:
        return False


_dummy = None


def burn_time(password):
    """帳號不存在時也做一次同樣成本的雜湊,避免從回應時間猜出帳號是否存在。"""
    global _dummy
    if _dummy is None:
        _dummy = hash_password("not-a-real-password")
    verify_password(password, _dummy)


def check_password_strength(password):
    if len(password) < MIN_PASSWORD_LEN:
        return f"密碼至少 {MIN_PASSWORD_LEN} 個字元"
    if password.lower() == password or password.upper() == password:
        if not re.search(r'\d', password):
            return "密碼請混合大小寫字母或數字"
    return ""


def check_new_password(name, new, current=""):
    """變更密碼時的檢查:強度、不能與帳號相同 (那是預設密碼)、不能與目前密碼相同。"""
    problem = check_password_strength(new)
    if problem:
        return problem
    if new.lower() == (name or "").lower():
        return "新密碼不能與帳號相同"
    if current and new == current:
        return "新密碼不能與目前的密碼相同"
    return ""


def password_state(u, now=None):
    """回傳這個帳號的密碼狀態:
    required: "" (正常) | "initial" (初始密碼,首次登入必須變更) | "expired" (超過使用期限)
              | "initial_expired" (初始密碼放太久未使用,需管理員重設)
    days_left: 距離到期的天數 (不強制定期更換時為 None);expires: 到期日 (YYYY-MM-DD) 或 ""。"""
    now = now or datetime.datetime.now()
    try:
        changed = datetime.datetime.fromisoformat(u.get("pw_changed") or u.get("created") or "")
    except ValueError:
        changed = None
    age = (now - changed).total_seconds() / 86400 if changed else 0
    days_left, expires = None, ""
    if PASSWORD_MAX_DAYS and changed:
        exp = changed + datetime.timedelta(days=PASSWORD_MAX_DAYS)
        days_left = int((exp - now).total_seconds() // 86400)
        expires = exp.date().isoformat()
    required = ""
    if u.get("must_change"):
        required = "initial_expired" if (INITIAL_PASSWORD_DAYS and changed and age > INITIAL_PASSWORD_DAYS) else "initial"
    elif days_left is not None and (now - changed).days >= PASSWORD_MAX_DAYS:
        required = "expired"
    return {"required": required, "days_left": days_left, "expires": expires,
            "changed": changed.isoformat(timespec="seconds") if changed else ""}


class UserStore:
    """使用者存在 users.json (權限 0600);每次依檔案修改時間重新載入,新增或刪除帳號不必重啟服務。"""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._mtime = None
        self._users = {}

    def _load(self):
        try:
            mt = os.stat(self.path).st_mtime_ns
        except FileNotFoundError:
            self._mtime, self._users = None, {}
            return
        if mt != self._mtime:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._users = {k.lower(): v for k, v in (data.get("users") or {}).items()}
            except Exception:
                self._users = {}
            self._mtime = mt

    def _save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"users": self._users}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._mtime = os.stat(self.path).st_mtime_ns

    def has_users(self):
        with self._lock:
            self._load()
            return bool(self._users)

    def get(self, name):
        with self._lock:
            self._load()
            return self._users.get((name or "").lower())

    def list(self):
        with self._lock:
            self._load()
            return [(k, v.get("role", "user")) for k, v in sorted(self._users.items())]

    def admin_count(self):
        with self._lock:
            self._load()
            return sum(1 for v in self._users.values() if v.get("role") == "admin")

    def set_user(self, name, password, role, must_change=False):
        if not NAME_RE.match(name or ""):
            raise ValueError("帳號只能用英數字與 . _ @ -,最長 64 字元")
        if role not in ROLES:
            raise ValueError("角色必須是 admin 或 user")
        with self._lock:
            self._load()
            old = self._users.get(name.lower())
            if old and old.get("role") == "admin" and role != "admin" and \
                    sum(1 for v in self._users.values() if v.get("role") == "admin") <= 1:
                raise ValueError("不能把最後一位管理員降為一般使用者")
            now = datetime.datetime.now().isoformat(timespec="seconds")
            self._users[name.lower()] = {"hash": hash_password(password), "role": role, "name": (old or {}).get("name", name),
                                         "created": (old or {}).get("created") or now,
                                         "pw_changed": now, "must_change": bool(must_change)}
            self._save()

    def set_password(self, name, password, must_change=False):
        """只換密碼,保留角色與其他欄位;記錄變更時間 (用來計算 90 天期限)。"""
        with self._lock:
            self._load()
            u = self._users.get((name or "").lower())
            if not u:
                raise ValueError("找不到該帳號")
            u["hash"] = hash_password(password)
            u["pw_changed"] = datetime.datetime.now().isoformat(timespec="seconds")
            u["must_change"] = bool(must_change)
            self._save()

    def set_role(self, name, role):
        """只改角色,不動密碼 (登入中的連線階段不受影響)。"""
        if role not in ROLES:
            raise ValueError("角色必須是 admin 或 user")
        with self._lock:
            self._load()
            u = self._users.get((name or "").lower())
            if not u:
                raise ValueError("找不到該帳號")
            if u.get("role") == "admin" and role != "admin" and \
                    sum(1 for v in self._users.values() if v.get("role") == "admin") <= 1:
                raise ValueError("不能把最後一位管理員降為一般使用者")
            u["role"] = role
            self._save()

    def delete(self, name):
        with self._lock:
            self._load()
            u = self._users.get((name or "").lower())
            if not u:
                raise ValueError("找不到該帳號")
            if u.get("role") == "admin" and sum(1 for v in self._users.values() if v.get("role") == "admin") <= 1:
                raise ValueError("不能刪除最後一位管理員")
            del self._users[name.lower()]
            self._save()


class SessionStore:
    def __init__(self, idle_hours=8.0, max_hours=24.0):
        self.idle = idle_hours * 3600
        self.max = max_hours * 3600
        self._s = {}
        self._lock = threading.Lock()

    def create(self, user, role, ph=""):
        tok = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._purge(now)
            self._s[tok] = {"user": user, "role": role, "created": now, "last": now, "ph": ph}
        return tok

    def get(self, tok):
        if not tok:
            return None
        now = time.time()
        with self._lock:
            s = self._s.get(tok)
            if not s:
                return None
            if now - s["last"] > self.idle or now - s["created"] > self.max:
                del self._s[tok]
                return None
            s["last"] = now
            return dict(s)

    def destroy(self, tok):
        with self._lock:
            self._s.pop(tok, None)

    def destroy_user(self, user):
        with self._lock:
            for k in [k for k, v in self._s.items() if v["user"].lower() == user.lower()]:
                del self._s[k]

    def _purge(self, now):
        for k in [k for k, v in self._s.items() if now - v["last"] > self.idle or now - v["created"] > self.max]:
            del self._s[k]


class LoginThrottle:
    """連續登入失敗後鎖定一段時間 (第 8 次失敗起鎖 30 秒,之後每次加倍,最長 5 分鐘);閒置超過上限時間後歸零。
    鎖定的單位是「來源位址 + 帳號」,不是整個來源位址:在 Docker 轉送下所有人的來源位址都相同,
    以整個位址鎖定會讓一個人亂試就鎖住所有人。"""

    def __init__(self, free=8, base=30, cap=300):
        self.free, self.base, self.cap = free, base, cap
        self._d = {}
        self._lock = threading.Lock()

    def remaining(self, key):
        with self._lock:
            e = self._d.get(key)
            return max(0, int(e["until"] - time.time())) if e else 0

    def fail(self, key, free=None):
        free = self.free if free is None else free
        now = time.time()
        with self._lock:
            if len(self._d) > 5000:
                self._d = {k: v for k, v in self._d.items() if now - v["last"] < self.cap}
            e = self._d.get(key)
            if not e or now - e["last"] > self.cap:
                e = {"n": 0, "until": 0, "last": now}
            e["n"] += 1
            e["last"] = now
            if e["n"] >= free:
                e["until"] = now + min(self.cap, self.base * 2 ** (e["n"] - free))
            self._d[key] = e

    def ok(self, key):
        with self._lock:
            self._d.pop(key, None)


class AccessLog:
    """登入與管理動作的稽核記錄 (每行一筆 JSON)。不記錄提問內容與密碼。
    單檔超過 5 MB 就輪替 (access.log.1 … access.log.10,最多保留 10 份舊檔,約 55 MB);時間含時區。"""
    MAX_BYTES = 5 * 1024 * 1024
    KEEP = 10

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()

    def _rotate(self):
        for i in range(self.KEEP, 0, -1):
            src = self.path if i == 1 else f"{self.path}.{i - 1}"
            if os.path.exists(src):
                os.replace(src, f"{self.path}.{i}")

    def write(self, event, user="", ip="", **detail):
        rec = {"time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
               "event": event, "user": user, "ip": ip}
        rec.update(detail)
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.MAX_BYTES:
                    self._rotate()
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    def read(self):
        """依時間順序讀出所有紀錄 (含已輪替的舊檔);壞掉的行略過。"""
        files = [f"{self.path}.{i}" for i in range(self.KEEP, 0, -1)] + [self.path]
        out = []
        for p in files:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for ln in f:
                        try:
                            out.append(json.loads(ln))
                        except ValueError:
                            continue
            except OSError:
                continue
        return out


_PROXY_V1_RE = re.compile(rb'^PROXY (TCP4|TCP6) ([0-9a-fA-F:.]{2,45}) ([0-9a-fA-F:.]{2,45}) (\d{1,5}) (\d{1,5})$')


def read_proxy_header(sock, timeout=5.0):
    """讀取 PROXY protocol v1 標頭 (HAProxy 的 send-proxy 會送出),回傳 (來源 IP, 來源埠);
    PROXY UNKNOWN 回傳 None;格式不對就丟出 ConnectionError (連線應直接中斷)。"""
    sock.settimeout(timeout)
    buf = b""
    while not buf.endswith(b"\r\n"):
        ch = sock.recv(1)
        if not ch or len(buf) >= 107:
            raise ConnectionError("PROXY header missing or too long")
        buf += ch
    line = buf[:-2]
    if line == b"PROXY UNKNOWN" or line.startswith(b"PROXY UNKNOWN "):
        return None
    m = _PROXY_V1_RE.match(line)
    if not m:
        raise ConnectionError("bad PROXY header")
    ip = m.group(2).decode("ascii")
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        raise ConnectionError("bad PROXY source address")
    return ip, int(m.group(4))


# ---------------- HTTPS ----------------
def _san_list(hosts):
    from cryptography import x509
    names, seen = [], set()
    for h in ["localhost", "127.0.0.1", "::1"] + list(hosts):
        h = h.strip()
        if not h or h.lower() in seen:
            continue
        seen.add(h.lower())
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(h)))
        except ValueError:
            names.append(x509.DNSName(h))
    return names


def ensure_self_signed(tls_dir, hosts):
    """沒有提供憑證時,在 tls_dir 產生自簽憑證 (ECDSA P-256,有效 397 天,主機名稱寫入 SAN)。
    由本程式產生的憑證會在 30 天內到期、或主機名稱清單改變時自動重新產生。回傳 (cert, key, 指紋)。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    os.makedirs(tls_dir, exist_ok=True)
    cert_p, key_p = os.path.join(tls_dir, "server.crt"), os.path.join(tls_dir, "server.key")
    marker = os.path.join(tls_dir, "selfsigned.marker")
    want = {(type(n).__name__, str(n.value)) for n in _san_list(hosts)}
    if os.path.exists(cert_p) and os.path.exists(key_p):
        try:
            cert = x509.load_pem_x509_certificate(open(cert_p, "rb").read())
            have = {(type(n).__name__, str(n.value)) for n in
                    cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value}
            exp = cert.not_valid_after_utc if hasattr(cert, "not_valid_after_utc") else cert.not_valid_after
            soon = exp.replace(tzinfo=None) - datetime.datetime.utcnow() < datetime.timedelta(days=30)
            if not os.path.exists(marker) or (want <= have and not soon):
                return cert_p, key_p, cert.fingerprint(hashes.SHA256()).hex(":").upper()
        except Exception:
            if not os.path.exists(marker):
                raise
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ISMS Clause Search")])
    now = datetime.datetime.utcnow()
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=397))
            .add_extension(x509.SubjectAlternativeName(_san_list(hosts)), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    fd = os.open(key_p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(cert_p, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    open(marker, "w").write("generated by audit_web\n")
    return cert_p, key_p, cert.fingerprint(hashes.SHA256()).hex(":").upper()


def cert_info(cert_path):
    """讀憑證檔 (只讀公開的憑證,不碰私鑰),回傳指紋、到期日、剩餘天數與涵蓋的名稱。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    c = x509.load_pem_x509_certificate(open(cert_path, "rb").read())
    na = c.not_valid_after_utc if hasattr(c, "not_valid_after_utc") else c.not_valid_after
    if na.tzinfo is None:
        na = na.replace(tzinfo=datetime.timezone.utc)
    try:
        san = [str(n.value) for n in c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value]
    except x509.ExtensionNotFound:
        san = []
    return {"fingerprint": c.fingerprint(hashes.SHA256()).hex(":").upper(), "not_after": na.date().isoformat(),
            "days_left": (na - datetime.datetime.now(datetime.timezone.utc)).days, "san": san}


def make_ssl_context(cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
