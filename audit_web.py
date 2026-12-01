# -*- coding: utf-8 -*-
"""
ISMS 程序書條文檢索 —— 本機網頁版

啟動:  python3 audit_web.py            (預設 http://127.0.0.1:8765 ,會自動開啟瀏覽器)
       python3 audit_web.py --port 9000 --no-browser

只綁定 127.0.0.1,僅限本機使用。檢索核心沿用 audit_core.py,不需要 Tkinter。
"""
import argparse
import base64
import json
import os
import sys
import re
import shutil
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

import audit_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
MAX_UPLOAD = 20 * 1024 * 1024          # 單檔上限 20 MB
MAX_BATCH = 40 * 1024 * 1024           # 一次匯入的總大小上限 40 MB
LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]"}
system = None
query_lock = threading.Lock()           # 同時只跑一個查詢 (本機單人使用)
job = {"running": False, "name": "", "message": "", "ok": True}
job_lock = threading.Lock()


def start_job(name, fn):
    """重建索引 / 匯入 / 刪除:背景執行,前端輪詢 /api/job。"""
    with job_lock:
        if job["running"]:
            return False
        job.update(running=True, name=name, message="", ok=True, total=0, done=0, results=[])

    def run():
        try:
            msg = fn()
            job.update(message=str(msg), ok=not str(msg).startswith(("錯誤", "刪除失敗", "發生錯誤")))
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
                "models": [], "embed_ok": False, "embed_model": core.EMBED_MODEL}
    chat = [n for n in names if not re.search(r'embed|bge|minilm|rerank', n, re.IGNORECASE)]
    embed_ok = any(n == core.EMBED_MODEL or n.startswith(core.EMBED_MODEL + ":") for n in names)
    return {"ollama_ok": True, "ollama_url": core.OLLAMA_BASE, "models": chat, "embed_ok": embed_ok,
            "embed_model": core.EMBED_MODEL}


def status_payload():
    docs = system.list_docs()
    try:
        chunks = system.collection.count()
    except Exception:
        chunks = 0
    out = {"docs": docs, "chunks": chunks, "ready": chunks > 0, "job": dict(job), "busy": query_lock.locked()}
    out.update(ollama_state())
    return out


def _hostname(netloc):
    """'localhost:8765' → 'localhost';只認本機名稱 (容器內對外埠號可能與本機不同,所以不比對埠號)。"""
    h = (netloc or "").strip().lower()
    if h.startswith("["):
        return h.split("]")[0] + "]"
    return h.rsplit(":", 1)[0] if ":" in h else h


