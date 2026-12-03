# -*- coding: utf-8 -*-
"""
ISO 27001 規範檢索與主導稽核系統 (v11:條款結構化檢索)

相對 auditgui-10 的主要改動:
  A. 程序書前處理:移除 PDF 轉 md 殘留的頁首/頁尾、封面與修訂表、補回被硬斷行切開的句子
  B. 依條號建立階層 (4 > 4.7 > 4.7.3 > 4.7.3.1):每個區塊帶「章節路徑」與條號,
     子項很短的清單 (如 4.7.3.1~4.7.3.6) 另建「整節」區塊,不再只剩孤立的一句話
  C. 檢索改為 向量(原問句+假設條文) + BM25 關鍵字 → RRF 融合;問句含條號 (如 4.7.1) 時直接定位
  D. (選用) QUERY_REWRITE=1 時由 llama 先把提問改寫成 關鍵詞 + 假設條文;預設關閉,因實測 3B/8B 改寫會帶入雜訊
  E. 結果顯示條款編號與章節路徑;LLM 判不出時列出最接近的候選條文,而不是只回「查無」

(以下為 auditgui-10 相對 auditgui-9b 的改動)
相對 auditgui-9b 的主要改動:
  1. LLM 只負責「挑編號 + 寫理由」,條文原文由程式從索引直接帶出 -> 不再被小模型漏抄/改寫
  2. 檢索改為「向量 + 關鍵字」雙路候選,向量漏掉的條文也找得回來
  3. 修正降權判斷 (原本檢查的是檔名標頭,不是條文開頭)
  4. 修正「匯入同一路徑檔案會先刪檔再讀檔」的錯誤
  5. 所有 Tkinter 操作回到主執行緒;LLM 回應即時串流顯示
  6. 超長條文自動切段,並依字數預算組 prompt,避免超出 num_ctx 被靜默截斷
  7. 模型清單自動從 Ollama 讀取;路徑固定在程式所在資料夾;跨平台字型
"""
import os
import re
import sys
import math
import json
import hashlib
import time
import shutil
import tempfile
import threading

import requests
import chromadb
from chromadb.utils import embedding_functions

# ==========================================
# 設定 (可用環境變數覆寫)
# ==========================================
OLLAMA_BASE = os.environ.get("OLLAMA_HOST_URL", "http://localhost:11434")
OLLAMA_API_URL = OLLAMA_BASE + "/api/generate"
OLLAMA_TAGS_URL = OLLAMA_BASE + "/api/tags"
DEFAULT_MODELS = ["muse-glimmer", "llama3.1", "llama3.2"]  # 讀不到 Ollama 時的備援清單
LLM_TEMPERATURE = 0.0
LLM_NUM_CTX = 8192

BASE_DIR = os.environ.get("AUDIT_BASE_DIR") or os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "audit_vector_db")
DOCS_DIR = os.path.join(BASE_DIR, "ISO27001")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "snowflake-arctic-embed2")
OLLAMA_EMBED_URL = OLLAMA_BASE + "/api/embed"
# 集合名稱含嵌入模型名,換模型時不會與舊索引的向量維度衝突 (需重建索引)
COLLECTION_NAME = "isms_v11_" + re.sub(r'\W+', '_', EMBED_MODEL)       # 預設模型的集合名稱 (相容用);實際依目前模型


# 各嵌入模型的特性:查詢前綴、「程序書沒寫」距離門檻、快取相似度門檻 (相似度尺度因模型而異,不能共用同一組數字)
EMBED_PROFILES = {
    "bge-m3": {"query_prefix": "", "doc_prefix": "", "max_dist": 0.89, "max_dist_fwd": 1.03, "cache_sim": 0.90,
               "note": "BAAI,多語、無須前綴"},
    "snowflake-arctic-embed2": {"query_prefix": "query: ", "doc_prefix": "", "max_dist": 1.35, "max_dist_fwd": 1.20,
                                "cache_sim": 0.90, "note": "Snowflake Arctic-embed-l-v2.0,查詢需加 'query: ' 前綴,距離尺度較大"},
}
_DEFAULT_PROFILE = {"query_prefix": "", "doc_prefix": "", "max_dist": 0.89, "max_dist_fwd": 1.03, "cache_sim": 0.90,
                    "note": "未知模型:沿用 bge-m3 的門檻,請先用 probe_floor.py 校準"}


def embed_profile(model):
    base = (model or "").split(":")[0].lower()
    for k, v in EMBED_PROFILES.items():
        if base == k:
            return dict(v, known=True)
    return dict(_DEFAULT_PROFILE, known=False)


def norm_model(model):
    m = (model or "").strip()
    return m[:-len(":latest")] if m.endswith(":latest") else m


def collection_name_for(model):
    return "isms_v11_" + re.sub(r'\W+', '_', norm_model(model))


USE_QUERY_REWRITE = os.environ.get("QUERY_REWRITE", "0") == "1"   # 以 LLM 改寫查詢,預設關閉:實測在單份程序書上反而降低排序
SECTION_MAX_CHARS = 1200       # 「整節」區塊的字數上限
RRF_K = 60

RETRIEVE_TOP_K_REVERSE = 8
RETRIEVE_TOP_K_FORWARD = 4
# 最近條文的向量距離 (以 bge-m3 校準;各模型實際使用的門檻見 EMBED_PROFILES) 超過此值 → 判定程序書未涵蓋該主題。
# 0.89 是依 ISMS-1-001 實測 (範圍內 ≤0.87、範圍外 ≥0.90) 的起點,換文件集後請用 probe_floor.py 重新校準。
MAX_VECTOR_DISTANCE = float(os.environ.get("MAX_VECTOR_DISTANCE", "0.89"))
MAX_VECTOR_DISTANCE_FORWARD = float(os.environ.get("MAX_VECTOR_DISTANCE_FORWARD", "1.03"))   # 情境句較長,距離天生偏大,門檻另訂
SUPPLEMENT_TOP = 2             # 反向檢索:除了 LLM 選的,另外補上檢索排序最前的 N 條
MAX_CHUNK_CHARS = 800          # 單一條文上限,超過就依句號/換行再切
CONTEXT_CHAR_BUDGET = 5500     # 送給 LLM 的參考條文總字數預算

DOC_CODE_RE = re.compile(r'ISMS-\d+-\d+', re.IGNORECASE)
THINK_RE = re.compile(r'<think>.*?(?:</think>|$)', re.DOTALL | re.IGNORECASE)
FREQ_RE = re.compile(r'多久|頻率|幾次|週期|演練|frequency|interval|每年|每月|每季|每半年|每[一二兩三四五六七八九十\d]+(?:年|個月|月|週|日|季)', re.IGNORECASE)
FREQ_DOC_WORDS = ["每年", "半年", "至少", "定期", "時效", "週期", "頻率", "審查", "檢視"]
LOW_VALUE_HEADS = ["適用範圍", "目的", "名詞定義", "Scope", "Purpose", "Definition"]
BIGRAM_STOP = set("的是否為何之與及或和嗎呢了在有請列出所有關於相關規定條文")
CLAUSE_MARK = "【條文全文】"

SYNONYM_MAP = {
    "入侵": ["入侵防護", "入侵偵測", "IPS", "IDS", "攻擊", "惡意程式", "防禦", "阻擋", "DDoS"],
    "存取": ["防火牆", "端點防護", "黑名單", "白名單", "權限", "限制", "帳號", "認證", "通行碼", "VPN", "MFA", "Access Control"],
    "弱點": ["漏洞", "修補", "更新", "掃描", "CVE", "零時差", "滲透測試", "PT", "VA", "Vulnerability Assessment", "Patch"],
    "日誌": ["紀錄", "軌跡", "稽核", "Log", "監控", "告警", "事件", "SIEM", "Audit trail"],
    "資產": ["清冊", "盤點", "分類", "分級", "機密性", "擁有者", "保管者", "報廢", "銷毀", "Asset", "Inventory"],
    "備份": ["備援", "復原", "還原", "RTO", "RPO", "災難", "異地", "演練", "Backup", "Restore"],
    "網路": ["通訊", "路由", "防火牆", "網段", "DMZ", "無線", "Wi-Fi", "遠端", "通訊安全", "Network Security"],
    "密碼": ["通行碼", "鑑別資訊", "驗證資訊", "登入密碼", "長度", "複雜度", "定期變更", "Password", "Authentication", "強度"],
    "強度": ["複雜度", "長度", "特殊符號", "大小寫", "字元", "密碼設定", "通行碼"],
    "機房": ["實體", "門禁", "訪客", "環境", "電力", "溫濕度", "監視", "空調", "UPS", "Physical security"],
    "雲端": ["雲端服務", "公有雲", "雲端供應商", "SaaS", "PaaS", "IaaS", "Cloud Security"],
    "組態": ["組態管理", "軟硬體組態", "基準模板", "組態設定", "系統組態", "Configuration", "Baseline"],
    "審查": ["檢視", "清查", "定期檢視", "定期審查", "覆核", "Review", "Audit", "Inspect"],
    "營運持續": ["BCP", "營運中斷", "災難復原", "演練", "備援", "復原", "中斷", "Business Continuity", "Disaster Recovery"],
    "演練": ["測試", "模擬", "演習", "Drill", "Simulation", "Test"],
    "多久": ["頻率", "週期", "每年", "半年", "次數", "時間", "定期", "時效", "Frequency", "Interval", "How often"],
    "頻率": ["週期", "每年", "至少一次", "半年", "定期", "時間間隔", "Frequency", "Interval"],
}


# ---------- v11:程序書前處理與條款階層 ----------
NOISE_LINE_RE = re.compile(r'^(?:文件名稱.*|版次文件編號.*|頁次\s*\d+\s*/\s*\d+|文件版本控制表|目錄)$')
NUM_RE = re.compile(r'^(\d+(?:\.\d+)*)\.?\s*(?=[\u4e00-\u9fffA-Za-z（(「])')
CLAUSE_REF_RE = re.compile(r'(?<![\dA-Za-z.\-])((?:[A-Za-z]{1,3}\.)?\d+(?:\.\d+){1,5})(?![\d]|\.\d)')
END_PUNCT = tuple("。；：:;！？!?）)」")
CJK_RUN_RE = re.compile(r'[\u4e00-\u9fff]+')
ASCII_TOK_RE = re.compile(r'[A-Za-z][A-Za-z0-9\-/]+|\d+(?:\.\d+)+')


def preprocess_md(text):
    """清掉 PDF 轉 md 的殘留:YAML 標頭、頁首頁尾、封面與修訂表、硬斷行。"""
    text = re.sub(r'^---\n.*?\n---\n', '', text.lstrip('\ufeff'), count=1, flags=re.DOTALL)
    text = re.sub(r'\[source:\s*\d+\]\s*', '', text)
    text = re.sub(r'^#+\s+.*$', '', text, flags=re.MULTILINE)
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and not NOISE_LINE_RE.match(ln)]
    text = "\n".join(lines)
    # 「5.1. ISMS-1-002 ...5.2. ISMS-2-002」被擠在同一行 → 拆開
    text = re.sub(r'(?<=\S)(?=\d+\.\d+\.\s*ISMS-)', '\n', text)
    lines = text.split("\n")
    # 去掉封面/修訂表:從第一個「1. 目的」開始 (找不到就整份保留)
    for i, ln in enumerate(lines):
        if re.match(r'^1\.\s*[\u4e00-\u9fff]{2,}', ln):
            lines = lines[i:]
            break
    out = []
    for ln in lines:
        prev = out[-1] if out else ""
        prev_is_heading = bool(NUM_RE.match(prev)) and len(prev) <= 24 and not prev.endswith(END_PUNCT)
        if (out and not NUM_RE.match(ln) and not prev.endswith(END_PUNCT)
                and not prev_is_heading and not ln.startswith(("•", "-", "（", "("))):
            out[-1] = prev + ln          # 硬斷行:接回上一行
        else:
            out.append(ln)
    return "\n".join(out)


