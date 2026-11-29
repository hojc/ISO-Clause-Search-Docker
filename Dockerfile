# ISMS 條文檢索 (網頁版) —— 不含 Ollama 與模型;Ollama 裝在本機,容器透過 OLLAMA_HOST_URL 連線
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    AUDIT_BASE_DIR=/data \
    OLLAMA_HOST_URL=http://host.docker.internal:11434

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY audit_core.py audit_web.py ./
COPY web ./web

# 程序書與向量索引放在 /data (請掛載 volume,否則容器刪除後資料會消失)
RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown -R app:app /data
USER app
VOLUME ["/data"]

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8765/api/job', timeout=4)" || exit 1

# 容器內須綁 0.0.0.0;對外請只發佈到本機:-p 127.0.0.1:8765:8765
CMD ["python", "audit_web.py", "--host", "0.0.0.0", "--no-browser"]
