# 03｜嚴格零月費資料源與資料管線設計

本文件規劃「**嚴格零資料源月費**」條件下，涵蓋台股行情、法人籌碼、期貨未平倉、美股科技權值股、全球總經指標與即時財經新聞的完整資料擷取與容錯管線。

---

## 一、零月費資料源清冊（Data Source Registry）

所有資料來源皆優先選用**官方開放資料（OpenAPI / CSV / JSON）**、**免費註冊 API Key（無須綁卡）**與**標準 RSS Feed**，避免脆性網頁爬蟲導致頻繁維修：

### 1.1 台股行情、籌碼與重訊（核心主戰場）

| 資料類別 | 主要免費來源 (Primary) | 備援來源 (Fallback) | 關鍵欄位 | 更新時間 (TST) |
|---|---|---|---|---|
| **上市大盤與個股日行情** | **TWSE OpenAPI** (`openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL`, `FMTQIK`) | **FinMind 免費 API** / `yfinance` (`^TWII`, `2330.TW`) | 收盤價、漲跌、成交值、成交量、本益比 | 交易日 14:30 後 |
| **上櫃（OTC）指數與個股** | **TPEx 櫃買中心 OpenAPI** (`www.tpex.org.tw/openapi/v1/...`) | **FinMind 免費 API** / `yfinance` (`^TWOII`, `*.TWO`) | 櫃買指數、中小型股成交值與強弱 | 交易日 15:00 後 |
| **三大法人現貨買賣超** | **TWSE/TPEx 法人買賣超 JSON** (`BFI82U`, `T86`) | **FinMind** (`TaiwanStockInstitutionalInvestorsBuySell`) | 外資、投信、自營商（自行／避險）買賣超 | 交易日 15:00–15:30 |
| **外資台指期未平倉口數** | **TAIFEX 台灣期交所開放資料** (`openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsByTheDate`) | **FinMind** (`TaiwanFuturesInstitutionalInvestors`) | 外資台指期（TX）多空未平倉淨口數、單日增減 | 交易日 15:30–16:00 |
| **融資融券餘額** | **TWSE 信用交易統計** (`MI_MARGN`) | **FinMind** (`TaiwanStockMarginPurchaseShortSale`) | 大盤融資增減（億元）、個股資券比變化 | 交易日 20:30–21:00（供隔日早報與次日比對） |
| **公司重大訊息與月營收** | **TWSE OpenAPI / MOPS 公開資訊觀測站** (`t187ap04_L`, `t187ap05_L`) | 鉅亨網／經濟日報 RSS + Google Search Grounding | 重大訊息標題、營收年增率（YoY）／月增率（MoM） | 盤後與每月 1–10 日 |
| **台股休市日曆** | **TWSE 年度休市日 API** (`holidaySchedule`) + 靜態年度 JSON | 檢查當日是否有 `FMTQIK` 最新交易日資料（兼防颱風假） | 是否為台灣正常開盤交易日 | 每年更新一次 |

> **註記**：TWSE 融資融券完整統計通常於晚間 20:30 後公布，因此 **16:25 盤後總結** 主要呈現「收盤價量＋三大法人現貨＋外資期貨未平倉＋族群輪動」，而「前一日完整融資融券變化」則於 **隔日 07:20 排程（目標 07:30）盤前早報** 一併呈現，完全符合台灣官方資料發布節奏。

---

### 1.2 美股大盤、費半、AI 科技巨頭與匯率

| 資料類別 | 主要免費來源 (Primary) | 備援來源 (Fallback) | 追蹤標的清單 |
|---|---|---|---|
| **美股四大指數與 VIX** | `yfinance`（Python 免費開源套件） | **Stooq CSV** (`stooq.com/q/l/`) / Alpha Vantage 免費額度 | `^GSPC` (S&P 500), `^IXIC` (Nasdaq), `^DJI` (道瓊), `^SOX` (費半), `^VIX` |
| **AI 科技權值與台廠 ADR** | `yfinance` | Stooq / Yahoo Chart JSON | `NVDA`, `AMD`, `AVGO`, `AAPL`, `MSFT`, `META`, `AMZN`, `ARM`, `ASML`, `TSM` (台積電 ADR), `UMC` (聯電 ADR), `ASX` (日月光 ADR) |
| **美債殖利率、美元與原物料** | `yfinance` + **FRED API**（聯準會官方免費 Key） | Stooq | `^TNX` (10 年期美債殖利率), `DX-Y.NYB` (美元指數), `TWD=X` (USD/TWD), `JPY=X` (USD/JPY), `CL=F` (WTI 原油), `GC=F` (黃金) |
| **台指期夜盤／美股盤前期貨** | TAIFEX 期交所夜盤公開行情 + `yfinance` (`NQ=F`, `ES=F`) | Google Search Grounding（僅異常缺值時） | 台指期夜盤漲跌點數、那斯達克 100 期貨 (`NQ=F`) |
| **美國官方總經數據與法規** | **FRED API** + **SEC EDGAR API**（完全免費，需設標準 `User-Agent` Header） | 官方聯準會 / BLS 公告 RSS | CPI、PCE、非農就業（NFP）、聯邦基金利率、美股科技巨頭 8-K/10-Q |

---

### 1.3 財經新聞與動盪快訊（零月費多語新聞網）

採 **「官方 RSS 聚合為主、Google Search Grounding 精準查證為輔」** 的混合架構，避免依賴高價商業新聞 API：

