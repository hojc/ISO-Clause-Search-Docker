# ISMS 條文檢索 (網頁版) —— 不含 Ollama 與模型;Ollama 裝在本機,容器透過 OLLAMA_HOST_URL 連線
FROM python:3.12-slim

# 預設啟用 HTTPS 與強制登入。第一次啟動後請建立帳號:
#   docker exec -it isms-search python audit_web.py --add-user admin --role admin
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    AUDIT_BASE_DIR=/data \
    OLLAMA_HOST_URL=http://host.docker.internal:11434 \
    ISMS_HTTPS=1 \
    ISMS_REQUIRE_AUTH=1 \
    TZ=Asia/Taipei

# OCR:掃描版 PDF 需要 Tesseract 與繁體中文語言包
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-tra \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY audit_core.py audit_queue.py audit_auth.py audit_web.py healthcheck.py ./
COPY web ./web

# 程序書、向量索引、帳號 (users.json)、憑證 (tls/)、稽核記錄 (access.log) 都放在 /data
# 請掛載 volume,否則容器刪除後資料會消失
RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown -R app:app /data
USER app
VOLUME ["/data"]

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=6s --start-period=20s --retries=3 CMD ["python", "healthcheck.py"]

# 容器內須綁 0.0.0.0;對外請只發佈到本機:-p 127.0.0.1:8765:8765
CMD ["python", "audit_web.py", "--host", "0.0.0.0", "--no-browser"]
