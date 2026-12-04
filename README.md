# 專題名稱：點餐與管理系統

**作者：** 黃暐升 - 11403028A、莊富閎 - 11403083A、蔡承宏 - 11403085A

<!-- docx-skip-start -->
> 另見：[專題計畫書](docs/專題計畫書.md)　｜　[展示腳本](docs/展示腳本.md)　｜　Word 版：[Readme.docx](Readme.docx)
<!-- docx-skip-end -->

## 專題簡介

本專題以課本《Foundations of Python Network Programming》第 7 章的 `zen_utils.py` 為基礎，擴展成一套**餐廳點餐與管理系統**。

系統由 **1 個伺服器** 和 **3 種客戶端** 組成，彼此透過 **TCP**（一種保證資料不遺失、不亂序的網路傳輸方式）一問一答：

| 程式 | 使用者 | 做什麼 |
|---|---|---|
| `server.py` | 伺服器管理員 | 保存菜單與訂單、記錄所有操作、管理連線、擋下惡意連線 |
| `customer_client.py` | 顧客 | 報桌號、看菜單、點餐、查自己的訂單狀態 |
| `chef_client.py` | 廚師 | 看訂單、做好後標記完成 |
| `counter_client.py` | 櫃檯 | 結帳、作廢點錯的訂單、看今日營收 |

一張訂單的流程：

```
顧客點餐 ──> 待製作 ──(廚師按完成)──> 已完成 ──(櫃檯結帳)──> 已結帳
                │                          │
                └──────(櫃檯作廢，結帳前都可以)──────> 已作廢
```

設計原則是「**伺服器的紀錄永遠不刪**」：顧客送出後不能刪除；廚師和櫃檯可以把處理完的訂單從**自己的畫面**刪掉，但伺服器裡的訂單和 log 都會保留，方便日後查帳。

## 功能特色

- ✅ **三種角色、各自的程式**：顧客、廚師、櫃檯分開，每條連線先「報身分」，伺服器依身分決定能用哪些指令
- ✅ **多人同時連線**：每個客戶端一條執行緒（thread，讓程式同時處理好幾件事），三台以上同時操作不會卡住
- ✅ **完整訂單流程**：點餐 → 完成 → 結帳，點錯可由櫃檯作廢；狀態不能跳步驟（例如還沒做好不能結帳）
- ✅ **刪除只影響自己的畫面**：還沒處理完的訂單不能刪；刪除後重新連線也不會再出現；伺服器紀錄保留
- ✅ **自動刷新**：廚師、櫃檯可以開啟每 3 秒自動向伺服器詢問（輪詢），新訂單會自動跳出
- ✅ **伺服器主控台**：在伺服器視窗直接打指令，新增菜品、改價格、看全部訂單、看誰在線上、踢掉連線
- ✅ **資料存檔**：菜單、訂單存成 JSON 檔，伺服器重開後資料還在；存檔採「先寫暫存檔再替換」，不會寫到一半壞掉
- ✅ **完整紀錄（log）**：所有連線、點餐、狀態變更都同時顯示在畫面並寫入 `server.log`
- ✅ **應用層防護**：連線數上限、報到逾時、慢速訊息逾時、每秒請求上限、訊息長度上限、密碼錯誤封鎖
- ✅ **改進的協定**：修正課本 `recv_until()` 的訊息黏在一起、沒有長度上限、會永遠等待等問題
- ✅ **75 個自動測試**＋防護自我測試工具

## 系統架構

![系統架構圖](docs/images/architecture.png)

### 檔案結構

```
ordering-and-management/
├── server.py            伺服器：連線管理、指令處理、防護、存檔
├── server_console.py    伺服器主控台：在伺服器視窗打的管理指令
├── customer_client.py   顧客端
├── chef_client.py       廚師端
├── counter_client.py    櫃檯端
├── client_base.py       三個客戶端共用：連線、自動重連、輸入檢查、表格對齊、自動刷新
├── protocol.py          協定：訊息格式、讀訊息（改良版 recv_until）、共用規則
├── storage.py           安全存檔（先寫暫存檔再替換）
├── zen_utils.py         課本第 7 章原版（沒有修改，沿用其中兩個函式）
├── data/
│   ├── menu.json        菜單
│   ├── accounts.json    廚師、櫃檯的密碼
│   └── orders.json      訂單（第一次點餐後自動產生，不上傳 GitHub）
├── tests/               自動測試（依開發步驟分檔）
├── tools/
│   ├── attack_test.py   防護自我測試（只能測自己的伺服器）
│   ├── seed_demo.py     產生展示用的測試訂單
│   └── build_docx.py    把 README.md 轉成 Readme.docx
└── docs/                計畫書、展示腳本、圖片
```

