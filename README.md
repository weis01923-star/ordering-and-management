# 專題名稱：點餐與管理系統

**作者：** 黃暐升 - 11403028A、莊富閎 - 11403083A、蔡承宏 - 11403085A

## 專題簡介

本專題以課本《Foundations of Python Network Programming》第 7 章的 `zen_utils.py` 為基礎，做成一套**餐廳點餐與管理系統**。系統由 1 個伺服器和 3 種客戶端（顧客、廚師、櫃檯）組成，透過 TCP 一問一答：顧客點餐 → 廚師做好按完成 → 櫃檯結帳，點錯可由櫃檯作廢。伺服器保存菜單與訂單、記錄所有操作，並擋下惡意連線。

## 功能特色

- ✅ 三種客戶端：顧客（報桌號、看菜單、點餐、查訂單）、廚師（標記完成）、櫃檯（結帳、作廢、今日營收）
- ✅ 多人同時連線：每個客戶端一條執行緒，伺服器依身分檢查每個指令的權限
- ✅ 訂單流程不能跳步驟：待製作 → 已完成 → 已結帳，結帳前可作廢
- ✅ 伺服器紀錄永遠不刪：廚師、櫃檯只能從自己的畫面刪除處理完的訂單
- ✅ 送單時比對顧客確認的價格，菜單剛被改價就請顧客重新確認
- ✅ 廚師、櫃檯可開啟自動刷新，新訂單自動出現
- ✅ 伺服器主控台：新增菜品、改價格、看全部訂單、看連線、踢人
- ✅ 資料存成 JSON 檔，重開後還在；同一份資料只能開一個伺服器
- ✅ 應用層防護：連線數上限、報到期限、慢速訊息逾時、每秒訊息上限、訊息長度上限、密碼錯誤封鎖

## 系統架構

![系統架構圖](docs/images/architecture.png)

## 協定設計

### 訊息格式

- 每則訊息是一個 **JSON 物件**，UTF-8 編碼，**以換行字元 `\n` 結尾**，一問一答
- 客戶端送 `{"cmd": "指令", ...}`，伺服器回 `{"ok": true, ...}` 或 `{"ok": false, "error": "原因"}`
- 每條連線要先用 `HELLO` 報身分（顧客報桌號，廚師、櫃檯要密碼），才能用該角色的指令
- 改良課本的 `recv_until()`：改用換行結尾、用緩衝區切出完整訊息、一則最多 64 KB、限時傳完

| 指令 | 誰能用 | 作用 |
|---|---|---|
| `MENU` | 任何人 | 看菜單 |
| `HELLO` | 任何人 | 報身分 |
| `ORDER` | 顧客 | 點餐（附上確認時看到的品名與價格） |
| `MY_ORDERS` | 顧客 | 查自己這桌的訂單 |
| `LIST_ORDERS` | 廚師、櫃檯 | 看訂單（櫃檯另有今日營收） |
| `MARK_DONE` | 廚師 | 待製作 → 已完成 |
| `PAY` | 櫃檯 | 已完成 → 已結帳 |
| `VOID` | 櫃檯 | 作廢（結帳前） |
| `HIDE` | 廚師、櫃檯 | 從自己的畫面刪除處理完的訂單 |

### 範例

```
客戶端: {"cmd": "HELLO", "role": "customer", "table": 3}
伺服器: {"ok": true, "role": "customer", "table": 3}

客戶端: {"cmd": "ORDER", "items": [{"id": 1, "qty": 2, "name": "牛肉麵", "price": 120}]}
伺服器: {"ok": true, "order": {"id": 1, "table": 3, "total": 240, "status": "PENDING", ...}}

客戶端: {"cmd": "PAY", "id": 1}
伺服器: {"ok": false, "error": "訂單 #1 目前是「待製作」，不能結帳"}
```

## 安裝與執行

### 需求

- Python 3.7+（實測 Python 3.13、3.14）
- 其他依賴：無（只用 Python 標準函式庫）

### 安裝

1. 在 GitHub 頁面按 **Code** → **Download ZIP** 解壓縮（建議放在不會被 OneDrive 同步的資料夾）
2. 在資料夾開啟終端機，每個程式開一個視窗：

```
python server.py 127.0.0.1             伺服器（先開）
python customer_client.py 127.0.0.1    顧客
python chef_client.py 127.0.0.1        廚師（密碼 chef123）
python counter_client.py 127.0.0.1     櫃檯（密碼 counter123）
```

多台電腦時，伺服器改用 `python server.py 0.0.0.0`，客戶端把 `127.0.0.1` 換成伺服器的 IP。

## 測試結果

- 自動測試 `python -m unittest discover -s tests -v`：**148 個全部通過**（Linux、Python 3.13）；Windows 上的正常結果是 `OK (skipped=6)`（6 個模擬 Ctrl+C 的測試只能在 Linux 執行）
- 防護自我測試 `python tools/attack_test.py 127.0.0.1`：

| 項目 | 結果 | 數據 |
|---|---|---|
| 連線洪水 | 通過 | 一次開 15 條連線：接受 10 條、拒絕 5 條 |
| 佔線不報到 | 通過 | 15.0 秒後被伺服器斷線 |
| 慢速傳送 | 通過 | 一秒傳一個字，10.0 秒後被斷線 |
| 請求洪水 | 通過 | 成功 19 個、被拒絕 50 個，最後被斷線 |
| 超長訊息 | 通過 | 100 KB 沒有結尾 → 回覆「訊息太長」並斷線 |
| 密碼暴力破解 | 通過 | 猜到第 5 次被封鎖 60 秒 |
| 正常服務 | 通過 | 攻擊結束後一般顧客照常報到、查菜單 |

（截圖中把輸入的文字標成黃色，方便閱讀；實際畫面沒有顏色。）

![自動測試結果](docs/images/screen_tests.png)

![顧客端](docs/images/screen_customer.png)

![廚師端](docs/images/screen_chef.png)

![櫃檯端](docs/images/screen_counter.png)

![伺服器](docs/images/screen_server.png)

![防護自我測試](docs/images/screen_attack.png)

## 未來改進方向

- [ ] 加密連線（TLS）與密碼雜湊儲存（目前明碼）
- [ ] 顧客身分驗證（目前只靠桌號）
- [ ] 每筆下單附唯一編號，斷線後可安全重送
- [ ] 伺服器主動推播新訂單，取代每 3 秒輪詢
- [ ] 圖形介面（tkinter）
- [ ] 改用資料庫（SQLite）、訂單清單分頁

## 參考資料

- Brandon Rhodes, John Goerzen, *Foundations of Python Network Programming*, 3rd ed., Apress（第 7 章 `zen_utils.py`）
- Python 官方文件：socket、threading、json、logging、unittest