| 來源分類 | 建議零月費 RSS / 來源 | 用途與權重 |
|---|---|---|
| **全球央行與總經官方** | Federal Reserve Press Releases RSS、U.S. BLS / Treasury 新聞、央行（CBC）公告 | **權重最高（Tier 1）**：零二手轉述誤差，直接觸發總經動盪評分 |
| **國際權威財經快訊** | CNBC Top News / Markets RSS、Yahoo Finance RSS、Investing.com / MarketWatch RSS、Google News Topic RSS（針對 `Semiconductor`, `Tariff`, `NVIDIA`, `TSMC`） | **Tier 1–2**：捕捉隔夜美股異動、關稅禁令與地緣政治突發新聞 |
| **台灣在地財經與產業** | 中央社（CNA）產經證券 RSS、鉅亨網台股／美股快訊、工商時報／經濟日報焦點 RSS、TWSE 重大訊息 | **Tier 2**：掌握台廠法說會、外資報告動態、AI 供應鏈與台股盤面焦點 |
| **動態補查層（On-Demand）** | **Google ADK 內建 Google Search Grounding** | **僅於條件觸發時啟用**：當偵測到某標的單日漲跌 > 4% 或動盪分數初篩超標但 RSS 缺少原因時，才呼叫搜尋補齊最新官方說法 |

---

## 二、確定性衍生指標計算層（Pre-Flight Calculator）

為徹底杜絕 LLM 算術錯誤，Python 管線在將資料交給 Google ADK 之前，必須先計算並寫死以下衍生指標於 `market_snapshot.json`：

1. **TSM ADR 溢折價換算（台股投資人核心指標）**：
   $$\text{ADR 折合台幣股價} = \frac{\text{TSM ADR 收盤價 (USD)} \times \text{USD/TWD 匯率}}{5}$$
   $$\text{ADR 溢折價率 (\%)} = \left(\frac{\text{ADR 折合台幣股價}}{\text{台積電 2330 前日收盤價}} - 1\right) \times 100\%$$
   （註：1 股 TSM ADR = 5 股台積電普通股）
2. **量能溫度比（Volume Ratio）**：當日成交值 / 近 20 日均量，自動標記 `爆量 (>1.35x)`、`溫和放量 (1.1–1.35x)`、`正常`、`量縮 (<0.8x)`。
3. **跨市場異常旗標（Anomaly Flags）**：
   - `SOX_MOVE_GE_3PCT`：費半單日漲跌 ≥ 3%
   - `VIX_SPIKE_GE_15PCT`：VIX 單日飆升 ≥ 15% 或絕對值 ≥ 25
   - `US10Y_JUMP_GE_10BP`：10 年期美債殖利率單日跳動 ≥ 10 bps
   - `USDJPY_MOVE_GE_1_5PCT`：日圓單日劇烈波動 ≥ 1.5%（警示日圓套利平倉風險）
   - `FOREIGN_FUTURES_NET_SHORT_WARN`：外資台指期淨空單逾 40,000 口或單日大增 ≥ 5,000 口
4. **時間戳標準化**：所有美股收盤時間與新聞發布時間統一轉換為 **台北時間 (`Asia/Taipei`, UTC+8)** 並保留原始交易日期，防止美台跨日錯置。

---

## 三、零月費管線的容錯、限流與去重設計

免費公開 API 最常見的痛點是偶發超時、速率限制（HTTP 429）與網頁結構異動，因此必須內建四項工程保護：

```mermaid
flowchart LR
    Req["資料請求"] --> CacheCheck{"15 分鐘內本地快取命中?"}
    CacheCheck -- "是" --> RetCache["直接回傳快取"]
    CacheCheck -- "否" --> Primary["呼叫 Primary API<br/>(Timeout 10s + 指數退避重試 2 次)"]
    Primary -- "成功" --> Validate["Pydantic 格式與合理性驗證<br/>(例如股價 > 0, 日期非過期)"]
    Primary -- "失敗/429" --> Fallback["自動切換 Fallback 資料源"]
    Fallback -- "成功" --> Validate
    Fallback -- "皆失敗" --> Degrade["標記 data_status='DEGRADED'<br/>回傳前日快取＋寫入 data_gaps"]
    Validate --> SaveCache["寫入 cache/ 並回傳"]
```

### 具體防呆規則
1. **禮貌限流（Polite Rate Limiting）**：
   - TWSE / TPEx / TAIFEX 官方接口請求間隔至少 `1.5–2.0 秒`，並帶合法 `User-Agent`；FinMind 免費方案限制每小時呼叫次數，因此優先使用 TWSE/TPEx 原生 OpenAPI，FinMind 僅作為備援或單一查詢。
   - 嚴格控制 `watchlist.yaml` 核心追蹤股數量在 **25–35 檔以內**（美股科技約 10–12 檔、台股核心權值與 AI 供應鏈約 15–20 檔），避免批量抓取觸發 Yahoo Finance 封鎖。
2. **新聞三層去重（Deduplication）**：
   - **URL 正規化去重**：移除 UTM 追蹤參數後比對雜湊值。
   - **標題語意指紋去重**：對近 48 小時新聞標題計算 Token Jaccard / SimHash 相似度（> 0.75 視為同一事件不同媒體轉載），僅保留權重最高（Tier 1 優先）的 1–2 篇代表來源，節省 60% 以上 LLM Input Token。
   - **跨次執行狀態去重**：透過 Git Repo 內的 `state/alerts_seen.json` 記錄已推播的動盪事件指紋與時間戳，避免重複推播同一新聞。
3. **降級透明原則（Graceful Degradation）**：
   - 任何單一資料源掛點都**不應導致整份日報崩潰**。系統會記錄 `data_gaps`（例如：「今日 TAIFEX 期貨籌碼接口逾時，外資期貨未平倉欄位暫標示為 N/A」），並強制呈現於報告最上方的「資料健康狀態列」，絕不允許 LLM 用猜測數字填補空缺。