### 與課本 `zen_utils.py` 的關係

| 課本原本的做法 | 本專題 |
|---|---|
| `parse_command_line()` 讀 IP 和埠號 | 直接沿用（伺服器、三個客戶端都用） |
| `create_srv_socket()` 建立伺服器 socket | 直接沿用 |
| `accept_connections_forever()` 一次只服務一人 | 改成每個連線一條執行緒；並在接受連線時檢查連線數上限 |
| `recv_until(sock, b'?')` 讀到 `?` 為止 | 改寫成 `protocol.MessageReader`（見下方協定設計） |
| `aphorisms` 字典：問題 → 答案 | 擴展成 `handlers` 字典：指令 → 處理函式＋可使用的角色 |

## 協定設計

### 訊息格式

- 每一則訊息是**一個 JSON 物件**，用 UTF-8 編碼，**最後加一個換行字元 `\n`** 當結尾
- 客戶端送出 `{"cmd": "指令", ...其他欄位}`，伺服器回覆 `{"ok": true, ...}` 或 `{"ok": false, "error": "原因"}`
- 一律一問一答：客戶端送一則、伺服器回一則
- 每條連線要先用 `HELLO` 報身分，才能使用該角色的指令

### 指令一覽

| 指令 | 誰能用 | 要送的欄位 | 成功時回覆 |
|---|---|---|---|
| `MENU` | 任何人 | — | `menu` 菜單 |
| `HELLO` | 任何人 | 顧客：`role="customer"`, `table`<br>廚師／櫃檯：`role="chef"`/`"counter"`, `password` | `role`, `table` |
| `ORDER` | 顧客 | `items=[{"id": 菜品編號, "qty": 數量}, ...]` | `order` 訂單 |
| `MY_ORDERS` | 顧客 | — | `orders` 這一桌的訂單 |
| `LIST_ORDERS` | 廚師、櫃檯 | — | `orders`（自己刪過的不會出現）；櫃檯另有 `paid_total` |
| `MARK_DONE` | 廚師 | `id` | `order`（待製作 → 已完成） |
| `PAY` | 櫃檯 | `id` | `order`（已完成 → 已結帳） |
| `VOID` | 櫃檯 | `id` | `order`（待製作／已完成 → 已作廢） |
| `HIDE` | 廚師、櫃檯 | `id` | `id`（廚師：已完成以後才能刪；櫃檯：已結帳或已作廢才能刪） |

### 範例

```
客戶端: {"cmd": "HELLO", "role": "customer", "table": 3}
伺服器: {"ok": true, "role": "customer", "table": 3}

客戶端: {"cmd": "ORDER", "items": [{"id": 1, "qty": 2}, {"id": 6, "qty": 1}]}
伺服器: {"ok": true, "order": {"id": 1, "table": 3, "items": [...], "total": 275, "status": "PENDING", ...}}

客戶端: {"cmd": "PAY", "id": 1}          （廚師還沒按完成）
伺服器: {"ok": false, "error": "訂單 #1 目前是「待製作」，不能結帳"}
```

### 改進的協定設計（相對於課本）

| 課本 `recv_until()` 的問題 | 改進方法 |
|---|---|
| 用 `?` 當結尾，但內容本身也可能有 `?` | 改用換行；JSON 會把內容裡的換行寫成 `\n` 兩個字元，真正的換行只出現在結尾 |
| 一次 `recv()` 收到兩則訊息會黏成一則 | 用緩衝區（buffer）暫存，每次只切出一則完整訊息，剩下的留給下一次 |
| 沒有長度上限，對方一直送就吃光記憶體 | 一則訊息最多 64 KB，超過就斷線 |
| 對方不講完話就永遠等下去 | 一則訊息開始傳後 10 秒內要傳完；連上後 15 秒內要報到 |
| 只能傳英文 bytes | 用 UTF-8 JSON，中文、數字、清單都能傳 |

### 防護設計

