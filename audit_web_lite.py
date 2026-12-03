# -*- coding: utf-8 -*-
"""
ISMS 程序書條文檢索 —— 精簡版 (Python 直接執行)

功能與網頁版相同 (反向檢索、正向查核、匯入 md/txt/docx/pdf/xlsx、刪除、重建索引、自動偵測模型),
但沒有:帳號登入、HTTPS、主機名稱 / 來源限制、稽核記錄。

    python3 audit_web_lite.py                  → http://127.0.0.1:8765
    python3 audit_web_lite.py --port 9000
    python3 audit_web_lite.py --host 0.0.0.0   → 區網內任何人都能使用 (沒有任何驗證!)

檢索核心沿用 audit_core.py,介面使用 web/index_lite.html。
"""
import argparse
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests

import audit_core as core
import audit_queue as aq

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
MAX_UPLOAD = 50 * 1024 * 1024
MAX_BATCH = 64 * 1024 * 1024

system = None


def _env_num(name, default, cast=int):
    try:
        return cast(os.environ.get(name, default))
    except ValueError:
        return cast(default)


# 同時分析人數要與 Ollama 的 OLLAMA_NUM_PARALLEL 一致 (預設 1);超過的人排隊並看得到前面還有幾人
SCHED = aq.QueryScheduler(slots=_env_num("ISMS_MAX_PARALLEL", 1), max_queue=_env_num("ISMS_MAX_QUEUE", 20),
                          max_wait=_env_num("ISMS_QUEUE_TIMEOUT", 900, float))
CACHE = None
job = {"running": False, "name": "", "message": "", "ok": True}
job_lock = threading.Lock()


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
    """即時偵測 Ollama 目前安裝的模型。"""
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


def status_payload():
    docs = system.list_docs()
    try:
        chunks = system.collection.count()
    except Exception:
        chunks = 0
    out = {"docs": docs, "folders": system.list_folders(), "chunks": chunks, "ready": chunks > 0, "job": dict(job),
           "busy": SCHED.stats()["running"] > 0, "queue": SCHED.stats(),
           "cache": CACHE.stats() if CACHE else {"enabled": False},
           "auth": {"enabled": False, "user": "", "role": "admin"}}
    out.update(ollama_state())
    try:
        out["embed"] = system.embed_overview()
    except Exception as e:
        out["embed"] = {"current": system.embed_model, "models": [], "error": str(e), "maintenance": system.maintenance}
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "ISMSSearchLite/1"
    timeout = 120

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        body = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BATCH * 2:
            raise ValueError("內容過大")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index_lite.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/healthz":
            return self._send(200, {"ok": True})
        if path == "/api/status":
            return self._send(200, status_payload())
        if path == "/api/job":
            return self._send(200, dict(job))
        if path == "/api/examples":
            q = parse_qs(u.query)
            mode = (q.get("mode") or ["search"])[0]
            model = (q.get("model") or [""])[0]
            return self._send(200, {"examples": system.generate_dynamic_examples(
                "search" if mode == "search" else "verify", model)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            data = self._body()
        except Exception as e:
            return self._send(400, {"error": str(e)})
        path = urlparse(self.path).path
        try:
            if path == "/api/query":
                return self._query(data)
            if path == "/api/cancel":
                qid = str(data.get("qid", ""))[:64]
                if qid:
                    SCHED.cancel(qid, is_admin=True)
                return self._send(200, {"ok": True})
            if path == "/api/cache/clear":
                return self._send(200, {"ok": True, "cleared": CACHE.clear() if CACHE else 0})
            if path == "/api/embed/switch":
                code, body = aq.embed_switch(system, SCHED, CACHE, start_job, data.get("model", ""))
                return self._send(code, body)
            if path == "/api/reindex":
                ok = start_job("重建索引", system.init_all_documents)
                return self._send(200 if ok else 409, {"started": ok})
            if path == "/api/import":
                return self._import(data)
            if path == "/api/delete":
                names = data.get("filenames")
                if names is None:
                    names = [data.get("filename", "")]
                if not isinstance(names, list) or not names:
                    return self._send(400, {"error": "沒有選取要刪除的檔案"})
                names = list(dict.fromkeys(str(n) for n in names))
                existing = set(system.list_docs())
                missing = [n for n in names if n not in existing]
                if missing:
                    return self._send(404, {"error": "找不到檔案:" + "、".join(missing[:5])})

                def work():
                    job.update(total=len(names), done=0, results=[])
                    msg, res = system.delete_documents(names, progress=lambda i, n: job.update(done=i))
                    job["results"] = res
                    return msg
                ok = start_job(f"刪除 {len(names)} 份", work)
                return self._send(200 if ok else 409, {"started": ok})
            if path == "/api/logout":
                return self._send(200, {"ok": True})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def _import(self, data):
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
            sub = os.path.join(tmp_dir, str(len(accepted)))
            os.makedirs(sub, exist_ok=True)
            path = os.path.join(sub, name)
            with open(path, "wb") as out:
                out.write(raw)
            accepted[rel] = (path, folder)
        if not accepted:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return self._send(400, {"error": "沒有可匯入的檔案", "results": rejected})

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

    def _query(self, data):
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
        aq.serve_query(self, system, SCHED, CACHE, mode=mode, question=question, model=model, scope=scope, user="",
                       qid=str(data.get("qid", ""))[:64] or None, no_cache=bool(data.get("no_cache")))


class Server(ThreadingHTTPServer):
    daemon_threads = True


def main():
    global system
    ap = argparse.ArgumentParser(description="ISMS 條文檢索 精簡版 (無登入、無限制、無連線紀錄)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1", help="綁定位址;預設只限本機,0.0.0.0 = 區網都能連 (沒有任何驗證)")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    system = core.AuditComplianceSystem()
    global CACHE
    CACHE = aq.SemanticCache(
        lambda t: system.embedding_fn(t), threshold=aq.cache_threshold(system),
        max_entries=_env_num("ISMS_CACHE_MAX", 500), ttl_seconds=_env_num("ISMS_CACHE_TTL_HOURS", 24, float) * 3600,
        enabled=os.environ.get("ISMS_CACHE", "1") != "0")
    try:
        httpd = Server((a.host, a.port), Handler)
    except OSError as e:
        sys.exit(f"無法使用連接埠 {a.port}:{e}\n可改用 --port 其他數字,或確認是否已有另一個視窗在執行。")
    url = f"http://127.0.0.1:{a.port}"
    print(f"ISMS 條文檢索 (精簡版) 已啟動:{url}")
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"⚠️ 已綁定 {a.host}:能連到這台電腦的人都能檢索、匯入、刪除,沒有登入也沒有紀錄。")
    print(f"同時分析:{SCHED.slots} 人 (其餘排隊,最多 {SCHED.max_queue} 人)"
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
