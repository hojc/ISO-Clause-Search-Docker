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
開啟瀏覽器：http://127.0.0.1:8765

- `-p 127.0.0.1:8765:8765` 只開放給本機，**請勿改成 0.0.0.0 或省略 127.0.0.1**，服務沒有登入驗證。
- `-v isms-data:/data` 把程序書與向量索引存在 Docker volume，更新映像或刪除容器後資料仍在。
- 也可改用 compose：`docker compose up -d`（資料存在資料夾旁的 `./data`）。

Mac 使用 Colima 時，先執行 `export DOCKER_HOST=unix:///Users/<帳號>/.colima/default/docker.sock`。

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