def clause_title(text, limit=30):
    body = NUM_RE.sub('', text, count=1).strip()
    body = re.split(r'[：:。；\n]', body, maxsplit=1)[0]
    return body[:limit]


def parse_clauses(text):
    """依條號把前處理後的文字拆成階層節點;編號太少 (非結構化文件) 回傳 None。"""
    nodes, cur = [], None
    for ln in text.split("\n"):
        m = NUM_RE.match(ln)
        if m:
            cur = {"no": m.group(1), "text": ln, "children": []}
            nodes.append(cur)
        elif cur is not None:
            cur["text"] += "\n" + ln
    if len(nodes) < 3:
        return None
    by_no = {n["no"]: n for n in nodes}
    for n in nodes:
        parts = n["no"].split(".")
        n["parent"] = None
        while len(parts) > 1:
            parts.pop()
            p = by_no.get(".".join(parts))
            if p:
                n["parent"] = p
                p["children"].append(n)
                break
    return nodes


def node_path(n):
    chain, p = [], n["parent"]
    while p:
        chain.append(f"{p['no']} {clause_title(p['text'])}")
        p = p["parent"]
    return " > ".join(reversed(chain))


def subtree_text(n):
    return "\n".join([n["text"]] + [subtree_text(c) for c in n["children"]])


def tokenize(text):
    """BM25 用斷詞:中文 bigram + 英文詞 + 條號。免外部斷詞套件。"""
    toks = [t.lower() for t in ASCII_TOK_RE.findall(text)]
    for run in CJK_RUN_RE.findall(text):
        for i in range(len(run) - 1):
            g = run[i:i + 2]
            if g[0] in BIGRAM_STOP or g[1] in BIGRAM_STOP:
                continue
            toks.append(g)
    return toks


class BM25:
    def __init__(self, docs_tokens, k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        self.tf = [{} for _ in docs_tokens]
        self.dl = [len(t) for t in docs_tokens]
        self.avg = (sum(self.dl) / len(self.dl)) if self.dl else 1.0
        df = {}
        for i, toks in enumerate(docs_tokens):
            for t in toks:
                self.tf[i][t] = self.tf[i].get(t, 0) + 1
            for t in self.tf[i]:
                df[t] = df.get(t, 0) + 1
        n = len(docs_tokens)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def scores(self, query_tokens):
        res = [0.0] * len(self.tf)
        for t in set(query_tokens):
            idf = self.idf.get(t)
            if not idf:
                continue
            for i, tf in enumerate(self.tf):
                f = tf.get(t)
                if f:
                    res[i] += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.dl[i] / self.avg))
        return res


def strip_think(text):
    return THINK_RE.sub('', text).strip()


def split_doc(doc):
    """把索引內的 '【文件名稱】...【條文全文】...' 拆成 (顯示名稱, 條文)。"""
    if CLAUSE_MARK in doc:
        head, clause = doc.split(CLAUSE_MARK, 1)
        name = head.replace("【文件名稱】", "").strip().split("\n")[0].strip()   # 條款/路徑行不算文件名
        return name, clause.strip()
    return "", doc.strip()


# ---------- Word (.docx) 讀取:只用標準函式庫,不需額外套件 ----------
import zipfile
import xml.etree.ElementTree as ET

SUPPORTED_EXTS = (".md", ".txt", ".docx", ".pdf", ".xlsx", ".xlsm", ".xls")
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DOCX_XML_LIMIT = 60 * 1024 * 1024      # 解壓後單一 XML 上限,防止壓縮炸彈


def _wattr(el, name, default=None):
    return el.get(_W + name, default) if el is not None else default


def _to_roman(n):
    out = ""
    for v, s in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
                 (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out += s
            n -= v
    return out


def _fmt_num(n, fmt):
    if fmt == "decimalZero":
        return f"{n:02d}"
    if fmt in ("lowerLetter", "upperLetter"):
        s = chr(ord("a") + (n - 1) % 26)
        return s.upper() if fmt == "upperLetter" else s
    if fmt in ("lowerRoman", "upperRoman"):
        s = _to_roman(n)
        return s if fmt == "upperRoman" else s.lower()
    if fmt in ("ideographTraditional", "taiwaneseCounting", "chineseCounting", "chineseCountingThousand",
               "ideographLegalTraditional"):
        digits = "零一二三四五六七八九"
        if n < 10:
            return digits[n]
        if n < 20:
            return "十" + (digits[n % 10] if n % 10 else "")
        if n < 100:
            return digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")
    return str(n)


class _DocxNumbering:
    """還原 Word 自動編號 (4.7.1 這類條號在檔案裡只是編號設定,文字本身不含數字)。"""

    def __init__(self, num_xml, style_numpr):
        self.abstract = {}      # abstractNumId -> {ilvl: {"start","fmt","text","pstyle"}}
        self.num_map = {}       # numId -> abstractNumId
        self.num_override = {}  # (numId, ilvl) -> startOverride
        self.counters = {}      # abstractNumId -> [每層目前編號]
        self.style_numpr = style_numpr
        if num_xml is None:
            return
        for an in num_xml.iter(_W + "abstractNum"):
            levels = {}
            for lvl in an.findall(_W + "lvl"):
                il = int(_wattr(lvl, "ilvl", "0"))
                levels[il] = {
                    "start": int(_wattr(lvl.find(_W + "start"), "val", "1")),
                    "fmt": _wattr(lvl.find(_W + "numFmt"), "val", "decimal"),
                    "text": _wattr(lvl.find(_W + "lvlText"), "val", ""),
                    "pstyle": _wattr(lvl.find(_W + "pStyle"), "val"),
                }
            self.abstract[_wattr(an, "abstractNumId")] = levels
        for num in num_xml.iter(_W + "num"):
            nid = _wattr(num, "numId")
            self.num_map[nid] = _wattr(num.find(_W + "abstractNumId"), "val")
            for ov in num.findall(_W + "lvlOverride"):
                so = ov.find(_W + "startOverride")
                if so is not None:
                    self.num_override[(nid, int(_wattr(ov, "ilvl", "0")))] = int(_wattr(so, "val", "1"))

    def label(self, num_id, ilvl, style_id=None):
        """回傳這一段的編號文字 (如 '4.7.1');沒有編號回傳 ''。"""
        if num_id in (None, "0") or num_id not in self.num_map:
            return ""
        aid = self.num_map[num_id]
        levels = self.abstract.get(aid)
        if not levels:
            return ""
        if ilvl is None:                         # 由樣式帶入編號時,層級由 numbering 內的 pStyle 對應
            ilvl = next((i for i, l in levels.items() if l["pstyle"] and l["pstyle"] == style_id), 0)
        if ilvl not in levels:
            return ""
        cnt = self.counters.setdefault(aid, {})
        start = self.num_override.get((num_id, ilvl), levels[ilvl]["start"])
        cnt[ilvl] = (cnt[ilvl] + 1) if ilvl in cnt else start
        for deeper in [k for k in cnt if k > ilvl]:
            del cnt[deeper]
        lv = levels[ilvl]
        if lv["fmt"] == "bullet":
            return "•"
        text = lv["text"] or f"%{ilvl + 1}."

        def sub(m):
            k = int(m.group(1)) - 1
            fmt = levels.get(k, {}).get("fmt", "decimal")
            val = cnt.get(k)
            if val is None:
                val = levels.get(k, {}).get("start", 1)
            return _fmt_num(val, fmt)
        return re.sub(r"%(\d)", sub, text)


def _para_text(p):
    parts = []
    for el in p.iter():
        if el.tag == _W + "t":
            parts.append(el.text or "")
        elif el.tag == _W + "tab":
            parts.append(" ")
        elif el.tag in (_W + "br", _W + "cr"):
            # 分頁/分欄符號當空白;一般換行 (Shift+Enter) 保留成換行,讓同段內的多個條號仍能被切開
            parts.append(" " if _wattr(el, "type") in ("page", "column") else "\n")
        elif el.tag == _W + "noBreakHyphen":
            parts.append("-")
    return "".join(parts)


def docx_to_text(path):
    """把 .docx 轉成與 .md 程序書相同結構的純文字:自動編號還原成條號、表格轉成『欄 | 欄』、略過目錄與頁首頁尾。"""
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError("不是有效的 .docx 檔 (若是舊版 .doc,請在 Word 另存為 .docx 後再匯入)")
    with zf:
        def load(name):
            try:
                info = zf.getinfo(name)
            except KeyError:
                return None
            if info.file_size > _DOCX_XML_LIMIT:
                raise ValueError(f"{name} 過大,拒絕處理")
            return ET.fromstring(zf.read(name))
        doc = load("word/document.xml")
        if doc is None:
            raise ValueError("找不到 word/document.xml,這不是 Word 文件")
        styles = load("word/styles.xml")
        numbering = load("word/numbering.xml")

    style_name, style_numpr, style_based = {}, {}, {}
    if styles is not None:
        for st in styles.iter(_W + "style"):
            sid = _wattr(st, "styleId")
            style_name[sid] = (_wattr(st.find(_W + "name"), "val", "") or "").lower()
            style_based[sid] = _wattr(st.find(_W + "basedOn"), "val")
            npr = st.find(_W + "pPr/" + _W + "numPr")
            if npr is not None:
                ni = npr.find(_W + "numId")
                il = npr.find(_W + "ilvl")
                style_numpr[sid] = (_wattr(ni, "val"), int(_wattr(il, "val")) if il is not None else None)

    def resolve_style_numpr(sid):
        seen = set()
        while sid and sid not in seen:
            if sid in style_numpr:
                return style_numpr[sid]
            seen.add(sid)
            sid = style_based.get(sid)
        return None

    def is_toc(sid):
        return style_name.get(sid, "").startswith(("toc", "table of contents", "目錄"))

    num = _DocxNumbering(numbering, style_numpr)
    lines = []

    def handle_p(p):
        ppr = p.find(_W + "pPr")
        sid = _wattr(ppr.find(_W + "pStyle"), "val") if ppr is not None and ppr.find(_W + "pStyle") is not None else None
        if is_toc(sid):
            return None
        text = _para_text(p).replace("\u00a0", " ").strip()
        if not text:
            return None
        num_id = ilvl = None
        npr = ppr.find(_W + "numPr") if ppr is not None else None
        if npr is not None:
            ni, il = npr.find(_W + "numId"), npr.find(_W + "ilvl")
            num_id = _wattr(ni, "val")
            ilvl = int(_wattr(il, "val")) if il is not None else None
            if num_id is not None and ilvl is None:
                ilvl = 0
        else:
            inherited = resolve_style_numpr(sid)
            if inherited:
                num_id, ilvl = inherited
        label = num.label(num_id, ilvl, sid) if num_id is not None else ""
        if label == "•":
            return "• " + text
        return f"{label.strip()} {text}" if label else text

    def walk(parent):
        for child in parent:
            tag = child.tag
            if tag == _W + "p":
                t = handle_p(child)
                if t:
                    lines.append(t)
            elif tag == _W + "tbl":
                for tr in child.iter(_W + "tr"):
                    cells = []
                    for tc in tr.findall(_W + "tc"):
                        ct = " ".join(x for x in (_para_text(p).strip() for p in tc.iter(_W + "p")) if x)
                        cells.append(ct)
                    row = " | ".join(c for c in cells if c)
                    if row:
                        lines.append(row)
            elif tag in (_W + "sdt", _W + "sdtContent", _W + "customXml", _W + "ins"):
                walk(child)
    body = doc.find(_W + "body")
    walk(body if body is not None else doc)
    return "\n".join(lines)


# ---------- PDF 讀取:先讀文字層,沒有文字的頁面 (掃描檔) 才轉圖做 OCR ----------
import collections
import subprocess
from concurrent.futures import ThreadPoolExecutor

OCR_LANG = os.environ.get("ISMS_OCR_LANG", "chi_tra+eng")
OCR_DPI = int(os.environ.get("ISMS_OCR_DPI", "300"))
OCR_MAX_PAGES = int(os.environ.get("ISMS_OCR_MAX_PAGES", "150"))
MIN_PAGE_CHARS = 20             # 一頁文字層少於這個字數,視為掃描影像頁
_CJK = r'\u3000-\u303f\u3400-\u9fff\uff00-\uffef'
_PAGE_NO_RE = re.compile(
    r'^\s*(?:[-–—]\s*)?\d{1,4}(?:\s*/\s*\d{1,4})?(?:\s*[-–—])?\s*$'
    r'|^\s*第\s*\d+\s*頁(?:\s*[，,]?\s*共\s*\d+\s*頁)?\s*$|^\s*page\s*\d+(?:\s*(?:of|/)\s*\d+)?\s*$', re.IGNORECASE)
_tess_state = {}


def _tesseract_status():
    """回傳 (可用?, 說明)。結果快取,避免每頁都查。"""
    if "v" in _tess_state:
        return _tess_state["v"]
    exe = os.environ.get("ISMS_TESSERACT") or shutil.which("tesseract")
    if not exe:
        v = (False, "找不到 Tesseract OCR 程式")
    else:
        try:
            out = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=20)
            have = set((out.stdout + out.stderr).split())
            miss = [l for l in OCR_LANG.split("+") if l not in have]
            v = (False, f"Tesseract 缺少語言包:{'、'.join(miss)}") if miss else (True, exe)
        except Exception as e:
            v = (False, f"Tesseract 無法執行:{e}")
    _tess_state["v"] = v
    return v