課堂上討論的 SYN flood（大量「三向交握握到一半」的連線）發生在作業系統核心，Python 程式在 `accept()` 拿到連線時交握已經完成，程式看不到、也擋不了；這類攻擊要靠作業系統內建的 **SYN cookies** 或防火牆處理。

本專題在**應用層**（我們自己的程式）做「同樣精神」的防護：不讓「連上來卻不好好講話」的連線佔住資源。

| 防護 | 擋什麼 | 設定值 |
|---|---|---|
| 每個 IP 連線上限 | 一台電腦開一堆連線佔資源 | 10 條 |
| 總連線上限 | 伺服器被塞滿 | 100 條 |
| 報到逾時 | 連上後不報到、一直佔著位子（應用層版本的「握一半」） | 15 秒 |
| 慢速訊息逾時 | 一個字一個字慢慢傳（Slowloris 攻擊） | 10 秒 |
| 每秒請求上限 | 狂送請求洗版 | 每條連線每秒 20 個，累犯 50 次斷線 |
| 訊息長度上限 | 送超大訊息撐爆記憶體 | 64 KB |
| 密碼錯誤封鎖 | 暴力猜密碼 | 同一 IP 錯 5 次封鎖 60 秒 |
| log 防洗版 | 攻擊時同樣的警告大量寫入 log | 同類警告 5 秒記一次 |

正常使用者不受影響：顧客輸入桌號想太久被逾時斷線，客戶端會自動重新連線；報到之後就沒有閒置時間限制。

## 安裝與執行

### 需求

- Python 3.7 以上（實測 Python 3.13、Python 3.14）
- 其他依賴：**無**，只用 Python 內建的標準函式庫
- （只有要重新產生 Word 檔時才需要 `python-docx`，平常執行不需要）

### 安裝

1. 在本頁按綠色 **Code** → **Download ZIP**，解壓縮；或 `git clone https://github.com/weis01923-star/ordering-and-management.git`
2. 在解壓縮後的資料夾開啟終端機（檔案總管網址列輸入 `cmd` 按 Enter）

### 執行（同一台電腦）

每個程式開一個終端機視窗：

```
python server.py 127.0.0.1             伺服器（先開）
python customer_client.py 127.0.0.1    顧客
python chef_client.py 127.0.0.1        廚師（預設密碼 chef123）
python counter_client.py 127.0.0.1     櫃檯（預設密碼 counter123）
```

- 密碼存在 `data/accounts.json`，正式使用請修改
- 埠號預設 1060，可以用 `-p` 指定，例如 `python server.py 127.0.0.1 -p 2000`（客戶端也要加同樣的 `-p`）

### 執行（多台電腦）

1. 伺服器那台：`python server.py 0.0.0.0`，第一次執行 Windows 防火牆跳出視窗時，勾選「私人網路」並允許
2. 在伺服器那台輸入 `ipconfig`，找到「IPv4 位址」，例如 `192.168.1.23`
3. 其他電腦：`python customer_client.py 192.168.1.23`（廚師、櫃檯同理）
4. 學校 Wi-Fi 可能會擋裝置之間互連，連不上時可改用手機熱點，或全部在同一台電腦開

### 伺服器管理指令（在伺服器視窗直接打）

| 指令 | 作用 |
|---|---|
| `menu` | 看菜單 |
| `add 品名 價格` | 新增菜品，例如 `add 滷肉飯 35` |
| `price 編號 價格` | 修改價格（已點過的訂單金額不變） |
| `remove 編號` | 移除菜品 |
| `orders` | 看全部訂單，包含被廚師、櫃檯刪除的 |
| `who` | 看目前有誰連線 |
| `kick 連線編號` | 踢掉一條連線 |
| `pause` / `resume` | 暫停／恢復在畫面顯示 log（log 檔照常記錄） |
| `help` / `quit` | 說明／關閉伺服器（也可以按 Ctrl+C） |

### 自動測試與防護測試

```
python -m unittest discover -s tests -v      執行 75 個自動測試（約 10 秒）
python tools/attack_test.py 127.0.0.1        防護自我測試（伺服器要先開；約 30 秒）
```

## 測試結果

### 測試環境

