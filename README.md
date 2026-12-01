# ISO Clause Search Docker

在本機用 Ollama 的 llama3.1 / llama3.2 與 bge-m3，檢索 ISMS 程序書條文（反向檢索）與判定稽核情境是否合規（正向查核）的網頁服務，打包成 Docker 映像。程序書與索引都留在本機 volume，不會上傳。

> 本專案只含程式，不含任何程序書內容。請自行在網頁中匯入你的 `.md` / `.txt` 程序書。

## ISMS 條文檢索（網頁版）Docker 映像說明

映像內含網頁服務與檢索程式，**不含 Ollama 與模型**。Ollama 與模型請裝在本機（見安裝說明書），容器會自動連到本機的 Ollama 並偵測已安裝的模型。

## 需求
- Docker 引擎（Mac 建議 Colima；Windows 可用 Docker Desktop 或 WSL2 內的 Docker）
- 本機已安裝並啟動 Ollama，且已下載嵌入模型 `bge-m3` 與至少一個對話模型（例如 `llama3.1`、`llama3.2`）
- 映像為 arm64（Apple 晶片）建置。Intel Mac / Windows 請用下方「重新建置」指令自行建置 amd64 版

## 啟動
```
# 若是載入別人提供的映像檔
docker load < isms-search_image.tar.gz

docker run -d --name isms-search --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  -v isms-data:/data \
  isms-search:latest
```
接著**建立第一個管理員帳號**（映像預設強制登入與 HTTPS，沒有帳號就沒有人能使用）：
```
docker exec -it isms-search python audit_web.py --add-user admin --role admin
```
依提示輸入兩次密碼（至少 10 字元）。然後開啟瀏覽器：[https://127.0.0.1:8765](https://127.0.0.1:8765)

- 第一次開啟會出現「連線不是私人連線」警告，因為憑證是容器自己產生的自簽憑證。可以先看容器記錄裡的憑證指紋（`docker logs isms-search`），核對後選「進階 → 繼續前往」；要消除警告請用公司憑證（見下方「HTTPS 與憑證」）。
- `-p 127.0.0.1:8765:8765` 只開放給本機。要讓同事從其他電腦連線，請看「讓同事從其他電腦連線」。
- `-v isms-data:/data` 把程序書、向量索引、帳號、憑證與稽核記錄存在 Docker volume，更新映像或刪除容器後資料仍在。
- 也可改用 compose：`docker compose up -d`（資料存在資料夾旁的 `./data`）。

Mac 使用 Colima 時，先執行 `export DOCKER_HOST=unix:///Users/<帳號>/.colima/default/docker.sock`。

## 帳號與權限
| 角色 | 可做的事 |
|---|---|
| `admin` 管理員 | 檢索、正向查核，加上匯入、刪除程序書、重建索引 |
| `user` 一般使用者 | 檢索、正向查核；看不到匯入、刪除、重建索引 |

帳號管理都在伺服器上用指令做，不需要重啟服務，改動立刻生效：
```
docker exec -it isms-search python audit_web.py --add-user alice --role user   # 新增
docker exec -it isms-search python audit_web.py --add-user alice               # 已存在的帳號 = 改密碼 (舊的登入狀態會失效)
docker exec -it isms-search python audit_web.py --del-user alice               # 刪除 (對方目前的登入立刻失效)
docker exec -it isms-search python audit_web.py --list-users
```
- 第一個帳號預設為管理員；不能刪除最後一位管理員。
- 密碼以 PBKDF2-SHA256（60 萬次）雜湊後存在 `/data/users.json`（權限 0600），不存明文。
- 連續登入失敗 5 次會鎖定 30 秒，之後每次加倍，最長 15 分鐘。
- 登入狀態閒置 8 小時失效（環境變數 `ISMS_SESSION_HOURS` 可調）。Cookie 設為 HttpOnly、SameSite=Strict，HTTPS 下加 Secure。
- 稽核記錄在 `/data/access.log`（每行一筆 JSON）：登入成功與失敗、登出、匯入、刪除、重建索引、帳號異動，以及每次查詢的帳號與模式。**不記錄密碼與提問內容。**

### 建立帳號失敗時
| 看到的訊息 | 原因與做法 |
|---|---|
| `No such container: isms-search` | 容器不存在或已被刪除。先用上面的 `docker run` 建立容器，或直接用下方「不經過容器」的指令建帳號。 |
| `container ... is not running` | 容器已停止。`docker start isms-search`，或用下方「不經過容器」的指令。 |
| `這個指令要在互動式終端機輸入密碼` | 指令漏了 `-it`。請寫成 `docker exec -it ...`。 |
| `密碼至少 10 個字元` / `密碼請混合大小寫字母或數字` | 密碼太簡單，換一個。 |
| `帳號只能用英數字與 . _ @ -` | 帳號不要用空白或中文。 |

**不經過容器建帳號**（容器不存在或停止時也能用；帳號寫進同一個資料卷，容器啟動後立刻生效，不必重啟）：
```
docker run --rm -it -v isms-data:/data isms-search:latest \
  python audit_web.py --add-user admin --role admin
```
`-v` 後面的資料卷名稱要和你啟動服務時用的一樣（上面範例是 `isms-data`）。

## HTTPS 與憑證
- 預設自動產生自簽憑證（ECDSA P-256，有效 397 天，存在 `/data/tls/`）。到期前 30 天或主機名稱清單改變時，下次啟動會自動重新產生。
- 使用公司簽發的憑證：把憑證與私鑰放進 `/data/tls/`，並設定環境變數  
  `-e ISMS_TLS_CERT=/data/tls/company.crt -e ISMS_TLS_KEY=/data/tls/company.key`。  
  使用自備憑證時才會送出 HSTS 標頭（自簽憑證不送，否則瀏覽器會連「繼續前往」都不給點）。
- 只支援 TLS 1.2 以上。

## 讓同事從其他電腦連線
只在「已建立帳號、已啟用 HTTPS」之後才這樣做。
1. 發佈埠號改成區網可連：`-p 8765:8765`（或指定本機區網 IP）。
2. 設定允許的網址與憑證名稱（填同事實際輸入的主機名稱或 IP）：  
   `-e ISMS_ALLOWED_HOSTS=isms.company.local,192.168.1.10 -e ISMS_TLS_HOSTS=isms.company.local,192.168.1.10`  
   沒有設定時，從其他電腦連線會被擋下（回 `forbidden host`），這是防止偽造主機名稱的保護。
3. 若更改 `ISMS_TLS_HOSTS`，自簽憑證會在下次啟動重新產生，同事要重新信任。
4. 這個服務沒有內建防火牆或單一登入；請用公司防火牆限制來源，不要放到網際網路上。

## 使用
1. 頁面右上角的「Ollama 已連線 · N 個模型」會每 8 秒重新偵測；新下載或移除模型後，模型下拉選單會自動更新。
2. 按「📥 匯入檔案」可一次選多個 `.md` / `.txt` / `.docx`；「📁 匯入資料夾」匯入整個資料夾；也可直接把檔案或資料夾拖進視窗。一次最多 40 MB，單檔 20 MB。
   - Word 檔只支援 `.docx`（舊版 `.doc` 請在 Word 另存為 `.docx`）。Word 的自動編號（如 4.7.1）會還原成條號，表格轉成「欄 | 欄」，目錄、頁首頁尾與修訂刪除的文字會略過。
   - 條文必須有編號（如 `1. 目的`、`4.7.1`），否則無法依條款切塊。
   - 同一文件編號若匯入多個版本（例如舊版 .md 與新版 .docx），兩份都會被檢索，匯入結果會提醒你刪除舊檔。
3. 匯入完成後會列出每個檔案成功或失敗的原因，不需要再按重建索引。

## 連不到 Ollama 時
- 預設連線位址是 `http://host.docker.internal:11434`。可用 `-e OLLAMA_HOST_URL=http://<位址>:11434` 修改。
- Linux 主機：加上 `--add-host=host.docker.internal:host-gateway`，並讓 Ollama 監聽 `0.0.0.0`（設定環境變數 `OLLAMA_HOST=0.0.0.0` 後重啟 Ollama）。
- 我只在 Mac + Colima 實測過連線（容器內可連到本機 Ollama）。Windows 與 Linux 的做法依官方行為整理，未實測。

## 管理
```
docker stop isms-search        # 停止
docker start isms-search       # 再啟動
docker logs -f isms-search     # 看記錄
docker rm -f isms-search       # 刪除容器 (volume 內的資料仍保留)
docker volume rm isms-data     # 連同程序書與索引一起刪除
```

## 重新建置 / 匯出
```
docker build -t isms-search:latest .
# 指定 Intel / Windows 用的架構
docker buildx build --platform linux/amd64 -t isms-search:latest --load .
# 匯出成檔案給別台電腦
docker save isms-search:latest | gzip > isms-search_image.tar.gz
```

## 不用 Docker、直接用 Python 執行時
```
pip install -r requirements.txt
python3 audit_web.py                                       # 預設:只限本機、不需登入、HTTP
python3 audit_web.py --add-user admin --role admin          # 建立帳號後,下次啟動自動要求登入
python3 audit_web.py --https                                # 啟用 HTTPS (自簽憑證存在程式旁的 tls/ 資料夾)
python3 audit_web.py --https --cert 公司.crt --key 公司.key  # 使用公司憑證
python3 audit_web.py --require-auth                         # 即使還沒有帳號也不開放使用
```
資料 (users.json、tls/、access.log) 存在 `AUDIT_BASE_DIR`，沒設定時是程式所在資料夾。