def _normalize_cjk_line(line):
    """OCR/PDF 常見排版問題:中文字之間的空白、中文旁邊的半形標點。"""
    line = re.sub(rf'(?<=[{_CJK}])[ \t]+(?=[{_CJK}])', '', line)
    line = re.sub(rf'(?<=[{_CJK}])[ \t]*,', '，', line)
    line = re.sub(rf'(?<=[{_CJK}])[ \t]*;', '；', line)
    line = re.sub(rf'(?<=[{_CJK}])[ \t]*:(?!\d)', '：', line)
    line = re.sub(rf'(?<=[{_CJK}])[ \t]*\(', '（', line)
    line = re.sub(rf'\)(?=[{_CJK}]|$)', '）', line)
    return line.strip()


def strip_page_noise(pages):
    """pages: 每頁的行清單。移除每頁重複的頁首頁尾 (公司標誌、機密聲明、文件名稱列) 與單獨的頁碼。
    條號開頭的行不會被當成雜訊。"""
    pages = [[ln.strip() for ln in p if ln.strip()] for p in pages]
    n = len(pages)
    key = lambda s: re.sub(r'\d+', '#', re.sub(r'\s+', '', s))[:8]
    noisy = set()
    if n >= 3:
        cnt = collections.Counter()
        for p in pages:
            cnt.update({key(ln) for ln in p[:4] + p[-4:] if not NUM_RE.match(ln)})
        need = max(2, -(-n * 6 // 10))
        noisy = {k for k, c in cnt.items() if c >= need and len(k) >= 3}
    out = []
    for p in pages:
        keep = []
        for i, ln in enumerate(p):
            edge = i < 4 or i >= len(p) - 4
            if edge and not NUM_RE.match(ln) and key(ln) in noisy:
                continue
            if (i < 2 or i >= len(p) - 2) and _PAGE_NO_RE.match(ln):
                continue
            keep.append(ln)
        out.append(keep)
    return out


def pdf_to_text(path, info=None):
    """讀 PDF:有文字層就直接用;整頁沒有文字 (掃描檔、文字轉成向量圖) 的頁面,轉成 300 dpi 圖片後以 Tesseract 辨識。
    info 會被填入 pages / ocr_pages,並可帶 info["progress"] 回報進度的函式。"""
    info = info if info is not None else {}
    progress = info.get("progress") or (lambda s: None)
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise ValueError("缺少 pypdfium2 套件,無法讀取 PDF (pip install pypdfium2 pillow)")
    try:
        pdf = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as e:
        if "password" in str(e).lower():
            raise ValueError("PDF 有密碼保護,請先解除後再匯入")
        raise ValueError(f"無法開啟 PDF:{e}")
    try:
        n = len(pdf)
        if n == 0:
            raise ValueError("PDF 沒有任何頁面")
        texts = [None] * n
        need_ocr = []
        for i in range(n):
            page = pdf[i]
            tp = page.get_textpage()
            try:
                t = tp.get_text_range()
            finally:
                tp.close()
            if len(re.sub(r'\s', '', t)) < MIN_PAGE_CHARS:
                need_ocr.append(i)
            else:
                texts[i] = t
        info.update(pages=n, ocr_pages=len(need_ocr))
        if need_ocr:
            ok, why = _tesseract_status()
            if not ok:
                raise ValueError(
                    f"這份 PDF 有 {len(need_ocr)} 頁沒有文字層 (掃描檔),需要 OCR 才能讀取,但{why}。"
                    "Docker 版已內建 OCR;自行執行請安裝 Tesseract 與繁體中文語言包 (chi_tra),"
                    "或改匯入 .docx / .md。")
            if len(need_ocr) > OCR_MAX_PAGES:
                raise ValueError(f"掃描頁數 {len(need_ocr)} 超過上限 {OCR_MAX_PAGES} (可用 ISMS_OCR_MAX_PAGES 調整)")
            with tempfile.TemporaryDirectory(prefix="isms_ocr_") as tmp:
                files = []
                for k, i in enumerate(need_ocr):             # pdfium 不是執行緒安全,轉圖循序進行
                    progress(f"轉圖 {k + 1}/{len(need_ocr)}")
                    scale = OCR_DPI / 72.0
                    w, h = pdf[i].get_size()
                    if w * h * scale * scale > 60_000_000:        # 避免超大頁面吃光記憶體
                        scale = (60_000_000 / (w * h)) ** 0.5
                    img = pdf[i].render(scale=scale).to_pil().convert("L")
                    p = os.path.join(tmp, f"p{i}.png")
                    img.save(p)
                    files.append((i, p))
                exe = _tesseract_status()[1]
                env = dict(os.environ, OMP_THREAD_LIMIT="1")
                done = {"n": 0}

                def ocr(item):
                    i, p = item
                    r = subprocess.run([exe, p, "stdout", "-l", OCR_LANG, "--psm", "6"], env=env,
                                       capture_output=True, text=True, timeout=240)
                    if r.returncode != 0:
                        raise ValueError(f"第 {i + 1} 頁 OCR 失敗:{r.stderr.strip()[:120]}")
                    done["n"] += 1
                    progress(f"OCR 辨識 {done['n']}/{len(files)} 頁")
                    return i, r.stdout
                workers = max(1, min(4, os.cpu_count() or 1))
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    for i, t in ex.map(ocr, files):
                        texts[i] = t
    finally:
        pdf.close()
    pages = [[_normalize_cjk_line(ln) for ln in (t or "").replace("\r", "\n").split("\n")] for t in texts]
    pages = strip_page_noise(pages)
    text = "\n".join("\n".join(p) for p in pages)
    if len(re.sub(r'\s', '', text)) < 30:
        raise ValueError("PDF 讀不到有效文字")
    return text


def _file_sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pdf_cache_path(path):
    return os.path.join(DOCS_DIR, ".textcache", _file_sha256(path)[:32] + ".json")


def read_pdf_cached(path, info=None):
    """OCR 很慢,所以辨識結果依檔案內容的雜湊值快取;重建索引時不必重跑。"""
    info = info if info is not None else {}
    cp = _pdf_cache_path(path)
    try:
        with open(cp, "r", encoding="utf-8") as f:
            c = json.load(f)
        info.update(pages=c.get("pages", 0), ocr_pages=c.get("ocr_pages", 0), cached=True)
        return c["text"]
    except Exception:
        pass
    text = pdf_to_text(path, info)
    try:
        os.makedirs(os.path.dirname(cp), exist_ok=True)
        with open(cp, "w", encoding="utf-8") as f:
            json.dump({"text": text, "pages": info.get("pages", 0), "ocr_pages": info.get("ocr_pages", 0)}, f, ensure_ascii=False)
    except OSError:
        pass
    return text


# ---------- Excel (.xlsx / .xlsm / .xls):每一列資料變成一個可檢索的區塊 ----------
import datetime as _dt

EXCEL_EXTS = (".xlsx", ".xlsm", ".xls")
EXCEL_MAX_ROWS = int(os.environ.get("ISMS_EXCEL_MAX_ROWS", "5000"))     # 每個檔案最多匯入幾列資料
EXCEL_MAX_COLS = 60
_ID_RE = re.compile(r'^(?:[A-Za-z]{1,6}[-.]?)?\d+(?:[.\-]\d+)*\.?$')
_ID_HEADER_RE = re.compile(r'編號|項次|條款|條文|控制|代號|序號|ID|No\.?|Ref|Control', re.IGNORECASE)
_NUM_CELL_RE = re.compile(r'^[\d,.\-+%/: ]+$')


def _col_letter(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell_text(v, fmt=""):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, _dt.datetime):
        return v.strftime("%Y-%m-%d") if (v.hour, v.minute, v.second) == (0, 0, 0) else v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, _dt.date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, _dt.time):
        return v.strftime("%H:%M")
    if isinstance(v, (int, float)):
        if isinstance(v, float) and v != v:
            return ""
        if fmt and "%" in str(fmt):
            return f"{v * 100:.10g}%"
        return str(int(v)) if float(v).is_integer() else f"{v:.10g}"
    return re.sub(r'\s*[\r\n]+\s*', ' ', str(v)).strip()


def _xlsx_sheets(path):
    try:
        import openpyxl
        from openpyxl.utils.exceptions import InvalidFileException
    except ImportError:
        raise ValueError("缺少 openpyxl 套件,無法讀取 Excel (pip install openpyxl defusedxml)")
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=os.path.getsize(path) > 15 * 1024 * 1024)
    except (zipfile.BadZipFile, InvalidFileException, KeyError, OSError):
        raise ValueError("不是有效的 Excel 檔 (若有密碼保護,請先在 Excel 解除保護後再匯入)")
    out = []
    try:
        for ws in wb.worksheets:
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue                                            # 隱藏的工作表不匯入
            fill = {}
            if not getattr(wb, "read_only", False):                  # 垂直合併儲存格:把值往下補,分類欄才不會只剩第一列有字
                for rng in ws.merged_cells.ranges:
                    if rng.max_row > rng.min_row:
                        v = ws.cell(rng.min_row, rng.min_col).value
                        for r in range(rng.min_row + 1, min(rng.max_row, rng.min_row + 2000) + 1):
                            fill[(r, rng.min_col)] = v
            rows, empty_run = [], 0
            max_row = min(ws.max_row or 0, 60000) or None
            for r_i, row in enumerate(ws.iter_rows(min_row=1, max_row=max_row, max_col=EXCEL_MAX_COLS), start=1):
                vals = []
                for c_i, c in enumerate(row, start=1):
                    v = fill.get((r_i, c_i), getattr(c, "value", None))
                    vals.append(_cell_text(v, getattr(c, "number_format", "")))
                if any(vals):
                    rows.append((r_i, vals)); empty_run = 0
                else:
                    empty_run += 1
                    if empty_run >= 300 and rows:                      # 格式延伸到很下面但沒有資料時提早結束
                        break
            out.append({"name": ws.title, "rows": rows})
    finally:
        wb.close()
    return out


