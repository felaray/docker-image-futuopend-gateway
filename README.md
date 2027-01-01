# docker-image-futuopend-gateway

富途 OpenD 的**查價閘道**：只轉發行情和訂閱，擋下交易、帳戶和其他功能。

要搭配 [docker-image-futuopend](https://github.com/felaray/docker-image-futuopend) 使用：

| repo | 角色 | 負責 |
|---|---|---|
| [docker-image-futuopend](https://github.com/felaray/docker-image-futuopend) | OpenD 本體（全通） | 執行 OpenD、登入網頁、驗證碼 |
| 本 repo | 閘道（只查價） | 白名單轉發，以及一起啟動兩者的 `compose.yaml` |

```
自己的電腦（富途 SDK）── 11111 ──┐
                                 ├─ gateway ── 內部網路 ── opend
雲端 agent ─ Cloudflare Tunnel ──┘
```

OpenD 的 11111 埠不對外開放，只有閘道連得到。需要下單的程式請加入同一個 compose 網路，直接連 `opend:11111`。

## 啟動

```sh
docker build -t futuopend-gateway .
docker compose up -d
```

不用 `docker compose build`，因為它需要 buildx 0.17 以上，有些 NAS（例如 UGOS）內建的版本較舊。

1. 打開 `http://主機:8000/` 登入富途。帳密存在 volume `futu-login`，之後不用再填。
2. 程式改連 `主機:11111`，和直接連 OpenD 一樣使用富途 SDK，訂閱和推送都支援：

```python
from futu import OpenQuoteContext
ctx = OpenQuoteContext(host="主機", port=11111)
print(ctx.get_market_snapshot(["HK.00700"]))
```

被擋下的功能會立即回傳 `Blocked by futuopend-gateway: only quotes are forwarded`，閘道日誌也會記錄 `BLOCKED` 和功能編號。

> 11111 和 8000 都沒有密碼保護，請只在信任的網路使用，不要在路由器上轉發。

## 從外部連線（HTTP API）

給雲端 agent，或不在家裡網路的電腦使用。需要一個已加入 Cloudflare 的網域，不用在路由器設定轉發。

### 1. 建立 Tunnel

在 Cloudflare 後台的 **Networking → Tunnels → Create a tunnel** 建立，然後複製它顯示的安裝指令。token 就在裡面，**不用執行**。

### 2. 存入 token，產生金鑰

```sh
bash setup-cloud.sh
```

貼上整段安裝指令或 token。腳本會產生 `cloud` 和 `pc` 兩把金鑰，連同 token 寫入 `.env`，並把金鑰顯示出來。請存進密碼管理工具。

### 3. 啟動

```sh
docker compose --profile cloud up -d
```

閘道啟動時會讀取 `.env` 裡的金鑰，不用另外設定。

### 4. 設定網址

進入剛才的 Tunnel → **Routes → Add route → Published application**：

- 子網域和網域：例如 `quote` 和 `example.com`
- Service URL：`http://gateway:8090`（`gateway` 是容器名稱，照填即可）

注意要從 Tunnel 裡面新增。全域的 **Routes** 頁面只有 Tunnel CIDR、Tunnel 主機名稱等選項，是給私人網路用的。

再到該網域的 **SSL/TLS → Edge Certificates** 打開 **Always Use HTTPS**。它會套用到整個網域。

### 5. 確認

先不帶金鑰，應該回應 401：

```sh
curl -i "https://quote.example.com/v1/quote?codes=HK.00700"
```

再帶金鑰查一次（PowerShell，輸入時不會顯示）：

```powershell
$k = Read-Host 'API 金鑰' -AsSecureString; (Invoke-RestMethod 'https://quote.example.com/v1/quote?codes=HK.00700,US.AAPL' -Headers @{Authorization = 'Bearer ' + [Net.NetworkCredential]::new('', $k).Password}).data | Format-Table code, name, last_price, update_time
```

### 6. 設定 agent

把金鑰放進 agent 平台的密鑰（secret）或環境變數，不要寫進提示詞或程式碼。每個請求都要帶 `Authorization: Bearer <金鑰>`：

```python
import os, requests

r = requests.get(
    "https://quote.example.com/v1/quote",
    params={"codes": "HK.00700,US.AAPL"},
    headers={"Authorization": f"Bearer {os.environ['FUTU_GATEWAY_KEY']}"},
    timeout=20,
)
r.raise_for_status()
print(r.json()["data"])
```

- 網址一定要用 `https://`，否則金鑰會以明文送出。
- Python 內建的 `urllib` 會被 Cloudflare 擋下（錯誤 1010），請改用 `requests`，或自訂 User-Agent。

### 新增、更換或撤銷金鑰

編輯 `.env` 的 `API_KEYS`，格式是 `名稱:金鑰`，用逗號分隔，每把至少 32 個字元：

```
API_KEYS=cloud:金鑰一,pc:金鑰二
```

每個 agent 各用一把，要停用某個 agent，刪掉它那一組即可。改完後重新執行第 3 步，只會重啟閘道，富途不用重新登入。

新金鑰可以這樣產生：

```sh
od -An -tx1 -N32 /dev/urandom | tr -d ' \n'; echo
```

### API

| 路徑 | 說明 |
|---|---|
| `GET /v1/quote?codes=HK.00700,US.AAPL` | 報價，一次最多 50 檔 |
| `GET /v1/kline?code=US.AAPL&ktype=day&count=100` | 最新的 `count` 筆 K 線。可加 `end`；加了 `start` 則從那天往後取（YYYY-MM-DD） |
| `POST /v1/call` | 呼叫白名單內的 SDK 函式，例如 `{"method":"get_market_state","args":{"code_list":["HK.00700"]}}` |
| `GET /v1/methods` | 列出可用的函式 |

`ktype`：1m、5m、15m、30m、60m、day、week、month。HTTP 沒有即時推送，需要訂閱請用 11111 埠。

| 錯誤 | 意思 |
|---|---|
| 401 | 金鑰錯誤 |
| 403 | 函式不在白名單；若內容是 `error code: 1010`，是被 Cloudflare 擋下，見上方第 6 步 |
| 429 | 太頻繁，預設 30 秒 50 次 |
| 502 | 富途拒絕，例如沒有行情權限 |
| 503 / 504 | 連不到 OpenD，或它還沒登入 |

## 修改放行規則

規則都在 [`policy.py`](policy.py)：`PROTO_IDS` 管原生協定，`METHODS` 管 HTTP。沒列出的一律擋下，包括富途日後新增的功能。

以下是刻意不放行的：交易（2xxx）、帳號資料、驗證碼、測試指令，以及自選股和到價提醒。

## 測試

```sh
pip install -r requirements.txt
python -m unittest
```

測試只用模擬的 OpenD，不會連到富途。