- Linux、Python 3.13：全部 75 個自動測試、完整操作流程、防護自我測試（下方畫面皆為實際執行輸出）
- Windows 11、Python 3.14.6：手動驗收伺服器啟動、看菜單、多人同時連線、log、Ctrl+C 關閉，以及當時的自動測試

### 自動測試：75 個全部通過

| 測試檔 | 項目 | 數量 |
|---|---|---|
| `test_step1.py` | 連線、看菜單、格式錯誤、訊息分段／黏包、超長訊息、多人同時連線 | 12 |
| `test_step2.py` | 報桌號、點餐檢查、只看自己的單、價格固定、10 人同時點餐編號不重複、存檔與重開 | 17 |
| `test_step3_4.py` | 密碼登入、角色權限、完整流程、不能跳步驟、作廢、刪除規則、廚師端與櫃檯端程式 | 18 |
| `test_step5.py` | 主控台改菜單、改價不影響舊單、看訂單、看連線、踢人、實際執行 `server.py` | 14 |
| `test_step6.py` | 連線上限、報到逾時、慢速訊息、請求洪水、密碼封鎖、攻擊中正常使用者不受影響 | 14 |

![自動測試結果](docs/images/screen_tests.png)

### 實際操作畫面

**顧客端**：3 號桌點牛肉麵 2 份、滷肉飯 1 份（滷肉飯是伺服器剛用 `add` 新增的），送出前確認明細

![顧客端](docs/images/screen_customer.png)

**廚師端**：開啟自動刷新，顧客一點餐就自動跳出「新訂單」；按 Ctrl+C 回選單後標記完成

![廚師端](docs/images/screen_chef.png)

**櫃檯端**：結帳 #1（收 275 元）、作廢 5 號桌點錯的 #2

![櫃檯端](docs/images/screen_counter.png)

**顧客端稍後再查**：狀態已變成「已結帳」

![顧客端查詢](docs/images/screen_customer_after.png)

**伺服器**：每個動作都有紀錄；黃色是在伺服器視窗打的 `add`、`who`、`orders` 指令。櫃檯刪除了 #1，但 `orders` 仍看得到

![伺服器](docs/images/screen_server.png)

### 防護測試數據

執行 `python tools/attack_test.py 127.0.0.1` 的結果（另以 `--password-test` 測得：猜到第 5 次被封鎖）：

| 項目 | 結果 | 數據 |
|---|---|---|
| 連線洪水 | 通過 | 一次開 15 條連線：接受 10 條、拒絕 5 條 |
| 佔線不報到 | 通過 | 15.0 秒後被伺服器斷線 |
| 慢速傳送 | 通過 | 一秒傳一個字，10.0 秒後被斷線 |
| 請求洪水 | 通過 | 成功 19 個、被拒絕 50 個，最後被斷線 |
| 超長訊息 | 通過 | 100 KB 沒有結尾 → 回覆「訊息太長」並斷線 |
| 密碼暴力破解 | 通過 | 猜到第 5 次被封鎖 60 秒 |
| 正常服務 | 通過 | 攻擊結束後一般顧客照常報到、查菜單 |

![防護自我測試](docs/images/screen_attack.png)

## 未來改進方向

- [ ] 加密連線（TLS）：目前密碼和訂單是明碼傳送，同一個網路的人可能攔截
- [ ] 密碼改用雜湊（hash）儲存，不直接存明碼
- [ ] 顧客身分驗證：目前只靠桌號，輸入別桌桌號就看得到別桌訂單
- [ ] 圖形介面（tkinter）：目前是終端機介面
- [ ] 伺服器主動推播新訂單，取代每 3 秒詢問一次（輪詢）
- [ ] 改用資料庫（例如 SQLite），訂單很多時查詢更快
- [ ] 網路層防護：SYN flood 交給作業系統 SYN cookies、防火牆或前置的反向代理
- [ ] 菜單分類、售完標記、每日營收報表

## 參考資料

- Brandon Rhodes, John Goerzen, *Foundations of Python Network Programming*, 3rd ed., Apress — 第 7 章 `zen_utils.py`（<https://github.com/brandon-rhodes/fopnp>）
- Python 官方文件：[socket](https://docs.python.org/3/library/socket.html)、[threading](https://docs.python.org/3/library/threading.html)、[json](https://docs.python.org/3/library/json.html)、[logging](https://docs.python.org/3/library/logging.html)、[unittest](https://docs.python.org/3/library/unittest.html)