def _xls_sheets(path):
    try:
        import xlrd
    except ImportError:
        raise ValueError("缺少 xlrd 套件,無法讀取舊版 .xls (pip install xlrd)")
    try:
        try:
            book = xlrd.open_workbook(path, formatting_info=True)
        except NotImplementedError:
            book = xlrd.open_workbook(path)
    except xlrd.XLRDError as e:
        if "crypt" in str(e).lower() or "password" in str(e).lower():
            raise ValueError("Excel 有密碼保護,請先解除後再匯入")
        raise ValueError(f"無法開啟 Excel:{e}")
    out = []
    for sh in book.sheets():
        if getattr(sh, "visibility", 0) != 0:
            continue
        fill = {}
        for rlo, rhi, clo, chi in getattr(sh, "merged_cells", []) or []:
            if rhi - rlo > 1:
                for r in range(rlo + 1, min(rhi, rlo + 2000)):
                    fill[(r, clo)] = (rlo, clo)
        rows = []
        for r in range(min(sh.nrows, 60000)):
            vals = []
            for c in range(min(sh.ncols, EXCEL_MAX_COLS)):
                rr, cc = fill.get((r, c), (r, c))
                t, v = sh.cell_type(rr, cc), sh.cell_value(rr, cc)
                if t == xlrd.XL_CELL_DATE:
                    try:
                        v = xlrd.xldate.xldate_as_datetime(v, book.datemode)
                    except Exception:
                        pass
                elif t == xlrd.XL_CELL_BOOLEAN:
                    v = bool(v)
                elif t in (xlrd.XL_CELL_ERROR, xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                    v = None
                vals.append(_cell_text(v))
            if any(vals):
                rows.append((r + 1, vals))
        out.append({"name": sh.name, "rows": rows})
    book.release_resources()
    return out


def _dedupe_join(cells):
    out = []
    for c in cells:
        if c and (not out or out[-1] != c):
            out.append(c)
    return "　".join(out)


def _parse_sheet(name, rows, budget):
    """把一張工作表拆成:表頭上方的說明文字 (preamble) 與逐列資料 (records)。"""
    rows = [(n, [c.strip() for c in r]) for n, r in rows if any(c.strip() for c in r)]
    if not rows:
        return None
    cand = rows[:15]
    counts = [sum(1 for c in r if c) for _, r in cand]
    mx = max(counts)
    hdr = None
    for k, (_, r) in enumerate(cand):                              # 表頭 = 前 15 列中第一個「欄位夠多、而且都是文字」的列
        vals = [c for c in r if c]
        if counts[k] >= 2 and counts[k] >= 0.6 * mx and \
                sum(1 for c in vals if not _NUM_CELL_RE.match(c)) / len(vals) >= 0.8:
            hdr = k
            break
    if hdr is None:                                                # 找不到表頭:當成一般文字
        return {"name": name, "preamble": [_dedupe_join(r) for _, r in rows[:budget]], "records": [], "cut": len(rows) > budget}
    preamble = [_dedupe_join(r) for _, r in rows[:hdr]]
    header_row, body = rows[hdr][1], rows[hdr + 1:]
    width = max(len(r) for _, r in rows[hdr:])
    names, seen = [], collections.Counter()
    for ci in range(width):
        h = re.sub(r'\s+', ' ', header_row[ci] if ci < len(header_row) else "").strip() or f"欄{_col_letter(ci + 1)}"
        seen[h] += 1
        names.append(h if seen[h] == 1 else f"{h}({seen[h]})")

    idcol, id_is_ref = None, False                                 # 編號欄:表頭像編號、而且內容像 A.5.1 / R-001 這種格式
    for ci in range(min(width, 8)):
        vals = [r[ci] for _, r in body if ci < len(r) and r[ci]]
        if len(vals) >= 2:
            ratio = sum(1 for v in vals if _ID_RE.match(v)) / len(vals)
            if ratio >= 0.5 and (_ID_HEADER_RE.search(names[ci]) or (ci == 0 and ratio >= 0.7)):
                idcol = ci
                id_is_ref = any(("." in v or "-" in v) and _ID_RE.match(v) for v in vals)   # 純流水號 1,2,3 不當成條號
                break
    n_single = sum(1 for _, r in body if sum(1 for c in r if c) == 1)
    use_sections = n_single < 0.5 * max(1, len(body))
    records, section, cut = [], "", False
    for idx, (n, r) in enumerate(body):
        cells = [(ci, c) for ci, c in enumerate(r) if c]
        if use_sections and len(cells) == 1 and idx + 1 < len(body) and sum(1 for c in body[idx + 1][1] if c) >= 2:
            section = cells[0][1]                                  # 只有一格有字的列 = 分類標題,套用到後面的資料列
            continue
        rid = ""
        if idcol is not None and id_is_ref and idcol < len(r) and _ID_RE.match(r[idcol] or ""):
            rid = r[idcol].rstrip(".")
        records.append({"row": n, "id": rid, "section": section,
                        "pairs": [[names[ci] if ci < len(names) else f"欄{_col_letter(ci + 1)}", c] for ci, c in cells]})
        if len(records) >= budget:
            cut = idx + 1 < len(body)
            break
    return {"name": name, "preamble": preamble, "records": records, "cut": cut}


def excel_to_json(path, info=None):
    """讀 Excel,回傳 JSON 字串 (給 _chunk_excel 使用)。info 會被填入 sheets / rows / notes。"""
    info = info if info is not None else {}
    raw = _xls_sheets(path) if path.lower().endswith(".xls") else _xlsx_sheets(path)
    budget, sheets, total, notes = EXCEL_MAX_ROWS, [], 0, []
    for sh in raw:
        parsed = _parse_sheet(sh["name"], sh["rows"], max(0, budget - total))
        if not parsed:
            continue
        total += len(parsed["records"]) + len(parsed["preamble"] if not parsed["records"] else [])
        sheets.append(parsed)
        if parsed.get("cut") or total >= budget:
            notes.append(f"資料超過上限 {budget} 列,工作表「{parsed['name']}」之後的內容未匯入 (可用 ISMS_EXCEL_MAX_ROWS 調整)")
            break
    if not sheets:
        raise ValueError("Excel 裡沒有可匯入的資料 (空白、或工作表都被隱藏)")
    n_rec = sum(len(s["records"]) for s in sheets)
    notes.insert(0, f"ℹ️ Excel:{len(sheets)} 個工作表、{n_rec} 列資料,每一列是一個檢索區塊,欄位標題會一起帶入")
    info.update(sheets=len(sheets), rows=n_rec, notes=info.get("notes", []) + notes)
    return json.dumps({"sheets": sheets}, ensure_ascii=False)


def read_text_file(path, info=None):
    """依副檔名讀取:.xlsx/.xls 轉成列資料 JSON;.pdf 讀文字層或 OCR;.docx 轉文字;其餘依序嘗試常見編碼 (台灣環境常見 Big5/CP950)。"""
    low = path.lower()
    if low.endswith(EXCEL_EXTS):
        return excel_to_json(path, info)
    if low.endswith(".pdf"):
        return read_pdf_cached(path, info)
    if low.endswith(".docx"):
        return docx_to_text(path)
    if path.lower().endswith(".doc"):
        raise ValueError("不支援舊版 .doc,請在 Word 另存為 .docx 後再匯入")
    for enc in ("utf-8-sig", "cp950"):
        try:
            with open(path, 'r', encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        return f.read()


def split_long(chunk, limit=MAX_CHUNK_CHARS):
    """超長條文依換行/句號切成多段,每段不超過 limit。"""
    if len(chunk) <= limit:
        return [chunk]
    pieces, cur = [], ""
    for seg in re.split(r'(?<=[。；;\n])', chunk):
        if cur and len(cur) + len(seg) > limit:
            pieces.append(cur.strip())
            cur = ""
        cur += seg
    if cur.strip():
        pieces.append(cur.strip())
    # 補上條號開頭,讓後續段落仍可辨識所屬條文
    head = re.match(r'\d+\.(?:\d+\.)*', chunk)
    if head and len(pieces) > 1:
        pieces = [pieces[0]] + [f"{head.group(0)}(續) {p}" for p in pieces[1:]]
    return pieces


def query_bigrams(text):
    s = re.sub(r'[\s\W_]+', '', text)
    grams = []
    for i in range(len(s) - 1):
        g = s[i:i + 2]
        if g[0] in BIGRAM_STOP or g[1] in BIGRAM_STOP:
            continue
        grams.append(g)
    return list(dict.fromkeys(grams))


def expand_query(text):
    words = [text]
    low = text.lower()
    for key, syns in SYNONYM_MAP.items():
        if key.lower() in low:
            words.append(key)
            words.extend(syns)
    return " ".join(dict.fromkeys(words))


class OllamaEmbedding(embedding_functions.EmbeddingFunction):
    """以 Ollama 的嵌入模型 (預設 snowflake-arctic-embed2) 產生多語嵌入 (中文語意遠優於 Chroma 預設的英文 MiniLM)。"""
    BATCH = 16

    def __init__(self, model=EMBED_MODEL, url=OLLAMA_EMBED_URL, query_prefix=None, doc_prefix=None):
        self.model, self.url = model, url
        prof = embed_profile(model)
        self.query_prefix = prof["query_prefix"] if query_prefix is None else query_prefix
        self.doc_prefix = prof["doc_prefix"] if doc_prefix is None else doc_prefix
        self.http = requests.Session()

    def embed_query(self, input):
        """查詢端 (collection.query 會呼叫):有些模型 (如 arctic-embed2) 要求查詢加前綴、文件不加。"""
        texts = [input] if isinstance(input, str) else list(input)
        return self._embed([self.query_prefix + t for t in texts])

    def __call__(self, input):
        texts = [input] if isinstance(input, str) else list(input)
        return self._embed([self.doc_prefix + t for t in texts] if self.doc_prefix else texts)

    def _embed(self, texts):
        out = []
        for i in range(0, len(texts), self.BATCH):
            try:
                r = self.http.post(self.url, json={"model": self.model, "input": texts[i:i + self.BATCH],
                                                   "keep_alive": "1h"}, timeout=(5, 120))
                r.raise_for_status()
                out.extend(r.json()["embeddings"])
            except requests.exceptions.ConnectionError:
                raise RuntimeError("無法連線 Ollama,請確認 Ollama 已啟動。")
            except Exception as e:
                raise RuntimeError(f"嵌入模型 {self.model} 失敗:{e}（請確認已執行 ollama pull {self.model}）")
        return out

    @staticmethod
    def name():
        return "ollama_bge_m3_embed"

    def get_config(self):
        return {"model": self.model, "url": self.url}

    @staticmethod
    def build_from_config(config):
        return OllamaEmbedding(config.get("model", EMBED_MODEL), config.get("url", OLLAMA_EMBED_URL))


# ==========================================
# 核心檢索與 LLM
# ==========================================
def _no_stage(_s):
    pass


class AuditComplianceSystem:
    def __init__(self):
        self.chroma_client = chromadb.PersistentClient(path=DB_PATH)
        self.embed_source = "env" if os.environ.get("EMBED_MODEL") else "default"
        self.embed_model = norm_model(self._saved_embed_model() or EMBED_MODEL)
        if self.embed_model != norm_model(EMBED_MODEL) and self._saved_embed_model():
            self.embed_source = "saved"
        if self.embed_source == "default":
            # 舊版 (預設 bge-m3) 建立的資料卷:預設模型還沒有索引、但舊模型有索引時,繼續用舊模型,不要讓服務突然變成「尚無索引」
            def _count(m):
                try:
                    return self.chroma_client.get_collection(name=collection_name_for(m)).count()
                except Exception:
                    return 0
            if _count(self.embed_model) == 0:
                for m in EMBED_PROFILES:
                    if m != self.embed_model and _count(m) > 0:
                        self.embed_model, self.embed_source = m, "legacy"
                        break
        self.profile = embed_profile(self.embed_model)
        self.embedding_fn = OllamaEmbedding(self.embed_model)
        self.collection = self.chroma_client.get_or_create_collection(
            name=collection_name_for(self.embed_model), embedding_function=self.embedding_fn)
        self.maintenance = ""                # 非空字串 = 正在維護 (切換模型 / 重建索引),暫停接受查詢
        os.makedirs(DOCS_DIR, exist_ok=True)
        # 以下四個「每次查詢的狀態」存在執行緒區域變數,多人同時查詢時各查詢互不干擾 (見下方 property)
        self._tls = threading.local()
        self.scope_folders = None            # 檢索範圍:None = 全部目錄;否則為目錄名稱集合 ("" 代表根目錄)
        self._ensure_folder_meta()
        self.http = requests.Session()
        self._corpus = None        # 關鍵字檢索用的記憶體快取
        self._bm25 = None
        self._corpus_lock = threading.Lock()
        self.index_version = 0               # 索引每變動一次加 1;查詢快取依此判斷是否過期
        self._lock = threading.Lock()

    # ---------- 每次查詢獨立的狀態 (執行緒區域) ----------
    @property
    def scope_folders(self):
        return getattr(self._tls, "scope", None)

    @scope_folders.setter
    def scope_folders(self, value):
        self._tls.scope = value

    @property
    def cancel_event(self):
        ev = getattr(self._tls, "cancel", None)
        if ev is None:
            ev = self._tls.cancel = threading.Event()
        return ev

    @cancel_event.setter
    def cancel_event(self, ev):
        self._tls.cancel = ev

    @property
    def stage(self):
        return getattr(self._tls, "stage", _no_stage)

    @stage.setter
    def stage(self, fn):
        self._tls.stage = fn

    @property
    def last_best_distance(self):
        return getattr(self._tls, "best_distance", 0.0)

    @last_best_distance.setter
    def last_best_distance(self, v):
        self._tls.best_distance = v

    # ---------- 嵌入模型切換 ----------
    @property
    def max_dist(self):
        return float(os.environ["MAX_VECTOR_DISTANCE"]) if "MAX_VECTOR_DISTANCE" in os.environ else self.profile["max_dist"]

    @property
    def max_dist_fwd(self):
        return (float(os.environ["MAX_VECTOR_DISTANCE_FORWARD"]) if "MAX_VECTOR_DISTANCE_FORWARD" in os.environ
                else self.profile["max_dist_fwd"])

    @staticmethod
    def _saved_embed_model():
        try:
            with open(os.path.join(BASE_DIR, "embed_model.txt"), encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _stamps_path(self):
        return os.path.join(BASE_DIR, "index_stamps.json")

    def _disk_stamp(self):
        """知識庫目前檔案狀態的指紋 (相對路徑、大小、修改時間)。與某個模型索引建立時的指紋不同 = 該索引已過期。"""
        h = hashlib.sha256()
        for f in sorted(self.list_docs()):
            try:
                st = os.stat(os.path.join(DOCS_DIR, *f.split("/")))
                h.update(f"{f}|{st.st_size}|{int(st.st_mtime)}\n".encode("utf-8"))
            except OSError:
                h.update(f"{f}|?\n".encode("utf-8"))
        return h.hexdigest()

    def _load_stamps(self):
        try:
            with open(self._stamps_path(), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_stamp(self):
        """目前模型的索引剛與檔案同步:記下指紋。其他模型的指紋不動,切換過去時就知道它們過期了。"""
        try:
            st = self._load_stamps()
            st[collection_name_for(self.embed_model)] = self._disk_stamp()
            tmp = self._stamps_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f)
            os.replace(tmp, self._stamps_path())
        except OSError:
            pass

    def embed_state(self, name):
        """某個嵌入模型的索引狀態:chunks、是否與目前檔案同步。"""
        cname = collection_name_for(name)
        try:
            col = self.chroma_client.get_collection(name=cname, embedding_function=OllamaEmbedding(norm_model(name)))
            chunks = col.count()
        except Exception:
            chunks = 0
        stamp = self._load_stamps().get(cname)
        if norm_model(name) == self.embed_model and stamp is None and chunks > 0:
            stamp = self._disk_stamp()          # 舊版建立的索引沒有指紋:視為與檔案同步,並補記
            self._save_stamp()
        in_sync = chunks > 0 and stamp == self._disk_stamp()
        return {"name": norm_model(name), "chunks": chunks, "in_sync": in_sync, "ready": in_sync}

    def switch_embed_model(self, name, progress=None):
        """切換嵌入模型。該模型的索引不存在或已過期就重建 (只重建它自己的集合,舊模型的索引保留,切回去不必重建)。
        失敗會回到原本的模型。回傳訊息。"""
        name = norm_model(name)
        if name == self.embed_model and self.embed_state(name)["in_sync"]:
            return f"目前已經是 {name},索引與檔案同步。"
        old = (self.embed_model, self.profile, self.embedding_fn, self.collection)
        t0 = time.time()
        with self._lock:
            self.embed_model = name
            self.profile = embed_profile(name)
            self.embedding_fn = OllamaEmbedding(name)
            self.collection = self.chroma_client.get_or_create_collection(
                name=collection_name_for(name), embedding_function=self.embedding_fn)
            self._invalidate()
        try:
            self.embedding_fn(["連線測試"])                     # 先確認模型能用
            st = self.embed_state(name)
            if st["in_sync"]:
                msg = f"✅ 已切換到 {name}(沿用先前建立的索引,{st['chunks']} 個區塊)。"
            else:
                if not self.list_docs():
                    msg = f"✅ 已切換到 {name};知識庫目前沒有文件,匯入後會建立索引。"
                else:
                    if progress:
                        progress("正在用新模型建立索引…")
                    built = self.init_all_documents()
                    msg = f"✅ 已切換到 {name},並重建索引 ({time.time() - t0:.0f} 秒)。\n" + built
            with open(os.path.join(BASE_DIR, "embed_model.txt"), "w", encoding="utf-8") as f:
                f.write(name)
            self.embed_source = "saved"
            return msg
        except Exception as e:
            with self._lock:
                self.embed_model, self.profile, self.embedding_fn, self.collection = old
                self._invalidate()
            return f"⚠ 切換失敗,已回到 {old[0]}:{e}"

    def list_embed_models(self):
        """Ollama 已安裝、具備 embedding 能力的模型。"""
        out = []
        try:
            tags = self.http.get(OLLAMA_TAGS_URL, timeout=3).json().get("models", [])
        except Exception:
            return out
        cache = getattr(self, "_embed_cap", None)
        if cache is None:
            cache = self._embed_cap = {}
        for m in tags:
            nm, dg = m["name"], m.get("digest", "")
            if cache.get(nm, (None, None))[0] != dg:
                caps = None
                try:
                    r = self.http.post(OLLAMA_BASE + "/api/show", json={"model": nm}, timeout=5)
                    if r.status_code == 200:
                        caps = "embedding" in (r.json().get("capabilities") or [])
                except Exception:
                    pass
                if caps is None:
                    caps = bool(re.search(r'embed|bge|minilm|e5|gte|nomic|arctic', nm, re.IGNORECASE))
                cache[nm] = (dg, caps)
            if cache[nm][1]:
                out.append(norm_model(nm))
        return sorted(set(out))

    def embed_overview(self):
        """給畫面用:目前的嵌入模型、設定來源,以及 Ollama 上每個可用嵌入模型的索引狀態。"""
        installed = set(self.list_embed_models())
        models = []
        for n in sorted(installed | {self.embed_model}):
            st = self.embed_state(n)
            prof = embed_profile(n)
            st.update(note=prof["note"], known=prof["known"], current=(n == self.embed_model), installed=n in installed)
            models.append(st)
        return {"current": self.embed_model, "source": self.embed_source, "maintenance": self.maintenance,
                "profile": {k: self.profile[k] for k in ("query_prefix", "note", "known")} |
                           {"max_dist": self.max_dist, "max_dist_fwd": self.max_dist_fwd, "cache_sim": self.profile["cache_sim"]},
                "models": models, "docs": len(self.list_docs())}

    # ---------- 索引管理 ----------
    def is_db_ready(self):
        try:
            return self.collection.count() > 0
        except Exception:
            return False

    def _invalidate(self):
        self._corpus = None
        self._bm25 = None
        self.index_version += 1

    def _load_corpus(self):
        if self._corpus is None:
            with self._corpus_lock:          # 多個查詢同時進來時只建一次
                if self._corpus is None:
                    data = self.collection.get(include=["documents", "metadatas"])
                    corpus = [
                        {"id": i, "doc": d, "meta": m or {}}
                        for i, d, m in zip(data["ids"], data["documents"], data["metadatas"])
                    ]
                    self._bm25 = BM25([tokenize((r["meta"].get("path", "") + " " + split_doc(r["doc"])[1]))
                                       for r in corpus])
                    self._corpus = corpus
        return self._corpus

    def _ensure_folder_meta(self):
        """舊版索引沒有 folder 欄位:依 source_file 補上 (根目錄的檔案 folder = "")。"""
        try:
            data = self.collection.get(include=["metadatas"])
            ids, metas = [], []
            for i, m in zip(data["ids"], data["metadatas"]):
                m = dict(m or {})
                if "folder" not in m:
                    m["folder"] = os.path.dirname(m.get("source_file", "").replace("\\", "/"))
                    ids.append(i)
                    metas.append(m)
            for k in range(0, len(ids), 500):
                self.collection.update(ids=ids[k:k + 500], metadatas=metas[k:k + 500])
        except Exception:
            pass

    def list_docs(self):
        """知識庫內所有文件,以相對路徑表示 (例如 "ISMS-1-001.md" 或 "稽核/ISMS-2-004.docx")。"""
        if not os.path.isdir(DOCS_DIR):
            return []
        out = []
        for root, dirs, files in os.walk(DOCS_DIR):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
            for f in files:
                if f.lower().endswith(SUPPORTED_EXTS) and not f.startswith(('~$', '.')):
                    rel = os.path.relpath(os.path.join(root, f), DOCS_DIR).replace(os.sep, "/")
                    out.append(rel)
        return sorted(out)

    def list_folders(self):
        """回傳 [{"name": 目錄, "docs": 文件數}];根目錄 name 為 ""。有子目錄或根目錄有文件時才列出根目錄。"""
        counts = {}
        for d in self.list_docs():
            counts[os.path.dirname(d)] = counts.get(os.path.dirname(d), 0) + 1
        for root, dirs, _ in os.walk(DOCS_DIR):
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for d in dirs:
                counts.setdefault(os.path.relpath(os.path.join(root, d), DOCS_DIR).replace(os.sep, "/"), 0)
        return [{"name": k, "docs": counts[k]} for k in sorted(counts)]

    @staticmethod
    def clean_folder(name):
        """驗證並正規化目錄名稱 ("" = 根目錄)。最多 3 層,禁止 .. 與隱藏目錄,避免寫到知識庫以外。"""
        s = str(name or "").replace("\\", "/").strip().strip("/")
        if not s:
            return ""
        parts = [p.strip() for p in s.split("/")]
        if len(parts) > 3:
            raise ValueError("目錄最多 3 層")
        for p in parts:
            if (not p or p in (".", "..") or p.startswith(".") or len(p) > 60
                    or re.search(r'[<>:"|?*\x00-\x1f]', p)):
                raise ValueError(f"目錄名稱不合法:{p or '(空白)'}")
        return "/".join(parts)

    def _where(self, doc_code=None):
        conds = []
        if doc_code:
            conds.append({"doc_code": doc_code})
        if self.scope_folders is not None:
            conds.append({"folder": {"$in": sorted(self.scope_folders)}})
        if not conds:
            return None
        return conds[0] if len(conds) == 1 else {"$and": conds}

    def _in_scope(self, meta):
        return self.scope_folders is None or meta.get("folder", "") in self.scope_folders

    @staticmethod
    def _doc_identity(filename):
        stem = re.sub(r'\.(txt|md|docx|pdf|xlsx|xlsm|xls)$', '', filename, flags=re.IGNORECASE)
        code_m = DOC_CODE_RE.search(filename)
        if code_m:
            doc_code = code_m.group(0).upper()
            clean = re.sub(r'^\[?(ISMS-\d+-\d+)\]?[\s_]*(?:\1[\s_]*)?', '', stem, flags=re.IGNORECASE)
            display_name = f"{doc_code} {clean.strip()}".strip()
        else:
            doc_code, display_name = "UNKNOWN", stem.strip()
        return doc_code, display_name, (doc_code[:6] if "ISMS" in doc_code else "UNKNOWN")

    def _chunk_excel(self, content, filename):
        """Excel:每一列資料一個區塊,內容是『欄位標題：值』;表頭上方的說明文字另成一塊。"""
        doc_code, display_name, doc_category = self._doc_identity(filename)
        out = []

        def add(no, path, body, kind):
            head = (f"【文件名稱】\n{display_name}\n" + (f"【條款】{no}\n" if no else "") +
                    f"【章節路徑】{path}\n{CLAUSE_MARK}\n")
            for piece in split_long(body):
                out.append({"text": head + piece, "doc_code": doc_code, "doc_category": doc_category,
                            "clause_no": no, "path": path, "kind": kind})
        for sh in json.loads(content)["sheets"]:
            sheet = f"工作表「{sh['name']}」"
            if sh["preamble"]:
                text = "\n".join(sh["preamble"])
                for i in range(0, len(text), MAX_CHUNK_CHARS * 2):          # 沒有表頭的工作表當一般文字,每塊約 1600 字
                    add("", sheet, text[i:i + MAX_CHUNK_CHARS * 2], "leaf")
            for r in sh["records"]:
                path = sheet + (f" > {r['section']}" if r["section"] else "") + f" > 第 {r['row']} 列"
                add(r["id"], path, "\n".join(f"{h}：{v}" for h, v in r["pairs"]), "row")
        return out

    def _chunk_and_format(self, text, filename):
        """優先用條款階層切塊;文件沒有條號結構時退回 v10 的切法。"""
        if filename.lower().endswith(EXCEL_EXTS):
            return self._chunk_excel(text, filename)
        nodes = parse_clauses(preprocess_md(text))
        if not nodes:
            return self._chunk_legacy(text, filename)
        stem = re.sub(r'\.(txt|md|docx|pdf|xlsx|xlsm|xls)$', '', filename, flags=re.IGNORECASE)
        code_m = DOC_CODE_RE.search(filename)
        if code_m:
            doc_code = code_m.group(0).upper()
            clean = re.sub(r'^\[?(ISMS-\d+-\d+)\]?[\s_]*(?:\1[\s_]*)?', '', stem, flags=re.IGNORECASE)
            display_name = f"{doc_code} {clean.strip()}".strip()
        else:
            doc_code, display_name = "UNKNOWN", stem.strip()
        doc_category = doc_code[:6] if "ISMS" in doc_code else "UNKNOWN"

        def add(out, n, body, kind):
            path = node_path(n)
            for piece in split_long(body):
                head = f"【文件名稱】\n{display_name}\n【條款】{n['no']}\n【章節路徑】{path or '(頂層)'}\n{CLAUSE_MARK}\n"
                out.append({"text": head + piece, "doc_code": doc_code, "doc_category": doc_category,
                            "clause_no": n["no"], "path": path, "kind": kind})

        out = []
        for n in nodes:
            body = n["text"].strip()
            has_body = len(NUM_RE.sub('', body, count=1).strip()) >= 8
            if has_body or not n["children"]:
                add(out, n, body, "leaf")
            if len(n["children"]) >= 2:
                full = subtree_text(n)
                if len(full) <= SECTION_MAX_CHARS:
                    add(out, n, full, "section")
        return out

    def _chunk_legacy(self, text, filename):
        stem = re.sub(r'\.(txt|md|docx|pdf|xlsx|xlsm|xls)$', '', filename, flags=re.IGNORECASE)
        code_m = DOC_CODE_RE.search(filename)
        if code_m:
            doc_code = code_m.group(0).upper()
            clean = re.sub(r'^\[?(ISMS-\d+-\d+)\]?[\s_]*(?:\1[\s_]*)?', '', stem, flags=re.IGNORECASE)
            display_name = f"{doc_code} {clean.strip()}".strip()
        else:
            doc_code = "UNKNOWN"
            display_name = stem.strip()
        doc_category = doc_code[:6] if "ISMS" in doc_code else "UNKNOWN"

        text = re.sub(r'\[source:\s*\d+\]\s*', '', text)
        text = re.sub(r'^#+\s+.*$', '', text, flags=re.MULTILINE)
        splitter = re.compile(r'\n(?=\d+\.(?:\d+\.)*\s*[\u4e00-\u9fa5A-Za-z])')
        raw_chunks = splitter.split("\n" + text.strip())

        merged = []
        for chunk in raw_chunks:
            chunk = chunk.strip()
            if not chunk:
                continue
            prev_low = bool(merged) and any(p in merged[-1][:20] for p in LOW_VALUE_HEADS)
            if merged and len(merged[-1]) < 30 and not prev_low:   # 過短的標題併入下一條 (目的/範圍除外,避免吞掉下一條)
                merged[-1] += "\n" + chunk
            else:
                merged.append(chunk)

        out = []
        for chunk in merged:
            for piece in split_long(chunk):
                out.append({
                    "text": f"【文件名稱】\n{display_name}\n{CLAUSE_MARK}\n{piece}",
                    "doc_code": doc_code,
                    "doc_category": doc_category,
                    "clause_no": "", "path": "", "kind": "leaf",
                })
        return out

    def _index_file(self, filename, content):
        """filename 是相對於知識庫根目錄的路徑 (可含子目錄)。"""
        chunks = self._chunk_and_format(content, os.path.basename(filename))
        if not chunks:
            return 0
        folder = os.path.dirname(filename)
        self.collection.upsert(
            documents=[c["text"] for c in chunks],
            metadatas=[{"doc_code": c["doc_code"], "doc_category": c["doc_category"],
                        "source_file": filename, "folder": folder, "clause_no": c["clause_no"],
                        "path": c["path"], "kind": c["kind"]} for c in chunks],
            ids=[f"{filename}_chunk_{i}" for i in range(len(chunks))],
        )
        return len(chunks)

    def init_all_documents(self):
        files = self.list_docs()
        if not files:
            return f"錯誤:{DOCS_DIR} 目錄內沒有 .txt / .md 程序書。"
        with self._lock:
            try:
                self.chroma_client.delete_collection(name=collection_name_for(self.embed_model))
            except Exception:
                pass
            self.collection = self.chroma_client.create_collection(
                name=collection_name_for(self.embed_model), embedding_function=self.embedding_fn)
            self._invalidate()
            total, failed = 0, []
            for f in files:
                try:
                    total += self._index_file(f, read_text_file(os.path.join(DOCS_DIR, f)))
                except Exception as e:
                    failed.append(f"{f} ({e})")
            self._invalidate()
        self._save_stamp()
        msg = f"✅ 初始化完畢!共匯入 {len(files) - len(failed)} 份程序書、{total} 個條文區塊。"
        if failed:
            msg += "\n⚠️ 失敗:" + "；".join(failed)
        return msg

    def add_or_update_document(self, file_path, progress=None, folder=""):
        """匯入或更新一份文件到指定目錄 (folder="" 為根目錄);回傳訊息中的檔名為相對路徑。"""
        if not os.path.exists(file_path):
            return "錯誤:找不到檔案。"
        folder = self.clean_folder(folder)
        base = os.path.basename(file_path)
        filename = f"{folder}/{base}" if folder else base
        dest = os.path.join(DOCS_DIR, *filename.split("/"))
        info = {"progress": progress}
        with self._lock:
            content = read_text_file(file_path, info)     # 先讀,再動檔案 (修正同路徑會被先刪的問題)
            if os.path.abspath(file_path) != os.path.abspath(dest):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(file_path, dest)
            self.collection.delete(where={"source_file": filename})
            n = self._index_file(filename, content)
            self._invalidate()
            self._save_stamp()
        # 同一文件編號若已有別的檔案 (例如舊版 .md 與新版 .docx),兩份都會被檢索,提醒使用者
        dup = ""
        m = DOC_CODE_RE.search(base)
        if m:
            code = m.group(0).upper()
            others = []
            for f in self.list_docs():
                fm = DOC_CODE_RE.search(os.path.basename(f))
                if f != filename and fm and fm.group(0).upper() == code:
                    others.append(f)
            if others:
                dup = f"\n　⚠️ 已有相同文件編號的檔案:{'、'.join(others)}。兩份都會被檢索;若是新版取代舊版,請刪除舊檔。"
        ocr = ""
        if info.get("ocr_pages"):
            ocr = (f"\n　⚠️ 此 PDF 有 {info['ocr_pages']} / {info.get('pages', '?')} 頁是掃描影像,已用 OCR 辨識,"
                   "可能有錯字或條號誤判,請抽查條文;重要文件建議改匯入 .docx 或 .md。")
        for note in info.get("notes", []):
            ocr += f"\n　{note if note.startswith(('ℹ', '⚠')) else '⚠️ ' + note}"
        if n:
            return f"✅ 成功匯入並建立索引:{filename} ({n} 個區塊){dup}{ocr}"
        return (f"⚠️ 檔案已匯入,但未擷取到有效條文:{filename}(請確認條文有編號,例如 1. 目的、4.7.1)"
                f"{ocr}")

    def _delete_one(self, filename):
        self.collection.delete(where={"source_file": filename})
        path = os.path.join(DOCS_DIR, *filename.split("/"))
        if os.path.exists(path):
            if filename.lower().endswith(".pdf"):
                try:
                    os.remove(_pdf_cache_path(path))          # 一併清掉 OCR 快取
                except OSError:
                    pass
            os.remove(path)

    def delete_document(self, filename):
        try:
            with self._lock:
                self._delete_one(filename)
                self._invalidate()
                self._save_stamp()
            return f"🗑️ 已成功刪除檔案及其索引:{filename}"
        except Exception as e:
            return f"刪除失敗:{e}"

    def delete_documents(self, filenames, progress=None):
        """批次刪除 (檔案與索引)。刪完後順手移除已變成空的子目錄 (根目錄不動)。回傳 (訊息, 逐檔結果)。"""
        results, folders = [], set()
        with self._lock:
            for i, f in enumerate(filenames, 1):
                try:
                    self._delete_one(f)
                    folders.add(os.path.dirname(f))
                    results.append({"name": f, "ok": True, "msg": "已刪除"})
                except Exception as e:
                    results.append({"name": f, "ok": False, "msg": f"失敗:{e}"})
                if progress:
                    progress(i, len(filenames))
            self._invalidate()
        self._save_stamp()
        for d in sorted(folders, key=len, reverse=True):
            while d:
                try:
                    os.rmdir(os.path.join(DOCS_DIR, *d.split("/")))     # 只會移除空目錄
                except OSError:
                    break
                d = os.path.dirname(d)
        n_ok = sum(1 for r in results if r["ok"])
        head = "🗑️ 已刪除" if n_ok == len(results) else "⚠️ 部分刪除"
        return f"{head}:成功 {n_ok} / {len(results)} 份 (檔案與索引)", results

    # ---------- Ollama ----------
    def list_models(self):
        try:
            r = self.http.get(OLLAMA_TAGS_URL, timeout=3)
            if r.status_code == 200:
                names = [m["name"] for m in r.json().get("models", [])
                         if not re.search(r'embed|bge|minilm', m["name"], re.IGNORECASE)]   # 排除嵌入模型
                if names:
                    return names
        except Exception:
            pass
        return list(DEFAULT_MODELS)

    def _call_llm_stream(self, prompt, model_name, system_prompt=None, callback=None, max_tokens=450, fmt=None):
        payload = {
            "model": model_name, "prompt": prompt, "stream": True, "keep_alive": "1h",
            "options": {"temperature": LLM_TEMPERATURE, "num_ctx": LLM_NUM_CTX, "num_predict": max_tokens},
        }
        if system_prompt:
            payload["system"] = system_prompt
        if fmt:
            payload["format"] = fmt          # 結構化輸出 (JSON schema):小模型也不會亂格式
        full = ""
        try:
            # (連線逾時, 單次讀取逾時):模型首次載入可能較久,讀取給 180 秒
            with self.http.post(OLLAMA_API_URL, json=payload, stream=True, timeout=(5, 180)) as resp:
                if resp.status_code != 200:
                    return f"[API 錯誤] HTTP {resp.status_code}:{resp.text[:200]}（請確認模型 {model_name} 已 pull）"
                for line in resp.iter_lines():
                    if self.cancel_event.is_set():
                        return full + "\n\n⚠️ [使用者已中斷分析]"
                    if not line:
                        continue
                    obj = json.loads(line)
                    full += obj.get("response", "")
                    if callback:
                        callback(full)
                    if obj.get("done"):
                        break
        except requests.exceptions.ConnectionError:
            return "[連線錯誤] 無法連線 Ollama,請確認 Ollama 已啟動。"
        except requests.exceptions.Timeout:
            return "[連線錯誤] 等待模型回應逾時。"
        except Exception as e:
            return f"[連線錯誤] {e}"
        return full

    def generate_dynamic_examples(self, mode, model_name):
        if mode == "search":
            prompt = ("你是一位企業資安合規與 ISO 27001 專家。請隨機產生 4 個「查詢資安規範」的提問短句（15字以內）。"
                      "例如：密碼強度的規定為何、營運持續演練的條文。請直接輸出 4 行文字，每行 1 個例句，絕對不要輸出數字編號、符號或任何開場白。")
            fallback = ["營運持續演練作業的條文", "請列出所有關於密碼強度的規定", "存取控制與防火牆的相關規定"]
        else:
            prompt = ("你是一位企業 IT 稽核專家。請隨機產生 4 個「資安查核情境」的描述短句（25字以內），用來判定是否違規。"
                      "例如：工程師將正式環境的資料庫備份倒回測試環境、弱點掃描三年做一次是否合規。請直接輸出 4 行文字，每行 1 個例句，絕對不要輸出數字編號、符號或任何開場白。")
            fallback = ["開發人員為了圖方便，將測試用資料庫與正式環境放在同一台伺服器上", "營運持續演練每三年做一次是否合規？"]
        payload = {"model": model_name, "prompt": prompt, "stream": False, "keep_alive": "1h",
                   "options": {"temperature": 0.85, "num_predict": 120}}
        try:
            res = self.http.post(OLLAMA_API_URL, json=payload, timeout=15)
            if res.status_code == 200:
                text = strip_think(res.json().get("response", ""))
                lines = [re.sub(r'^[\d\.\-\*\s]+', '', ln).strip() for ln in text.split('\n') if ln.strip()]
                if lines:
                    return lines[:4]
        except Exception:
            pass
        return fallback

    # ---------- 檢索 ----------
    def plan_query(self, query, model_name, mode="search"):
        """請 llama 把口語提問改寫成 關鍵詞 + 一句假設條文;任何失敗都回 {} (退回同義詞表)。"""
        if not USE_QUERY_REWRITE or not model_name:
            return {}
        task = "使用者提問" if mode == "search" else "稽核情境"
        prompt = (
            f"你是資訊安全管理制度 (ISMS) 程序書的檢索助手。請把下列{task}改寫成檢索資料,只輸出 JSON,格式:\n"
            '{"keywords": ["6到8個繁體中文關鍵詞,含同義詞與程序書常用說法,英文縮寫可保留"], '
            '"hypothetical_clause": "一句話,模擬程序書條文會怎麼寫,40字內"}\n'
            f"{task}:{query}")
        payload = {"model": model_name, "prompt": prompt, "stream": False, "format": "json", "keep_alive": "1h",
                   "options": {"temperature": 0.0, "num_ctx": 2048, "num_predict": 220}}
        try:
            r = self.http.post(OLLAMA_API_URL, json=payload, timeout=(5, 60))
            if r.status_code != 200:
                return {}
            obj = json.loads(strip_think(r.json().get("response", "")))
            kws = [str(k).strip() for k in (obj.get("keywords") or []) if 1 < len(str(k).strip()) <= 20][:8]
            hyde = str(obj.get("hypothetical_clause") or "").strip()[:80]
            return {"keywords": kws, "hyde": hyde}
        except Exception:
            return {}

    def _vector_rank(self, text, n, doc_code):
        kw = {"query_texts": [text], "n_results": n}
        where = self._where(doc_code)
        if where:
            kw["where"] = where
        try:
            res = self.collection.query(**kw)
            return list(res["ids"][0]) if res["ids"] else []
        except Exception:
            return []

    def _best_distance(self, text, doc_code):
        """原始問句與最近條文的向量距離,用來判斷「程序書根本沒寫這件事」。"""
        kw = {"query_texts": [text], "n_results": 1}
        where = self._where(doc_code)
        if where:
            kw["where"] = where
        try:
            return self.collection.query(**kw)["distances"][0][0]
        except Exception:
            return 0.0

    def out_of_scope(self, query, limit=None):
        """問句點名條號時不判為範圍外;否則最近距離超過門檻視為程序書未涵蓋。"""
        if CLAUSE_REF_RE.search(query):
            return False
        return self.last_best_distance > (limit or self.max_dist)

    def _hybrid_retrieve(self, query, top_k, doc_code=None, plan=None):
        plan = plan or {}
        corpus = self._load_corpus()
        if not corpus:
            return []
        fetch_k = top_k * 4
        kws = plan.get("keywords", [])
        hyde = plan.get("hyde", "")
        expanded = expand_query(query + " " + " ".join(kws))
        score = {}      # id -> RRF 分數

        def add_ranks(ids, weight=1.0):
            for r, cid in enumerate(ids):
                score[cid] = score.get(cid, 0.0) + weight / (RRF_K + r + 1)

        # 路徑 1:向量 (擴寫後問句、假設條文各一路)
        n = max(1, min(fetch_k, len(corpus)))
        self.last_best_distance = self._best_distance(query, doc_code)
        add_ranks(self._vector_rank(expanded, n, doc_code))
        if hyde:
            add_ranks(self._vector_rank(hyde, n, doc_code))

        # 路徑 2:BM25 (中文 bigram + 英文詞 + 條號)
        qtoks = tokenize(expanded + " " + hyde)
        if qtoks and self._bm25:
            bm = self._bm25.scores(qtoks)
            order = sorted((i for i, s in enumerate(bm) if s > 0
                            and (not doc_code or corpus[i]["meta"].get("doc_code") == doc_code)
                            and self._in_scope(corpus[i]["meta"])),
                           key=lambda i: -bm[i])[:fetch_k]
            add_ranks([corpus[i]["id"] for i in order])

        # 路徑 3:問句直接點名條號 (如「4.7.1 怎麼規定」)
        refs = {x.upper() for x in CLAUSE_REF_RE.findall(query)}
        by_id = {r["id"]: r for r in corpus}
        if refs:
            for r in corpus:
                if ((r["meta"].get("clause_no") or "").upper() in refs
                        and (not doc_code or r["meta"].get("doc_code") == doc_code) and self._in_scope(r["meta"])):
                    score[r["id"]] = score.get(r["id"], 0.0) + 0.05

        # 微調:完整片語命中、頻率類問題、目的/範圍類條文降權
        q = query.strip()
        want_freq = bool(FREQ_RE.search(query))
        items = []
        for cid, s in score.items():
            row = by_id.get(cid)
            if not row:
                continue
            name, clause = split_doc(row["doc"])
            if len(q) > 1 and q in clause:
                s += 0.012
            if want_freq and any(t in clause for t in FREQ_DOC_WORDS):
                s += 0.006
            if any(p in clause[:50] for p in LOW_VALUE_HEADS):
                s -= 0.012
            m = row["meta"]
            items.append({"id": cid, "doc_code": m.get("doc_code", "UNKNOWN"), "name": name, "clause": clause,
                          "clause_no": m.get("clause_no", ""), "path": m.get("path", ""),
                          "kind": m.get("kind", "leaf"), "score": s})
        items.sort(key=lambda x: -x["score"])

        out, seen = [], set()
        for it in items:
            key = re.sub(r'\s+', '', it["clause"])
            if key in seen:
                continue
            no = it["clause_no"]
            if no and any(o["kind"] == "section" and o["doc_code"] == it["doc_code"]
                          and no.startswith(o["clause_no"] + ".") for o in out):
                continue        # 已有包含它的「整節」區塊
            if no and it["kind"] == "section":
                out = [o for o in out if not (o["doc_code"] == it["doc_code"] and o["clause_no"]
                                              and o["clause_no"].startswith(no + "."))]
            seen.add(key)
            out.append(it)
            if len(out) >= top_k:
                break
        return out[:top_k]

    @staticmethod
    def _label(it):
        no = f" 條款 {it['clause_no']}" if it.get("clause_no") else ""
        return f"{it['name']}{no}"

    @staticmethod
    def _numbered_context(items):
        """依字數預算組出編號化的候選區塊,回傳 (context, 實際納入的 items)。"""
        parts, used, kept = [], 0, []
        for it in items:
            path = f"\n(章節路徑:{it['path']})" if it.get("path") else ""
            block = f"【候選 {len(kept) + 1}】文件:{AuditComplianceSystem._label(it)}{path}\n{it['clause']}"
            if kept and used + len(block) > CONTEXT_CHAR_BUDGET:
                break
            parts.append(block)
            used += len(block)
            kept.append(it)
        return "\n\n---\n\n".join(parts), kept

    # ---------- 正向:合規查核 ----------
    def verify_forward(self, scenario, model_name, callback=None):
        self.stage("🔎 檢索條文中…")
        plan = self.plan_query(scenario, model_name, "verify")
        items = self._hybrid_retrieve(scenario, RETRIEVE_TOP_K_FORWARD, plan=plan)
        if not items:
            return "查無資料。"
        if self.out_of_scope(scenario, self.max_dist_fwd):
            return ("【判定結果】：資料不足無法判定\n【依據文件】：無\n【依據條文】：無\n"
                    "【差異說明】：已載入的程序書中找不到與此情境相近的條文 (檢索距離超過門檻),未交由模型判定。")
        context, kept = self._numbered_context(items)

        system_msg = ("你是一台精準、客觀且『寧缺勿濫』的 ISO 27001 資安主導稽核引擎。"
                      "嚴禁開場白與思考過程。絕對禁止張冠李戴:條文未實質涵蓋情境核心主題時,必須判定為「資料不足無法判定」。")
        prompt = (
            f"【參考條文】(每條前面有編號)：\n{context}\n\n【查核情境】：\n{scenario}\n\n"
            "【判定規則】：\n"
            "1. 先比對主題：條文若完全未涵蓋情境的核心作業，判定【資料不足無法判定】，引用編號填「無」。\n"
            "2. 時間頻率：只拿「查核情境」文字裡實際出現的頻率與條文比較,情境沒提的數字不可自行編造;"
            "情境的間隔比條文長 (或「從未/沒有」執行) →【不合規】;間隔相同或更短 →【合規】。\n"
            "3. 數值下限：條文規定「至少 X」，情境小於 X →【不合規】；大於等於 X →【合規】。\n"
            "4. id 填上方「候選 N」的 N (不是條款號碼,例如候選 3 的條款是 4.7.1,id 就填 3);資料不足時 id 填 0。\n"
            "5. 優先引用條款號碼最細、最貼近情境的候選;不要複製條文內容。\n\n"
            "輸出 JSON:verdict (合規/不合規/資料不足無法判定)、id、reason (兩句話以內)。\n"
        )
        schema = {"type": "object", "required": ["verdict", "id", "reason"], "properties": {
            "verdict": {"type": "string", "enum": ["合規", "不合規", "資料不足無法判定"]},
            "id": {"type": "integer"}, "reason": {"type": "string"}}}
        self.stage(f"🤖 {model_name} 判讀合規性中…")
        raw = self._call_llm_stream(prompt, model_name, system_msg, callback, max_tokens=300, fmt=schema)
        if raw.startswith("["):
            return raw
        return self._assemble_forward(strip_think(raw), kept)

    @staticmethod
    def _assemble_forward(raw, kept):
        try:
            obj = json.loads(raw)
            verdict, idx, why = obj["verdict"], int(obj["id"]) - 1, str(obj.get("reason", "")).strip()
        except Exception:
            return AuditComplianceSystem._assemble_forward_text(raw, kept)
        if verdict != "資料不足無法判定" and not 0 <= idx < len(kept):
            verdict, why = "資料不足無法判定", "(模型未引用有效條文，系統已自動降級) " + why
        if verdict == "不合規" and re.search(r'超過|高於|優於|符合|滿足', why) and not re.search(r'不符合|未符合|未滿足|不滿足|不足', why):
            why += "\n⚠️ 判定與說明疑似矛盾,請人工複核。"
        if verdict == "資料不足無法判定":
            doc, clause = "無", "無"
        else:
            doc, clause = AuditComplianceSystem._label(kept[idx]), kept[idx]["clause"]
            if kept[idx].get("path"):
                doc += f"\n【章節路徑】：{kept[idx]['path']}"
        others = "；".join(f"{it['clause_no'] or '-'} {clause_title(it['clause'], 18)}"
                          for it in kept[:3] if it is not (kept[idx] if verdict != "資料不足無法判定" else None))
        return (f"【判定結果】：{verdict}\n【依據文件】：{doc}\n"
                f"【依據條文】：{clause}\n【差異說明】：{why}\n【其他相關條文(供複核)】：{others}")

    @staticmethod
    def _assemble_forward_text(raw, kept):
        m = re.search(r'【判定結果】\s*[:：]?\s*\[?\s*(不合規|合規|資料不足(?:無法判定)?)', raw)
        if not m:
            return raw          # 模型沒照格式,原樣顯示讓使用者自行判讀
        verdict = "資料不足無法判定" if m.group(1).startswith("資料不足") else m.group(1)
        ref = re.search(r'【引用編號】\s*[:：]?\s*\[?\s*(\d+)', raw)
        why = re.search(r'【差異說明】\s*[:：]?\s*(.+)', raw, re.DOTALL)
        why = why.group(1).strip() if why else ""

        idx = int(ref.group(1)) - 1 if ref else None
        if verdict != "資料不足無法判定" and (idx is None or not 0 <= idx < len(kept)):
            # 沒有有效依據卻下結論 -> 視為不可信,降級
            verdict, idx = "資料不足無法判定", None
            why = "(模型未引用有效條文，系統已自動降級) " + why
        if verdict == "資料不足無法判定":
            doc, clause = "無", "無"
        else:
            doc = AuditComplianceSystem._label(kept[idx])
            clause = kept[idx]["clause"]
            if kept[idx].get("path"):
                doc += f"\n【章節路徑】：{kept[idx]['path']}"
        return (f"【判定結果】：{verdict}\n【依據文件】：{doc}\n"
                f"【依據條文】：{clause}\n【差異說明】：{why}")
    # ---------- 反向:規範檢索 ----------
    def search_reverse(self, question, model_name, callback=None):
        code = DOC_CODE_RE.search(question)
        self.stage("🔎 檢索條文中…")
        plan = self.plan_query(question, model_name, "search")
        items = self._hybrid_retrieve(question, RETRIEVE_TOP_K_REVERSE, code.group(0).upper() if code else None,
                                      plan=plan)
        if not items:
            return "查無相關完整條文"
        if self.out_of_scope(question):
            return "查無相關完整條文\n\n(已載入的程序書中沒有與此提問相近的條文;若確定應有,請檢查文件是否已匯入。)"
        context, kept = self._numbered_context(items)

        system_msg = ("你是一個專業且寧缺勿濫的 ISO 27001 資安法規檢索分析引擎。"
                      "嚴禁開場白與結語。不相關的條文必須捨棄,絕對禁止為了湊數量而答非所問。")
        prompt = (
            f"【候選區塊】(每條前面有編號)：\n{context}\n\n【使用者提問】：\n{question}\n\n"
            "【執行指令】：\n"
            "1. 以嚴苛標準檢視：提問是「營運持續演練」,條文卻講「SFTP、管理審查會議」等無關主題,直接捨棄。\n"
            "2. 只挑真正相關的候選,有幾條挑幾條,不要湊數;若全無關聯,ids 給空陣列。\n"
            "3. 填「候選 N」的 N (不是條款號碼,例如候選 3 的條款是 4.7.1,就填 3)。\n"
            "4. 同一主題若有「整節」與其子項,挑最貼近提問的那一個即可。\n\n"
            "輸出 JSON:ids 陣列,內容為相關候選的 N。\n"
        )
        schema = {"type": "object", "required": ["ids"],
                  "properties": {"ids": {"type": "array", "items": {"type": "integer"}}}}
        self.stage(f"🤖 {model_name} 篩選相關條文中…")
        raw = self._call_llm_stream(prompt, model_name, system_msg, callback, max_tokens=120, fmt=schema)
        if raw.startswith("["):
            return raw
        return self._assemble_reverse(strip_think(raw), kept)

    @staticmethod
    def _format_reverse(kept, picked):
        """picked: {索引: 來源標記};依檢索排序輸出條文區塊 (不含補充說明)。"""
        blocks = []
        for idx in sorted(picked):
            it = kept[idx]
            path = f"\n【章節路徑】：{it['path']}" if it.get("path") else ""
            blocks.append(f"【文件出處】：{AuditComplianceSystem._label(it)}{path}\n"
                          f"【來源】：{picked[idx]}\n【條款原文】：{it['clause']}")
        return "\n\n".join(blocks)

    @staticmethod
    def _assemble_reverse(raw, kept):
        ids = []
        try:
            data = json.loads(raw)
            ids = [int(x) for x in (data.get("ids") or [])]
        except Exception:
            # 退路:從原文抓出「候選 N」或單獨的數字
            ids = [int(x) for x in re.findall(r'(?:候選|編號)\s*[:：]?\s*\[?(\d+)', raw)]
        picked = {}
        for n in ids:
            if 0 < n <= len(kept) and n - 1 not in picked:
                picked[n - 1] = "AI 選取"
        if picked:
            # 小模型常漏選:檢索排序最前的幾條一律補上,並標明不是模型挑的
            for idx in range(min(SUPPLEMENT_TOP, len(kept))):
                picked.setdefault(idx, "檢索補充")
            return AuditComplianceSystem._format_reverse(kept, picked)
        hint = "\n".join(f"・{AuditComplianceSystem._label(it)}：{clause_title(it['clause'], 40)}" for it in kept[:3])
        return "查無相關完整條文\n\n(檢索排序最接近的條文,僅供參考,模型判定與提問無直接關聯:)\n" + hint


