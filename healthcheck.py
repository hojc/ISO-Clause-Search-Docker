"""Docker 健康檢查:先試 HTTPS (略過憑證驗證,只是檢查本機服務有沒有活著),再試 HTTP。"""
import ssl
import sys
import urllib.request

for url, ctx in (("https://127.0.0.1:8765/healthz", ssl._create_unverified_context()),
                 ("http://127.0.0.1:8765/healthz", None)):
    try:
        urllib.request.urlopen(url, context=ctx, timeout=4)
        sys.exit(0)
    except Exception:
        pass
sys.exit(1)
