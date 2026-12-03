# ISO Clause Search Docker

提醒：標準程序書禁止上傳雲端AI！
BEWARE：ISO Standard DO NOT UPLOAD the Cloud AI！

在自己的電腦上，用本機 Ollama（llama3.1 與 bge-m3）檢索 ISMS 程序書條文，
並判定稽核情境是否合規的網頁服務。
以 Docker 封裝，
程序書文檔與向量索引都留在本機端，
不上傳到網際網路。

> 本專案只含程式，**不含任何程序書內容與模型**。請自行匯入你的文件，並自行安裝 Ollama 與模型。

<img width="1464" height="710" alt="image" src="https://github.com/user-attachments/assets/29c24fbf-9860-49f2-8afe-9db0467e657e" />


## 版本

目前版本是 **v2.3.0**（`main` 分支，本頁說明的就是這一版）。每個版本都有對應的標籤，可用 `git checkout <標籤>` 取得；原版 v1.0 另外固定在 [`v1-original` 分支](https://github.com/hojc/ISO-Clause-Search-Docker/tree/v1-original)，內容保持原樣。

### 各版本摘要

| 版本 | 標籤（提交） | 主要內容 |
|---|---|---|
| **v1.0**（原版） | `v1.0`（`7ec7ca6`） | 只支援 `.md` `.txt`；只限本機、HTTP、不需登入。 |
| **v2.0** | `v2.0`（`faf356d`） | 新增 `.docx`、`.pdf`（掃描檔自動 OCR）、`.xlsx` / `.xls` 匯入；帳號登入與角色、HTTPS、稽核記錄；可選擇開放區網。 |
| **v2.0.1** | `v2.0.1`（`78fa8e5`） | 修正登入鎖定缺陷：原本在 Docker 轉送下亂試約 20 次就會讓所有人暫時無法登入，改為只鎖被嘗試的那個帳號。 |
| **v2.1.0** | `v2.1.0`（`bb483f3`） | 登入紀錄更完整（失敗原因、鎖定事件、`--show-log`）；可選用 PROXY protocol 取得真實來源位址；管理員畫面新增「🌐 連線設定」。 |
| **v2.2.0** | `v2.2.0`（`a022d0e`） | 知識庫分目錄、檢索範圍可複選目錄、批次刪除、網頁管理使用者；另附免登入的精簡版。 |
| **v2.3.0**（目前） | `v2.3.0` | 多人同時查詢：超過名額的人排隊並看到「前面還有 N 人」；相似度 ≥ 90% 的提問直接回傳快取答案並標明；每個查詢的狀態各自獨立。 |

### 功能對照

| 功能 | v1.0 | v2.0 | v2.0.1 | v2.1.0 | v2.2.0 | v2.3.0 |
|---|---|---|---|---|---|---|
| 匯入 `.md` `.txt` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| 匯入 `.docx` `.pdf`（含 OCR）`.xlsx` `.xls` | — | ✅ | ✅ | ✅ | ✅ | ✅ |
| 單檔上限 | 20 MB | 50 MB | 50 MB | 50 MB | 50 MB | 50 MB |
| 帳號登入、管理員 / 一般使用者 | — | ✅ | ✅ | ✅ | ✅ | ✅ |
| HTTPS（自簽或公司憑證） | — | ✅ | ✅ | ✅ | ✅ | ✅ |
| 開放區網（允許任何 IP 或指定名稱） | — | ✅ | ✅ | ✅ | ✅ | ✅ |
| 登入失敗鎖定 | — | 以來源位址計，最長 15 分鐘（有缺陷） | 以來源位址＋帳號計，最長 5 分鐘 | 同 v2.0.1 | 同 v2.0.1 | 同 v2.2.0 |
| 稽核記錄 | — | 登入成功 / 失敗、匯入、刪除等，保留 1 份舊檔 | 同 v2.0 | 另記鎖定與失敗原因、瀏覽器與網址；保留 10 份舊檔；`--show-log` | 另記使用者新增 / 修改 / 刪除 | 同 v2.2.0 |
| 真實來源位址（PROXY protocol） | — | — | — | ✅ 選用 | ✅ 選用 | 同 v2.2.0 |
| 管理員查看連線設定 | — | — | — | ✅ | ✅ | ✅ |
| 知識庫子目錄、匯入到指定目錄 | — | — | — | — | ✅ | ✅ |
| 檢索範圍可複選目錄 | — | — | — | — | ✅ | ✅ |
| 批次刪除（可複選、依目錄分組） | — | — | — | — | ✅ | ✅ |
| 網頁上管理使用者 | — | — | — | — | ✅（原本只能用指令） | 同 v2.2.0 |
| 免登入的精簡版 `audit_web_lite.py` | — | — | — | — | ✅ | ✅ |
| Docker 映像大小 | 約 0.8 GB | 約 1.0 GB | 約 1.0 GB | 約 1.0 GB | 約 1.0 GB | 約 1.0 GB |
| 預設啟動行為 | 直接開 `http://127.0.0.1:8765` | 先建帳號，再開 `https://127.0.0.1:8765` | 同 v2.0 | 同 v2.0 | 同 v2.0 | 同 v2.0 |
| 同時多人查詢：排隊並顯示前面人數 | — | — | — | — | — | ✅ |
| 相似提問的語意快取（標明為快取答案） | — | — | — | — | — | ✅ |

**各版本沒有改變的部分**：條款切塊與階層、向量加 BM25 的混合檢索與 RRF 排序、「程序書沒寫」的距離門檻、正向查核的判定規則與提示詞、自動偵測 Ollama 模型。

**資料與升級**：所有版本的資料卷可互通，升級不需要重建索引（v2.2.0 起啟動時會自動替舊索引補上目錄欄位；快取只在記憶體，沒有資料需要遷移）。從 v2.2.0 退回舊版時，放在子目錄裡的文件舊版看不到。想讓 v2.x 表現得像 v1.0，或從 v1.0 升級的步驟，請看 **[VERSIONS.md](VERSIONS.md)**，裡面有每個版本逐項的變更說明。

## 功能

- **反向檢索**：輸入主題或條號（例如「政策多久要檢討一次」「4.7.1」「A.8.2」），列出對應條文原文、條款編號與章節路徑。
- **正向查核**：描述一個稽核情境，系統找出相關條文並判定「合規 / 不合規 / 資料不足」，附上依據條文與說明。AI 判定僅供初判，請對照原文複核。
- **多種匯入格式**：`.md`、`.txt`、`.docx`、`.pdf`（含掃描檔 OCR）、`.xlsx` / `.xlsm` / `.xls`。可一次選多個檔案、整個資料夾，或直接拖放。
- **知識庫分目錄**：匯入時可指定目標目錄（最多 3 層），匯入或拖放資料夾時保留其子目錄結構；檢索時用「📚 檢索範圍」勾選一個或多個目錄，只拿這些目錄的文件當依據。
- **批次刪除**：刪除視窗依目錄分組，可複選、篩選、整個目錄全選；刪空的子目錄自動移除。
- **網頁管理使用者**：管理員按「👥 使用者管理」即可新增、刪除使用者、調整角色、重設密碼，不必再用指令。
- **條款結構化檢索**：依條號切塊並保留階層（`4 > 4.7 > 4.7.3`）；以向量檢索加 BM25 關鍵字檢索融合排序。LLM 只負責挑選編號，**條文原文由程式從索引帶出**，不會被模型改寫。
- **自動偵測模型**：每 8 秒重新查詢 Ollama 目前安裝的模型，下拉選單自動更新。
- **登入與 HTTPS**：帳號、管理員 / 一般使用者角色、登入失敗鎖定、登入成功 / 失敗 / 鎖定紀錄與查詢指令；自動產生自簽憑證，也可使用公司憑證。
- **連線設定一覽**：管理員在畫面上按「🌐 連線設定」，即可看到目前實際生效的連線、登入與網路設定（每一項標出對應的環境變數），並對有風險的組合提醒。
- **操作便利**：結果可選取複製、複製引用、匯出，長條文可收合，歷史提問，字體大小調整。

## 運作方式與需求

```
瀏覽器 ──HTTPS──▶ 容器內的網頁服務（本專案） ──▶ 本機 Ollama（llama3.1、bge-m3）
                         └─ 程序書、索引、帳號、憑證、稽核記錄：存在 /data（Docker volume）
```

- Docker 引擎（Mac 建議用 Colima；Windows 可用 Docker Desktop 或 WSL2 內的 Docker）。
- 本機已安裝並啟動 [Ollama](https://ollama.com/)，並下載嵌入模型與至少一個對話模型：
  ```
  ollama pull bge-m3
  ollama pull llama3.1
  ```
  本專案以 llama3.1 調校與測試。畫面上的模型下拉選單會列出 Ollama 已安裝的所有對話模型，也可選用其他模型（例如 llama3.2），但未針對它們調校。

## 快速開始

```
git clone https://github.com/hojc/ISO-Clause-Search-Docker.git
cd ISO-Clause-Search-Docker
docker build -t isms-search:latest .

docker run -d --name isms-search --restart unless-stopped \
  -p 127.0.0.1:8765:8765 \
  -v isms-data:/data \
  isms-search:latest

# 建立第一個管理員帳號（映像預設強制登入與 HTTPS，沒有帳號就沒有人能使用）
docker exec -it isms-search python audit_web.py --add-user admin --role admin
```

開啟 [https://127.0.0.1:8765](https://127.0.0.1:8765)，登入後按「📥 匯入檔案」匯入程序書即可使用。

- 第一次會出現「連線不是私人連線」警告，因為憑證是容器自己產生的自簽憑證，詳見下方「HTTPS 與憑證」。
- `-p 127.0.0.1:8765:8765` 只開放給本機。要讓同事連線請看「讓同事從其他電腦連線」。
- Mac 使用 Colima 時，先執行 `export DOCKER_HOST=unix:///Users/<帳號>/.colima/default/docker.sock`。
- 也可以用 compose：`docker compose up -d --build`（資料存在資料夾旁的 `./data`）。
- 預設容器連線到 `http://host.docker.internal:11434`（本機 Ollama）；可用 `-e OLLAMA_HOST_URL=...` 修改。

## 匯入檔案格式

| 格式 | 處理方式 |
|---|---|
| `.md` / `.txt` | 依條號（`1.`、`4.7.1`）切塊，保留階層與章節路徑。 |
| `.docx` | 讀 Word 內容。**Word 的自動編號（如 4.7.1）會還原成實際條號**；表格轉成「欄 \| 欄」；略過目錄、頁首頁尾與修訂刪除的文字。只支援 `.docx`，舊版 `.doc` 請在 Word 另存。 |
| `.pdf` | 有文字層就直接讀取，並自動去掉每頁重複的頁首頁尾與頁碼。**沒有文字層（掃描檔，或文字被轉成向量圖）會自動做 OCR**：每頁轉成 300 dpi 圖片，用 Tesseract 繁體中文辨識。 |
| `.xlsx` / `.xlsm` / `.xls` | **每一列資料變成一個檢索區塊**，內容是「欄位標題：值」。見下方說明。 |

通用規則：單檔上限 50 MB，檔案多時網頁自動分批送出；匯入完成後逐檔列出成功或失敗原因，不需要再重建索引；Office 暫存檔（`~$` 開頭）自動略過。

**文字類文件**（md / txt / docx / pdf）的條文必須有編號（如 `1. 目的`、`4.7.1`），否則無法依條款切塊。同一文件編號若匯入多個版本（例如舊版 `.md` 與新版 `.docx`），兩份都會被檢索，匯入結果會提醒你刪除舊檔。

**PDF 與 OCR 的限制**
- OCR 辨識結果可能有錯字（例如「矯正」被讀成「短正」）或多出雜訊行，條號也可能誤判。匯入結果會註明「已用 OCR 辨識」，請抽查條文。需要引用時以原文為準；若有原始 Word 或 Markdown，優先匯入那個版本。
- OCR 約每頁 1～2 秒；結果依檔案內容快取，重建索引時不會重做。最多 150 頁（`ISMS_OCR_MAX_PAGES`）。有密碼保護的 PDF 要先解除。

**Excel 的處理**
- 表頭自動判斷（前 15 列中第一個欄位夠多、而且都是文字的列）；表頭上方的標題、版本等說明另成一塊。
- 只有一格有字的列視為分類標題（例如「A.5 組織控制措施」），套用到後面的資料列，並顯示在章節路徑。
- 「編號」欄的值像 `A.5.1`、`5.1`、`R-001` 時會當成條款編號，可直接用編號搜尋；純流水號 1、2、3 不算。
- 垂直合併儲存格往下補值；日期轉成 `2026-09-09`，百分比格式轉成 `85%`；隱藏的工作表不匯入；公式讀取的是 Excel 最後存檔時算好的值。
- 一個檔案最多匯入 5000 列（`ISMS_EXCEL_MAX_ROWS`），超過會在匯入結果說明；上萬列的清冊建議分檔。巨集不會執行；有密碼保護的檔案要先解除。

## 知識庫目錄與檢索範圍

- **目錄**：文件存在資料卷的 `ISO27001/` 底下，可有子目錄（最多 3 層）。匯入視窗的「匯入到目錄」可輸入現有或新的目錄名稱（用 `/` 分層，例如 `人資/管理`；留空 = 根目錄）。目錄名稱不可含 `< > : " | ? *`，也不能以 `.` 開頭。
- **匯入資料夾 / 拖放資料夾**：預設保留資料夾內的子目錄結構（可在匯入視窗取消勾選）。單獨拖進來的檔案放在根目錄。
- **同名檔案**：同一目錄內同名會更新；不同目錄的同名檔案各自保留。
- **檢索範圍**：輸入框上方的「📚 檢索範圍」可複選目錄，勾選上層目錄會一併勾選子目錄；全部取消或全部勾選等於檢索全部。範圍設定記在瀏覽器裡，反向檢索與正向查核都適用。只有一個目錄有文件時按鈕不會出現。
- **舊索引**：從 v2.1.0 以前升級時，服務啟動會自動替舊索引補上目錄欄位，不需要重建；原本的文件都在「根目錄」。
- **批次刪除**：刪除視窗列出全部文件（依目錄分組），可關鍵字篩選、勾選單一文件或整個目錄，確認後一次刪除檔案與索引。清單中只要有一份已不存在，整批不會執行。刪完後變空的子目錄自動移除（根目錄保留）。

## 多人同時查詢：排隊與快取

多人可以同時連線與送出提問，伺服器不會互相卡住；真正耗時的是 Ollama 的模型推論，所以用「排隊」與「快取」處理。

**排隊**
- 同時分析的人數由 `ISMS_MAX_PARALLEL` 決定（預設 `1`）。超過的人依先後順序排隊，畫面顯示「前面還有 N 人」、第幾位、目前分析中人數與預估等待時間，輪到時自動開始，不用重新送出。
- 排隊中按「停止」或關掉頁面，會立即離開佇列。最多排隊 `ISMS_MAX_QUEUE` 人（預設 20），再多會被拒絕並說明；排隊超過 `ISMS_QUEUE_TIMEOUT` 秒（預設 900）放棄。
- 每個查詢的檢索範圍、中斷旗標、進度各自獨立，同時查詢不會互相干擾（已用真實 Ollama 驗證：同時查詢的結果與單獨查詢一致）。

**要不要開 Ollama 並行（`ISMS_MAX_PARALLEL` > 1）**
- 要先讓 Ollama 並行：啟動 Ollama 前設定 `OLLAMA_NUM_PARALLEL=5`（macOS 用 `launchctl setenv OLLAMA_NUM_PARALLEL 5` 後重開 Ollama），再把 `ISMS_MAX_PARALLEL` 設成相同數字。兩者必須一致，否則多出來的請求會在 Ollama 內部排隊，畫面就看不到前面還有幾人。
- 並行會讓 llama3.1 的記憶體從約 5.8 GB 增加到約 10.3 GB（5 路，實測）。
- 我在一台 24 GB 的 Apple 晶片 Mac 上，用 5 個真實的檢索提示（各約 1,700 到 3,300 tokens）實測：此工作負載的時間主要花在讀入提示（prefill），並行幾乎沒有加速，而且每個人都要等到最後才同時拿到結果。測試時記憶體已用到交換區（swap 約 18 GB），數字偏慢也有波動，僅供參考：

| 設定 | 5 題依序 | 5 題同時送出 |
|---|---|---|
| `OLLAMA_NUM_PARALLEL=1` | 81 至 118 秒（平均每題 16 至 24 秒） | 131 至 136 秒（第 1 位 19 至 22 秒，第 5 位 131 至 136 秒） |
| `OLLAMA_NUM_PARALLEL=5` | 157 至 165 秒 | 144 秒（5 人都約 142 秒才拿到結果） |

- 所以預設維持 1：排隊讓先到的人先拿到答案。只有在機器記憶體與算力有餘裕（例如獨立 GPU）時才建議開並行，請用自己的機器實測。

**語意快取**
- 提問與先前提問的語意相似度（bge-m3 向量的餘弦）≥ 90%（`ISMS_CACHE_SIMILARITY`）時，直接回傳先前的答案，不排隊也不呼叫 LLM（約 0.1 秒），畫面以黃色橫幅標明「⚡ 這是快取答案」，並顯示相似的先前提問、相似度與產生時間；複製與匯出的內容也會註明。橫幅上的「略過快取，重新分析」可強制重新分析，新答案會取代舊快取。
- 快取只在「模式、模型、檢索範圍都相同」時使用。匯入、刪除、重建索引後自動清空；預設保留 24 小時（`ISMS_CACHE_TTL_HOURS`）、最多 500 筆（`ISMS_CACHE_MAX`）。快取在記憶體中，容器重啟後清空。所有使用者共用。管理員可在「連線設定」按「清除查詢快取」。`ISMS_CACHE=0` 關閉。
- **安全防護**：向量相似度分不出數字與否定。實測「每半年檢討一次是否合規」與「每三年檢討一次是否合規」的相似度是 0.91，「弱點掃描三年做一次」與「每年做一次」是 0.94，但合規判定會相反。所以兩個提問的**數字（含中文數字）、頻率用語（每年、半年…）、是否帶否定詞、條號**必須完全相同才會使用快取，否則一律重新分析。
- **限制**：90% 是嚴格的門檻，一般換句話說（例如「資訊安全政策多久需要檢討一次」對「政策多久要檢討一次」是 0.85）不一定命中；錯字、同義詞較多時命中率有限。快取答案是先前 LLM 的輸出，若當時答錯，相似問題會拿到同樣的錯答案，這時請用「略過快取」。

## 帳號與權限

| 角色 | 可做的事 |
|---|---|
| `admin` 管理員 | 檢索、正向查核，加上匯入、刪除程序書、重建索引、管理使用者 |
| `user` 一般使用者 | 檢索、正向查核；看不到匯入、刪除、重建索引與使用者管理 |

**在網頁上管理使用者**：管理員登入後按標題列的「👥 使用者管理」，可以新增使用者、當場切換角色、重設密碼、刪除。角色調整立即生效；密碼被重設或帳號被刪除時，該使用者目前的登入會立刻失效。不能刪除自己目前登入的帳號，也不能刪除或降級最後一位管理員。這些操作都會寫入稽核記錄（`user_created`、`user_updated`、`user_deleted`，不含密碼）。尚未建立任何帳號時按鈕不會出現，第一個管理員要用下面的指令建立。

也可以在伺服器上用指令管理，不需要重啟服務，改動立刻生效：

```
docker exec -it isms-search python audit_web.py --add-user alice --role user   # 新增
docker exec -it isms-search python audit_web.py --add-user alice               # 已存在 = 改密碼（舊的登入狀態會失效）
docker exec -it isms-search python audit_web.py --del-user alice               # 刪除（對方目前的登入立刻失效）
docker exec -it isms-search python audit_web.py --list-users
```

- 第一個帳號預設為管理員；不能刪除最後一位管理員。
- 密碼至少 10 字元，以 PBKDF2-SHA256（60 萬次）雜湊後存在 `/data/users.json`（權限 0600），不存明文。
- 同一帳號從同一來源連續登入失敗 8 次後鎖定 30 秒，之後每次加倍，最長 5 分鐘（鎖定期間即使密碼正確也要等）；鎖定只影響被嘗試的那個帳號。登入狀態閒置 8 小時失效（`ISMS_SESSION_HOURS`）。
- Cookie 設為 HttpOnly、SameSite=Strict，HTTPS 下加 Secure；另有 Host / Origin 檢查、X-Frame-Options 與內容安全政策。
- 登入成功、失敗、被鎖定都會寫入稽核記錄 `/data/access.log`，見下一節「登入紀錄」。

**建立帳號失敗時**

| 看到的訊息 | 原因與做法 |
|---|---|
| `No such container: isms-search` | 容器不存在或已被刪除，先用「快速開始」的 `docker run` 建立。 |
| `container ... is not running` | 容器已停止，`docker start isms-search`。 |
| `這個指令要在互動式終端機輸入密碼` | 漏了 `-it`；要從腳本傳入密碼請改用 `--password-stdin`。 |
| `密碼至少 10 個字元` / `請混合大小寫字母或數字` | 密碼太簡單，換一個。 |
| `帳號只能用英數字與 . _ @ -` | 帳號不要用空白或中文。 |

容器不存在或停止時，也可以不經過容器直接寫入資料卷（`-v` 的名稱要和啟動服務時一致）：

```
docker run --rm -it -v isms-data:/data isms-search:latest python audit_web.py --add-user admin --role admin
```

## 登入紀錄

每次登入嘗試都會寫入 `/data/access.log`（每行一筆 JSON，存在 volume，容器重建後仍在）：

| 事件 | 時機 | 欄位 |
|---|---|---|
| `login_ok` | 登入成功 | 時間（含時區）、帳號、來源位址、`ua`（瀏覽器識別）、`host`（連線時使用的網址） |
| `login_fail` | 帳號或密碼錯誤 | 同上，另有 `reason`：`bad_password`（帳號存在、密碼錯）、`unknown_user`（帳號不存在）、`invalid_input` |
| `login_locked` | 因連續失敗被鎖定而拒絕的嘗試（連正確密碼也會被擋） | 同上，另有 `retry`（還要等幾秒） |
| `logout` | 登出 | 時間、帳號、來源位址 |
| `import` `delete` `reindex` `query` `user_set` `user_deleted` | 匯入、刪除、重建索引、查詢、帳號異動 | 查詢只記帳號與模式，**不記錄提問內容；任何紀錄都不含密碼** |

- `reason` 只寫在紀錄裡給管理員看；回給使用者的訊息一律是「帳號或密碼錯誤」，不會洩漏帳號是否存在。
- 時間使用容器的時區，映像預設 `TZ=Asia/Taipei`（可用 `-e TZ=...` 修改）。
- 單檔超過 5 MB 會輪替成 `access.log.1` … `access.log.10`，最多保留 10 份舊檔（約 55 MB）；超過就會刪除最舊的。需要長期保存請定期備份。

查看紀錄（含已輪替的舊檔）：

```
docker exec isms-search python audit_web.py --show-log                                     # 最後 50 筆
docker exec isms-search python audit_web.py --show-log --log-event login_fail,login_locked --log-last 200
docker exec isms-search python audit_web.py --show-log --log-user alice
docker exec isms-search python audit_web.py --show-log --log-last 0 --log-json > access-export.jsonl   # 全部匯出
```

### 來源位址：Docker 會把它遮住

紀錄裡的「來源位址」是伺服器看到的連線位址。**在 Mac 或 Windows 上用 Docker（含 Colima）時，所有人的連線都會被轉送，伺服器看到的位址一律是 Docker 閘道（例如 `172.17.0.1`）**，無法從位址分辨是哪個網段、哪台電腦。（Linux 上直接使用 Docker 通常保留真實位址。）這時紀錄仍有時間、帳號、結果、`ua` 與 `host`，但沒有真實來源。要取得真實來源位址，三擇一：

1. **不用 Docker，直接用 Python 執行**（見下方），伺服器直接看到真實位址。
2. **在主機上放 HAProxy，用 PROXY protocol 轉送**：HAProxy 在主機上接收連線，並在轉給容器前附上真實來源位址（TLS 仍由本服務處理，不需要把憑證交給代理）。
   ```
   # haproxy.cfg
   defaults
     mode tcp
     timeout connect 5s
     timeout client 5m
     timeout server 5m
   frontend isms
     bind *:8765
     default_backend app
   backend app
     server app 127.0.0.1:8766 send-proxy

   # 容器只發佈到本機 8766，並要求 PROXY 標頭
   docker run -d --name isms-search --restart unless-stopped \
     -p 127.0.0.1:8766:8765 -e ISMS_PROXY_PROTOCOL=1 -e ISMS_ALLOW_IP_HOSTS=1 \
     -v isms-data:/data isms-search:latest
   ```
   啟用 `ISMS_PROXY_PROTOCOL=1` 後，**每個連線都必須先送 PROXY 標頭，否則直接被拒絕**，所以容器的埠號一定要只發佈給代理（`127.0.0.1`），不能對區網開放，否則任何人都能偽造來源位址。本功能已用程式模擬 PROXY 標頭測試（含偽造與缺少標頭的情況）；**HAProxy 的設定範例沒有實際安裝測試**。
3. Linux 主機直接使用 Docker，通常不需要額外處理。

### 在網頁上查看目前的連線設定

管理員登入後，標題列有「🌐 連線設定」按鈕（一般使用者看不到，伺服器也會拒絕）。它**唯讀**，顯示目前實際生效的狀態，不是你當初下的指令：

| 分組 | 內容 |
|---|---|
| 連線方式 | HTTPS 或 HTTP、憑證來源（自簽 / 自備）、到期日與剩餘天數、SHA-256 指紋、憑證涵蓋的名稱、伺服器綁定的位址與埠號 |
| 存取控制 | 登入是否啟用、是否強制登入、帳號數（管理員 / 一般）、登入逾時、失敗鎖定規則 |
| 網路範圍 | **是否允許任何 IP 連線**（`ISMS_ALLOW_IP_HOSTS`；若設了但因沒有啟用登入而未生效，會明確標示）、允許的主機名稱、真實來源位址的取得方式 |
| 目前這個連線與記錄 | 伺服器看到你的位址與網址、伺服器時間與時區、稽核記錄檔位置與大小 |

下列情況會顯示提醒：沒有登入卻綁定在所有網路介面（紅色）、有登入卻沒有 HTTPS、設了「允許任何 IP」但沒有生效、憑證 30 天內到期、來源位址看起來是 Docker 閘道。畫面上沒有密碼、密碼雜湊與憑證私鑰。要修改設定，請調整啟動時的環境變數後重新建立容器（資料卷內的資料不受影響）。

## HTTPS 與憑證

- 預設自動產生自簽憑證（ECDSA P-256，有效 397 天，存在 `/data/tls/`）。到期前 30 天或主機名稱清單改變時，下次啟動自動重新產生。
- 使用公司簽發的憑證：把憑證與私鑰放進 `/data/tls/`，並設定 `-e ISMS_TLS_CERT=/data/tls/company.crt -e ISMS_TLS_KEY=/data/tls/company.key`。只有使用自備憑證時才送 HSTS 標頭（自簽憑證不送，否則瀏覽器連「繼續前往」都不給點）。
- 只支援 TLS 1.2 以上。

## 讓同事從其他電腦連線

只在「已建立帳號、已啟用 HTTPS」之後才這樣做。

1. 發佈埠號改成區網可連：`-p 8765:8765`（等於所有網路介面）。
2. 允許其他電腦連線，依網路選一種（可同時用）：

| 做法 | 設定 | 適用 |
|---|---|---|
| **允許任何 IP**（電腦 IP 由 DHCP 配發、會變動時） | `-e ISMS_ALLOW_IP_HOSTS=1` | 同事輸入電腦目前的 IP，例如 `https://192.168.1.10:8765`。IP 變了不必改設定，告訴同事新的 IP 即可。 |
| **用電腦名稱連線** | `-e ISMS_ALLOWED_HOSTS=電腦名稱.local -e ISMS_TLS_HOSTS=電腦名稱.local` | `https://電腦名稱.local:8765`。靠 mDNS 解析，Mac、iPhone、Windows 10/11 多半可用；不同網段（VLAN）或網路擋多播封包時會失敗。 |
| **公司內部 DNS 名稱** | `-e ISMS_ALLOWED_HOSTS=isms.company.local` + 公司憑證 | 請 IT 建立名稱並指向這台電腦。最穩定，也能消除瀏覽器警告。 |

**要讓所有網段都能連、又必須登入、並留下登入紀錄**，完整設定如下（映像預設已強制登入與 HTTPS）：

```
docker run -d --name isms-search --restart unless-stopped \
  -p 8765:8765 \
  -e ISMS_ALLOW_IP_HOSTS=1 \
  -v isms-data:/data \
  isms-search:latest
```

- 本服務本身**沒有來源網段的限制**：只要網路能路由到這台電腦的 8765 埠就能連線；沒有帳號密碼就進不去。能不能跨網段連到，取決於公司的路由與防火牆（以及這台電腦的系統防火牆），這部分不是本服務能控制的。
- 沒有登入的人只看得到登入頁；所有登入成功、失敗與鎖定都會寫入紀錄，見「登入紀錄」。
- 用 Docker 時紀錄的來源位址會是 Docker 閘道，看不出是哪個網段，請見「登入紀錄」的處理方式。

「允許任何 IP」是安全的：伺服器檢查連線網址的主機部分，是為了防止攻擊者用自己的網域指向你的電腦（DNS rebinding）。IP 位址不是網域名稱，這種攻擊用不上，所以放行；主機名稱仍須在名單內。這個選項只在已啟用登入時生效。

3. 自簽憑證不需要寫入 IP；用 IP 連線時瀏覽器會因自簽憑證出現警告，核對憑證指紋（`docker logs isms-search` 可查）後繼續即可。
4. 沒有內建防火牆、單一登入或多重驗證，請用公司網路限制來源，不要放到網際網路上。電腦睡眠或關機時同事就連不上。

## 設定一覽（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `OLLAMA_HOST_URL` | `http://host.docker.internal:11434` | Ollama 位址 |
| `EMBED_MODEL` | `bge-m3` | 嵌入模型（更換後需重建索引） |
| `AUDIT_BASE_DIR` | `/data`（映像內） | 程序書、索引、帳號、憑證、記錄的存放位置 |
| `ISMS_HTTPS` / `ISMS_REQUIRE_AUTH` | `1`（映像內） | 啟用 HTTPS / 強制登入 |
| `ISMS_TLS_CERT` / `ISMS_TLS_KEY` / `ISMS_TLS_HOSTS` | — | 自備憑證、自簽憑證要包含的名稱 |
| `ISMS_ALLOWED_HOSTS` / `ISMS_ALLOW_IP_HOSTS` | — | 允許的連線網址名稱 / 允許任何 IP |
| `ISMS_SESSION_HOURS` | `8` | 登入閒置逾時（小時） |
| `ISMS_MAX_PARALLEL` / `ISMS_MAX_QUEUE` / `ISMS_QUEUE_TIMEOUT` | `1` / `20` / `900` | 同時分析人數（要與 `OLLAMA_NUM_PARALLEL` 一致）/ 最多排隊人數 / 排隊逾時秒數 |
| `ISMS_CACHE` / `ISMS_CACHE_SIMILARITY` / `ISMS_CACHE_TTL_HOURS` / `ISMS_CACHE_MAX` | `1` / `0.90` / `24` / `500` | 語意快取：開關 / 相似度門檻 / 保留小時 / 最多筆數 |
| `ISMS_PROXY_PROTOCOL` | `0` | 設 `1` 後從 PROXY protocol 標頭取得真實來源位址（需搭配 HAProxy，見「登入紀錄」） |
| `TZ` | `Asia/Taipei`（映像內） | 容器時區，影響稽核記錄的時間 |
| `ISMS_OCR_LANG` / `ISMS_OCR_DPI` / `ISMS_OCR_MAX_PAGES` / `ISMS_TESSERACT` | `chi_tra+eng` / `300` / `150` / 自動尋找 | OCR 設定 |
| `ISMS_EXCEL_MAX_ROWS` | `5000` | 每個 Excel 檔最多匯入列數 |
| `MAX_VECTOR_DISTANCE` / `MAX_VECTOR_DISTANCE_FORWARD` | `0.89` / `1.03` | 「程序書沒有寫這件事」的判斷門檻（反向 / 正向），依單一文件校準，換文件集後可能需要調整 |
| `QUERY_REWRITE` | `0` | 設 `1` 以 LLM 改寫提問；實測在小模型上反而降低排序，預設關閉 |

## 管理

```
docker stop isms-search        # 停止
docker start isms-search       # 再啟動
docker logs -f isms-search     # 看記錄
docker rm -f isms-search       # 刪除容器（volume 內的資料仍保留）
docker volume rm isms-data     # 連同程序書、索引、帳號一起刪除
```

重新建置與匯出（Intel Mac / Windows 要建 amd64 版）：

```
docker build -t isms-search:latest .
docker buildx build --platform linux/amd64 -t isms-search:latest --load .
docker save isms-search:latest | gzip > isms-search_image.tar.gz     # 匯出給別台電腦；對方用 docker load < 檔案
```

## 不用 Docker、直接用 Python 執行

```
pip install -r requirements.txt
python3 audit_web.py                                        # 預設：只限本機、不需登入、HTTP
python3 audit_web.py --add-user admin --role admin          # 建立帳號後，下次啟動自動要求登入
python3 audit_web.py --https                                # 啟用 HTTPS（自簽憑證存在資料資料夾的 tls/）
python3 audit_web.py --https --cert 公司.crt --key 公司.key  # 使用公司憑證
python3 audit_web.py --require-auth                         # 即使還沒有帳號也不開放使用
```

資料存在 `AUDIT_BASE_DIR`，沒設定時是程式所在資料夾。**匯入掃描版 PDF 需要另外安裝 Tesseract 與繁體中文語言包**（Docker 映像已內建）：
- Mac：`brew install tesseract`，再把 [chi_tra.traineddata](https://github.com/tesseract-ocr/tessdata_fast/raw/main/chi_tra.traineddata) 放進 `$(brew --prefix)/share/tessdata/`。
- Windows：用 [UB Mannheim 的安裝程式](https://github.com/UB-Mannheim/tesseract/wiki)，安裝時勾選 Chinese (Traditional)，並把安裝資料夾加入 PATH（或設定 `ISMS_TESSERACT`）。

### 精簡版（無登入、無限制、無連線紀錄）

`audit_web_lite.py` 功能與網頁版相同（含目錄、檢索範圍、批次刪除、各種匯入格式），但**沒有帳號登入、HTTPS、主機與來源檢查，也不寫稽核記錄**，也沒有使用者管理與連線設定畫面。只需要 `audit_web_lite.py`、`audit_core.py`、`requirements.txt` 與 `web/index_lite.html`。

```
python3 audit_web_lite.py                  # http://127.0.0.1:8765，只限本機
python3 audit_web_lite.py --port 9000
python3 audit_web_lite.py --host 0.0.0.0   # 區網內任何人都能檢索、匯入、刪除，沒有任何驗證
```

只建議在可信的個人電腦上使用。與完整版共用同一份資料時，兩者的目錄與索引互通。

## 連不到 Ollama 時

- 預設連線位址是 `http://host.docker.internal:11434`，可用 `-e OLLAMA_HOST_URL=http://<位址>:11434` 修改。
- Linux 主機：加上 `--add-host=host.docker.internal:host-gateway`，並讓 Ollama 監聽 `0.0.0.0`（設定 `OLLAMA_HOST=0.0.0.0` 後重啟 Ollama）。**這會讓區網內任何人都能直接呼叫 Ollama**，請搭配防火牆，見「安全注意事項」。
- 頁面上方的橫幅會說明缺哪個模型，以及該執行的 `ollama pull` 指令。

## 安全注意事項

**預設值**
- **Docker 映像**：預設強制登入並使用 HTTPS，沒有建立帳號就沒有人能使用。埠號建議只發佈到 `127.0.0.1`。
- **直接用 Python 執行**：預設是「只限本機、HTTP、**不需登入**」，建立帳號或加 `--require-auth` 之後才要求登入。請**不要**在沒有登入的情況下用 `--host 0.0.0.0` 對外，也不要在開放區網時把 `ISMS_REQUIRE_AUTH` 設成 `0`（等於任何人都能匯入、刪除程序書）。

**需要使用者自己負責的部分**
- **資料沒有加密**：程序書、索引、`users.json`（雜湊後的密碼）、`tls/server.key`（憑證私鑰）都以一般檔案存放。請用磁碟加密與帳號權限保護主機；備份時把 `users.json` 與 `server.key` 當成機密。
- **Ollama 本身不需要登入**：Linux 上為了讓容器連線，把 Ollama 設成監聽 `0.0.0.0` 後，區網內任何人都能直接呼叫模型。請用防火牆只允許 Docker 網段連入。
- **匯入的內容會成為模型的參考資料**：只有管理員能匯入，但惡意或被竄改的文件可能夾帶指示、影響判定結果（提示注入）。請只匯入可信來源的文件；PDF、Word、Excel 由 pdfium、openpyxl 等函式庫解析，來路不明的檔案請先掃毒。
- **登入失敗鎖定的限制**：鎖定以「來源位址 + 帳號」為單位，只影響被嘗試的帳號，不會讓其他人無法登入。但經 Docker 轉送後，伺服器看到的來源位址都是 Docker 閘道（實測為 `172.17.0.1`），所以有人對某個帳號（例如 `admin`）反覆輸入錯誤密碼，該帳號會被鎖住數分鐘，真正的使用者要等鎖定結束，或由管理員重新啟動容器解除（重啟也會登出所有人）。鎖定只防暴力猜密碼，無法防止用大量不同帳號試少數常見密碼；請維持密碼長度與複雜度要求，並只讓可信的內部網路連到本服務。
- **稽核記錄**：保留最近約 55 MB（10 份輪替檔），更舊的會被刪除，需要長期保存請定期匯出；Docker 下看不到真實來源位址，見「登入紀錄」。
- **更新**：`requirements.txt` 沒有鎖定套件版本，基底映像也會更新；請定期重新建置並掃描映像。容器以非 root 使用者（uid 10001）執行。

## 已知限制

- AI 判定（正向查核）只是初判。llama3.x 小模型有時引用錯條文或判定與說明矛盾，結果會附「其他相關條文」供複核；需要可靠判定請改用更大的模型或人工複核。
- 同時分析的人數預設 1，其餘排隊（見「多人同時查詢：排隊與快取」）。在實測的這台 Mac 上，Ollama 開並行幾乎沒有加速（見該節的數字）。
- 沒有多重驗證、單一登入、忘記密碼流程（忘記密碼由管理員用指令重設）。
- 實際測試主要在 Mac（Apple 晶片）+ Colima 上進行；Windows、Linux、區網多人連線與 amd64 映像未實測。
- 檢索門檻與評估是用少量文件校準的；文件集差異大時，結果品質需自行驗證。

## 使用的元件與授權

本專案**尚未指定授權條款**（預設保留所有權利）。使用到的主要元件各有授權，請自行確認並遵守：

- 模型：Ollama、bge-m3；**Llama 3.1 / 3.2 適用 Meta 的 Llama Community License**（模型不含在本專案內，由使用者自行下載）。
- Python 套件：chromadb、requests、cryptography、pypdfium2、Pillow、openpyxl、xlrd、defusedxml。
- 系統套件（Docker 映像內）：Tesseract OCR 與繁體中文語言資料。