class Handler(BaseHTTPRequestHandler):
    server_version = "ISMSSearch/1"

    def log_message(self, fmt, *args):      # 安靜一點
        pass

    # ---- 安全檢查:只接受本機網址 (擋 DNS rebinding 與跨站請求) ----
    def _check_host(self):
        if _hostname(self.headers.get("Host")) not in LOCAL_HOSTNAMES:
            self._send(403, {"error": "forbidden host"})
            return False
        return True

    def _check_origin(self):
        origin = self.headers.get("Origin")
        if origin and _hostname(urlparse(origin).netloc) not in LOCAL_HOSTNAMES:
            self._send(403, {"error": "forbidden origin"})
            return False
        return True

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        body = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BATCH * 2:
            raise ValueError("內容過大")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    # ---- GET ----
    def do_GET(self):
        if not self._check_host():
            return
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if u.path == "/api/status":
            return self._send(200, status_payload())
        if u.path == "/api/job":
            return self._send(200, dict(job))
        if u.path == "/api/examples":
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
        try:
            if path == "/api/query":
                return self._query(data)
            if path == "/api/cancel":
                system.cancel_event.set()
                return self._send(200, {"ok": True})
            if path == "/api/reindex":
                ok = start_job("重建索引", system.init_all_documents)
                return self._send(200 if ok else 409, {"started": ok})
            if path == "/api/import":
                return self._import(data)
            if path == "/api/delete":
                name = str(data.get("filename", ""))
                if name not in system.list_docs():
                    return self._send(404, {"error": "找不到該檔案"})
                ok = start_job("刪除", lambda: system.delete_document(name))
                return self._send(200 if ok else 409, {"started": ok})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def _import(self, data):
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
            if not name.lower().endswith(core.SUPPORTED_EXTS):
                rejected.append({"name": name or "(無檔名)", "ok": False, "msg": "略過:只支援 .md / .txt / .docx(舊版 .doc 請先另存為 .docx)"})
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
                rejected.append({"name": name, "ok": False, "msg": "略過:單檔超過 20 MB"})
                continue
            total += len(raw)
            if total > MAX_BATCH:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return self._send(400, {"error": "一次匯入的總大小超過 40 MB,請分批匯入"})
            path = os.path.join(tmp_dir, name)
            with open(path, "wb") as out:
                out.write(raw)
            accepted[name] = path          # 同名檔案以最後一個為準
        if not accepted:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return self._send(400, {"error": "沒有可匯入的檔案", "results": rejected})

        def work():
            job.update(total=len(accepted) + len(rejected), done=len(rejected), results=list(rejected))
            try:
                for name, path in accepted.items():
                    try:
                        msg = system.add_or_update_document(path)
                        ok = msg.startswith("✅")
                    except Exception as e:
                        msg, ok = f"失敗:{e}", False
                    job["results"].append({"name": name, "ok": ok, "msg": msg})
                    job["done"] += 1
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            n_ok = sum(1 for r in job["results"] if r["ok"])
            n = len(job["results"])
            return f"{'完成' if n_ok == n else '⚠️ 部分完成'}:成功匯入 {n_ok} / {n} 份"
        ok = start_job(f"批次匯入 {len(accepted)} 份", work)
        if not ok:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        self._send(200 if ok else 409, {"started": ok, "accepted": len(accepted), "rejected": rejected})

    def _query(self, data):
        mode = "search" if data.get("mode") == "search" else "verify"
        question = str(data.get("query", "")).strip()
        model = str(data.get("model", "")).strip()
        if not question:
            return self._send(400, {"error": "請輸入提問"})
        if not system.is_db_ready():
            return self._send(409, {"error": "尚無索引,請先匯入程序書或重建索引"})
        if not query_lock.acquire(blocking=False):
            return self._send(409, {"error": "上一個查詢還在進行中"})
        # NDJSON 串流:{"stage":..} / {"progress":n} ... 最後 {"result":..,"elapsed":..}
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        alive = {"ok": True}

        def emit(obj):
            if not alive["ok"]:
                return
            try:
                self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                alive["ok"] = False
                system.cancel_event.set()        # 使用者關掉頁面 → 中止 LLM
        last = {"t": 0.0}

        def progress(text):
            now = time.time()
            if now - last["t"] > 0.3:
                last["t"] = now
                emit({"progress": len(text)})
        try:
            system.cancel_event.clear()
            system.stage = lambda s: emit({"stage": s})
            t0 = time.time()
            fn = system.search_reverse if mode == "search" else system.verify_forward
            try:
                res = fn(question, model, progress)
            except Exception as e:
                res = f"發生錯誤:{e}"
            emit({"result": res, "elapsed": round(time.time() - t0, 2), "mode": mode, "model": model})
        finally:
            system.stage = lambda s: None
            query_lock.release()


def main():
    global system
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--host", default="127.0.0.1",
                    help="綁定位址。預設只限本機;Docker 內須用 0.0.0.0,並由 docker 只對 127.0.0.1 發佈埠號")
    a = ap.parse_args()
    system = core.AuditComplianceSystem()
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"⚠️ 已綁定 {a.host}:請確認對外埠號只開放給本機 (docker 請用 127.0.0.1:埠號 發佈)。")
    try:
        httpd = ThreadingHTTPServer((a.host, a.port), Handler)
    except OSError as e:
        sys.exit(f"無法使用連接埠 {a.port}:{e}\n可改用 --port 其他數字,或確認是否已有另一個視窗在執行。")
    url = f"http://127.0.0.1:{a.port}"
    print(f"ISMS 條文檢索 (網頁版) 已啟動:{url}\n關閉此視窗或按 Ctrl+C 即可結束。")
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
