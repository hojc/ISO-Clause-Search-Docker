# -*- coding: utf-8 -*-
"""多人同時查詢:排隊排程器 + 語意快取。

- QueryScheduler:最多同時執行 slots 個查詢,其餘依先後順序排隊,等待者會收到「前面還有幾人」。
- SemanticCache:問句與先前問句的語意相似度 >= 門檻 (預設 0.90) 時,直接回傳先前的答案並標明為快取。
  只用標準函式庫與 numpy (chromadb 已附帶),網頁版與精簡版共用。
"""
import json
import re
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict, deque

try:
    import numpy as np
except Exception:       # pragma: no cover
    np = None


# ==========================================
# 排隊排程器
# ==========================================
class QueueFull(Exception):
    pass


class Ticket:
    def __init__(self, user, qid):
        self.user = user or ""
        self.qid = qid
        self.cancel = threading.Event()
        self.state = "waiting"          # waiting -> running -> done
        self.t_enqueued = time.time()
        self.t_started = None
        self.waited = 0.0


class QueryScheduler:
    """FIFO 排隊;同時執行數量 = slots。所有方法都是執行緒安全的。"""

    def __init__(self, slots=1, max_queue=20, max_wait=900.0):
        self.slots = max(1, int(slots))
        self.max_queue = max(0, int(max_queue))
        self.max_wait = float(max_wait)
        self._cv = threading.Condition()
        self._queue = deque()
        self._running = set()
        self._by_qid = {}
        self._durations = deque(maxlen=12)       # 最近完成的查詢耗時,用來估算等待時間

    # ---- 提交 / 等待 / 釋放 ----
    def enqueue(self, user, qid=None):
        with self._cv:
            if len(self._queue) >= self.max_queue and len(self._running) >= self.slots:
                raise QueueFull(f"排隊人數已滿 ({self.max_queue} 人),請稍後再試")
            qid = qid if (qid and qid not in self._by_qid) else uuid.uuid4().hex
            t = Ticket(user, qid)
            self._queue.append(t)
            self._by_qid[qid] = t
            self._cv.notify_all()
            return t

    def _info(self, t):
        """caller 持有鎖。"""
        try:
            pos = list(self._queue).index(t)
        except ValueError:
            pos = 0
        running = len(self._running)
        eta = None
        if self._durations:
            avg = sum(self._durations) / len(self._durations)
            # 前面 pos 位排隊者 + 自己,每 slots 個為一批;空位尚未釋出時再加上目前執行中的剩餘時間 (保守取一批)
            eta = round(avg * ((pos // self.slots) + (1 if running >= self.slots else 0)), 0)
        return {"position": pos + 1, "ahead": pos, "running": running, "slots": self.slots,
                "waiting": len(self._queue), "eta": eta}

    def acquire(self, t, on_wait=None, poll=1.0):
        """阻塞到輪到 t 為止。回傳 'ok' / 'cancelled' / 'timeout' / 'gone'。
        on_wait(info) 在位置改變或每隔數秒呼叫一次;回傳 False 代表使用者已離線,放棄排隊。"""
        last_key, last_emit = None, 0.0
        with self._cv:
            while True:
                if t.cancel.is_set():
                    self._drop(t)
                    return "cancelled"
                if self._queue and self._queue[0] is t and len(self._running) < self.slots:
                    self._queue.popleft()
                    self._running.add(t)
                    t.state = "running"
                    t.t_started = time.time()
                    t.waited = t.t_started - t.t_enqueued
                    self._cv.notify_all()        # 讓下一位重新檢查 (slots > 1 時可能也有空位)
                    return "ok"
                if time.time() - t.t_enqueued > self.max_wait:
                    self._drop(t)
                    return "timeout"
                info = self._info(t)
                key = (info["ahead"], info["running"])
                now = time.time()
                if on_wait and (key != last_key or now - last_emit >= 4.0):
                    last_key, last_emit = key, now
                    self._cv.release()
                    try:
                        alive = on_wait(info)
                    finally:
                        self._cv.acquire()
                    if alive is False:
                        self._drop(t)
                        return "gone"
                    continue                     # 釋放鎖期間狀態可能已變,重新檢查
                self._cv.wait(poll)

    def _drop(self, t):
        try:
            self._queue.remove(t)
        except ValueError:
            pass
        self._by_qid.pop(t.qid, None)
        t.state = "done"
        self._cv.notify_all()

    def release(self, t):
        with self._cv:
            if t in self._running:
                self._running.discard(t)
                if t.t_started:
                    self._durations.append(time.time() - t.t_started)
            else:
                try:
                    self._queue.remove(t)
                except ValueError:
                    pass
            self._by_qid.pop(t.qid, None)
            t.state = "done"
            self._cv.notify_all()

    # ---- 取消 / 狀態 ----
    def cancel(self, qid, user=None, is_admin=False):
        """取消指定查詢。回傳 'ok' / 'notfound' / 'forbidden'。"""
        with self._cv:
            t = self._by_qid.get(qid)
            if t is None:
                return "notfound"
            if not is_admin and user is not None and t.user.lower() != (user or "").lower():
                return "forbidden"
            t.cancel.set()
            self._cv.notify_all()
            return "ok"

    def cancel_user(self, user):
        """取消某使用者所有進行中或排隊中的查詢 (舊版前端沒帶 qid 時的退路)。"""
        n = 0
        with self._cv:
            for t in list(self._by_qid.values()):
                if t.user.lower() == (user or "").lower():
                    t.cancel.set()
                    n += 1
            self._cv.notify_all()
        return n

    def stats(self):
        with self._cv:
            return {"slots": self.slots, "running": len(self._running), "waiting": len(self._queue),
                    "max_queue": self.max_queue,
                    "avg_seconds": round(sum(self._durations) / len(self._durations), 1) if self._durations else None}


# ==========================================
# 語意快取
# ==========================================
_NUM_RE = re.compile(r'\d+(?:\.\d+)*')
_CJK_NUM_RE = re.compile(r'[零〇一二兩两三四五六七八九十百千半]+(?=[年月週周天日次季時小分])')
_PERIOD_WORDS = ("半年", "每年", "年度", "每季", "季度", "每月", "每週", "每周", "每日", "每天", "每次", "一次",
                 "永久", "即時", "定期", "不定期")
_NEG_RE = re.compile(r'不|未|沒|無|非|禁止|從未|免')


def normalize_question(text):
    return re.sub(r'\s+', ' ', unicodedata.normalize("NFKC", text or "")).strip().lower()


def guard_signature(text):
    """決定答案的關鍵字:數字 (含中文數字)、頻率用語、是否帶否定。
    語意向量對「每半年」與「每三年」幾乎沒有分辨力,但合規判定會相反,所以這些必須完全相同才允許用快取。"""
    t = normalize_question(text)
    nums = set(_NUM_RE.findall(t)) | set(_CJK_NUM_RE.findall(t))
    periods = {w for w in _PERIOD_WORDS if w in t}
    neg = len(_NEG_RE.findall(t)) > 0
    return frozenset(nums), frozenset(periods), neg


class SemanticCache:
    def __init__(self, embed, threshold=0.90, max_entries=500, ttl_seconds=24 * 3600, enabled=True):
        self.embed = embed                     # callable: list[str] -> list[vector]
        self.threshold = float(threshold)
        self.max_entries = int(max_entries)
        self.ttl = float(ttl_seconds)
        self.enabled = bool(enabled) and np is not None
        self._lock = threading.Lock()
        self._items = OrderedDict()            # id -> entry (LRU)
        self._version = None
        self.hits = 0
        self.misses = 0

    # ---- 向量 ----
    def vectorize(self, question):
        """回傳正規化向量;失敗時回傳 None (呼叫端當作沒有快取)。"""
        if not self.enabled:
            return None
        try:
            v = np.asarray(self.embed([normalize_question(question)])[0], dtype="float32")
            n = float(np.linalg.norm(v))
            return v / n if n > 0 else None
        except Exception:
            return None

    # ---- 查詢 / 寫入 ----
    def _sync_version(self, version):
        if self._version != version:
            self._items.clear()
            self._version = version

    def lookup(self, mode, model, scope_key, question, vec, version):
        """命中回傳 {answer, similarity, query, created}; 否則 None。"""
        if not self.enabled or vec is None:
            return None
        sig = guard_signature(question)
        now = time.time()
        best, best_sim = None, 0.0
        with self._lock:
            self._sync_version(version)
            for k in [k for k, e in self._items.items() if now - e["created"] > self.ttl]:
                del self._items[k]
            for k, e in self._items.items():
                if e["mode"] != mode or e["model"] != model or e["scope"] != scope_key or e["sig"] != sig:
                    continue
                sim = float(np.dot(vec, e["vec"]))
                if sim > best_sim:
                    best, best_sim = k, sim
            if best is not None and best_sim >= self.threshold:
                e = self._items[best]
                self._items.move_to_end(best)
                e["hits"] += 1
                self.hits += 1
                return {"answer": e["answer"], "similarity": round(best_sim, 4), "query": e["query"],
                        "created": e["created"], "exact": normalize_question(question) == normalize_question(e["query"])}
            self.misses += 1
        return None

    def store(self, mode, model, scope_key, question, vec, version, answer):
        if not self.enabled or vec is None or not answer:
            return
        nq = normalize_question(question)
        with self._lock:
            self._sync_version(version)
            for k in [k for k, e in self._items.items() if e["mode"] == mode and e["model"] == model
                      and e["scope"] == scope_key and normalize_question(e["query"]) == nq]:
                del self._items[k]            # 同一問句重新分析後,以新答案取代舊的
            self._items[uuid.uuid4().hex] = {"mode": mode, "model": model, "scope": scope_key, "query": question,
                                             "sig": guard_signature(question), "vec": vec, "answer": answer,
                                             "created": time.time(), "hits": 0}
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def clear(self):
        with self._lock:
            n = len(self._items)
            self._items.clear()
        return n

    def stats(self):
        with self._lock:
            return {"enabled": self.enabled, "entries": len(self._items), "threshold": self.threshold,
                    "ttl_hours": round(self.ttl / 3600, 1), "max_entries": self.max_entries,
                    "hits": self.hits, "misses": self.misses}


def cacheable(answer):
    """錯誤、使用者中斷的結果不快取。"""
    a = (answer or "").strip()
    if not a or a.startswith("[") or a.startswith("發生錯誤") or "使用者已中斷" in a or "[連線錯誤]" in a or "[API 錯誤]" in a:
        return False
    return True


def scope_key(scope):
    return None if scope is None else tuple(sorted(scope))


# ==========================================
# 處理一次查詢請求 (網頁版與精簡版共用)
# ==========================================
def serve_query(h, system, sched, cache, *, mode, question, model, scope, user, qid=None, no_cache=False, audit=None):
    """h: 請求處理器 (需有 _send / send_response / wfile)。已驗證過參數。
    串流 NDJSON:{"queue":{..}} 排隊中 → {"stage":..} / {"progress":n} → {"result":..,"elapsed":..,"cached":{..}?}"""
    if getattr(system, "maintenance", ""):
        return h._send(503, {"error": f"系統維護中({system.maintenance}),請稍候再試"})
    skey = scope_key(scope)
    vec, hit = None, None
    if cache is not None and cache.enabled:
        vec = cache.vectorize(question)
        if not no_cache:
            hit = cache.lookup(mode, model, skey, question, vec, system.index_version)
    ticket = None
    if hit is None:
        try:
            ticket = sched.enqueue(user, qid)
        except QueueFull as e:
            return h._send(503, {"error": str(e)})

    h.send_response(200)
    h.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Connection", "close")
    h.end_headers()
    alive = {"ok": True}

    def emit(obj):
        if not alive["ok"]:
            return False
        try:
            h.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            h.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            alive["ok"] = False
            if ticket is not None:
                ticket.cancel.set()          # 使用者關掉頁面 → 中止排隊或 LLM
            return False

    def cached_payload(hit_):
        return {"similarity": hit_["similarity"], "query": hit_["query"], "created": hit_["created"],
                "age_seconds": int(time.time() - hit_["created"]), "exact": hit_["exact"]}

    def send_hit(hit_, t0, waited=0.0):
        if audit:
            audit(cached=True, similarity=hit_["similarity"], waited=round(waited, 1))
        emit({"result": hit_["answer"], "elapsed": round(time.time() - t0, 2), "mode": mode, "model": model,
              "cached": cached_payload(hit_), "waited": round(waited, 1)})

    t_req = time.time()
    if hit is not None:
        emit({"stage": "⚡ 找到相似問題的快取答案"})
        return send_hit(hit, t_req)

    status = sched.acquire(ticket, on_wait=lambda info: emit({"queue": info}))
    if status != "ok":
        if status == "timeout":
            emit({"error": "排隊等候逾時,請稍後再試"})
        elif status == "cancelled":
            emit({"cancelled": True})
        return
    try:
        # 排隊期間若有人問了相同的問題,這時就能直接用到他的答案
        if cache is not None and not no_cache and vec is not None:
            hit = cache.lookup(mode, model, skey, question, vec, system.index_version)
            if hit is not None:
                return send_hit(hit, t_req, ticket.waited)
        if audit:
            audit(cached=False, waited=round(ticket.waited, 1))
        system.cancel_event = ticket.cancel
        system.scope_folders = scope
        system.stage = lambda s: emit({"stage": s})
        last = {"t": 0.0}

        def progress(text):
            now = time.time()
            if now - last["t"] > 0.3:
                last["t"] = now
                emit({"progress": len(text)})
        version = system.index_version
        t0 = time.time()
        fn = system.search_reverse if mode == "search" else system.verify_forward
        try:
            res = fn(question, model, progress)
        except Exception as e:
            res = f"發生錯誤:{e}"
        if (cache is not None and vec is not None and not ticket.cancel.is_set() and cacheable(res)
                and version == system.index_version):
            cache.store(mode, model, skey, question, vec, version, res)
        emit({"result": res, "elapsed": round(time.time() - t0, 2), "mode": mode, "model": model,
              "waited": round(ticket.waited, 1)})
    finally:
        system.stage = _noop
        system.scope_folders = None
        system.cancel_event = threading.Event()
        sched.release(ticket)


def _noop(_s):
    pass


def cache_threshold(system):
    """快取相似度門檻:環境變數優先,否則用目前嵌入模型的校準值 (不同模型的相似度尺度不同)。"""
    import os
    try:
        return float(os.environ["ISMS_CACHE_SIMILARITY"])
    except (KeyError, ValueError):
        return float(system.profile["cache_sim"])


def embed_switch(system, sched, cache, start_job, model):
    """管理員切換嵌入模型。回傳 (HTTP 狀態碼, 內容)。需要沒有人在查詢;模型的索引不存在或已過期時會在背景重建。"""
    name = (model or "").strip()
    if name.endswith(":latest"):
        name = name[:-len(":latest")]
    if not name:
        return 400, {"error": "請選擇嵌入模型"}
    if name not in system.list_embed_models():
        return 400, {"error": f"Ollama 上找不到嵌入模型 {name}(需先 ollama pull {name})"}
    if name == system.embed_model and system.embed_state(name)["in_sync"]:
        return 200, {"started": False, "message": f"目前已經在使用 {name}"}
    system.maintenance = f"切換嵌入模型到 {name}"           # 先擋住新查詢,再檢查有沒有人正在查
    st = sched.stats()
    if st["running"] or st["waiting"]:
        system.maintenance = ""
        return 409, {"error": f"目前有 {st['running']} 人正在分析、{st['waiting']} 人排隊,請等他們完成後再切換"}

    def work():
        try:
            return system.switch_embed_model(name)
        finally:
            system.maintenance = ""
            if cache is not None:
                cache.clear()
                cache.threshold = cache_threshold(system)
    if not start_job(f"切換嵌入模型:{name}", work):
        system.maintenance = ""
        return 409, {"error": "已有其他匯入或索引工作進行中,請稍後再試"}
    return 200, {"started": True}
