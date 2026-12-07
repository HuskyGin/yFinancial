# 06｜GitHub Actions 部署架構、成本精算與分期實作藍圖

本文件規劃如何在 **GitHub Actions 免費排程環境** 下穩定執行 Google ADK 多 Agent 團隊，包含排程防呆、夏／冬令時差解法、免費額度與 Gemini Token 成本精算，以及四階段敏捷實作路線圖。

---

## 一、GitHub Actions 排程與維運架構

### 1.1 三組 Workflow 排程設計（UTC 換算與 Cron Jitter 處理）

GitHub Actions 的 `schedule.cron` 僅接受 **UTC 時間**，且在整點（`:00`）常有 5–20 分鐘排隊延遲（Cron Jitter）。因此設計策略如下：

1. **避開整點尖峰**：排程刻意設於非整點分鐘（例如 `:17`、`:22`），降低延遲機率。
2. **雙重觸發與冪等保護（Idempotency）**：每個 Workflow 皆支援 `workflow_dispatch` 手動觸發，並在 Python 入口處檢查 `reports/YYYY/MM/YYYY-MM-DD-{mode}.md` 是否已存在（除非傳入 `--force`），防止重複執行重複推播。
3. **美股夏令／冬令時差相容**：
   - 美股收盤於台北時間 **04:00（夏令，3–11 月）** 或 **05:00（冬令，11–3 月）**。
   - 將台股盤前早報排程統一固定於 **台北時間 07:20（UTC 23:20，前一日 UTC 週日～週四）**，無論美股夏令或冬令，皆在美股收盤與台指期夜盤收盤（05:00 TST）之後超過 2 小時，確保 Yahoo Finance 與 TAIFEX 夜盤資料皆已完全結算。

| Workflow 檔案 | 台北時間 (TST) | GitHub Cron (UTC) | 觸發條件與執行說明 |
|---|---|---|---|
| `premarket.yml` | 週一～週五 07:20 | `20 23 * * 0-4` | 產生盤前早報、Commit 至 Repo、推播 Discord / Telegram |
| `postmarket.yml` | 週一～週五 16:25 | `25 8 * * 1-5` | 待 TWSE/TAIFEX 16:00 籌碼全數更新後執行盤後總結 |
| `sentinel.yml` | 週一～週五重點時段每小時 1 次（如 09:15–13:15 台股盤中、20:15–03:15 美股數據與開盤時段） | `15 1-5,12-19 * * 1-5` | 先跑 15 秒零 Token Python 初篩；無異常即結束，有異常才喚醒 ADK |

> **為什麼哨兵不在週末或深夜無行情時段空轉？**  
> 在免費方案下，將哨兵巡檢集中在 **台股盤中（09:00–13:30）** 與 **美國重磅數據／美股交易時段（20:00–04:00）**，既可覆蓋 95% 以上的實質市場動盪，又能將 GitHub Actions 執行分鐘數大幅壓低，完全不爆免費額度。

---

### 1.2 GitHub Actions Workflow 藍圖（概念結構）

```yaml
name: Premarket AI Financial Report

on:
  schedule:
    - cron: "20 23 * * 0-4" # 07:20 Asia/Taipei (Mon-Fri)
  workflow_dispatch:
    inputs:
      force:
        description: "Force regenerate even if today's report exists"
        type: boolean
        default: false

permissions:
  contents: write # 僅允許提交報告與狀態檔至本儲存庫

concurrency:
  group: financial-report-writer
  cancel-in-progress: false # 避免 premarket / sentinel 同時 git push 衝突

jobs:
  run-premarket:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: "pip"
      - run: pip install -r requirements.txt
      - name: Run Google ADK Premarket Pipeline
        env:
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          FRED_API_KEY: ${{ secrets.FRED_API_KEY }}
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
        run: python -m src.main --mode premarket
      - name: Commit Reports & State
        run: |
          git config user.name "financial-ai-bot"
          git config user.email "bot@users.noreply.github.com"
          git add reports/ state/
          git diff --staged --quiet || git commit -m "chore(report): add premarket report $(TZ=Asia/Taipei date +%Y-%m-%d)"
          git pull --rebase && git push
```

> **關鍵工程細節**：
> - `concurrency: { group: financial-report-writer, cancel-in-progress: false }` 確保兩個排程不會同時 `git push` 導致衝突。
> - `timeout-minutes: 10` 防止外部免費 API 卡死燒光免費分鐘數。
> - 所有金鑰統一存放於 GitHub Repository Secrets，嚴禁硬編碼或寫入 Markdown 報告。

---

## 二、免費額度與每月營運成本精算

### 2.1 GitHub Actions 每月執行分鐘數估算（以每月 22 個交易日計）

| 任務 | 每月次數 | 單次平均耗時 | 每月總分鐘數 |
|---|---:|---:|---:|
| 盤前早報 (`premarket.yml`) | 22 次 | ~3.0 分鐘（含 A8 策略試算） | ~66 分鐘 |
| 盤後總結 (`postmarket.yml`) | 22 次 | ~3.0 分鐘（含 A8 策略試算） | ~66 分鐘 |
| 動盪哨兵 (`sentinel.yml`，每天 13 次) | ~286 次 | ~0.6 分鐘（90% 於 Python 層結束） | ~172 分鐘 |
| 每週紙上績效追蹤 (`weekly_eval.yml`) | 4 次 | ~1.5 分鐘（純 Python 歷史價計算） | ~6 分鐘 |
| **合計** | **~334 次** | — | **~310 分鐘 / 月** |

- **GitHub 免費方案額度**：Private Repo 每月 **2,000 分鐘**（Public Repo 無上限）。
- **結論**：本系統僅消耗約 **15.5%** 的免費額度，餘裕超過 84%，可完全零伺服器費用運行。

---

### 2.2 Gemini API Token 用量與成本預估（搭配分層模型策略）

| 管線與角色 | 模型選型 | 單次估計 Input / Output Tokens | 每月呼叫次數 | 成本控制說明 |
|---|---|---|---:|---|
| A1–A4 平行分析師（早／盤後） | `gemini-2.5-flash` | ~8K in / ~1.5K out × 4 | 44 次 | 先經 Python 去重與數值計算，精簡輸入 |
| A5 首席策略合成官（早／盤後） | `gemini-2.5-pro` | ~12K in / ~2.5K out | 44 次 | 僅接收結構化 JSON，不吃原始長新聞 |
| **A8 預算與策略規劃師（早／盤後）** | `gemini-2.5-pro` | ~10K in / ~2.5K out | 44 次 | 股數與手續費由 Python 試算器完成，不浪費推論 Token |
| A6 事實與預算稽核官（平均 1.2 輪） | `gemini-2.5-flash` | ~12K in / ~0.9K out | ~53 次 | 9 組預算與違禁工具由 Python 零 Token 核對 |
| 哨兵快篩（估計 10% 過 Python 漏斗） | `gemini-2.5-flash` | ~5K in / ~0.8K out | ~30 次 | 90% 平靜時段完全 0 Token |
| 哨兵 L3/L4 深度評估（估計每月 3–6 次） | `gemini-2.5-pro` | ~10K in / ~1.5K out | ~5 次 | 僅重大事件升級 Pro |
| 每週紙上績效追蹤 (`weekly_eval.yml`) | 純 Python（0 Token） | 0 | 4 次 | 確定性計算勝率、報酬率與最大回撤 |

- **費用預估**：
  - 若使用 **Google AI Studio Free Tier**（在每日請求次數與 RPM 限制內）：**US\$0 / 月**（注意免費版資料政策與限速，建議加上請求間隔退避）。
  - 若使用 **Pay-as-you-go 付費層（無隱私訓練疑慮、高配額穩定度）**：加入 A8 後，每月整體 Gemini API 費用預估約落在 **US\$2.5 – US\$6.5 / 月**（依實際 Google Search Grounding 觸發次數微調）。
- **資料源與推播費用**：TWSE / TPEx / TAIFEX / MOPS / yfinance / FRED / RSS / Discord Webhook / Telegram Bot 全數為 **US\$0 / 月**。

---

## 三、四階段敏捷實作藍圖與驗收標準（Implementation Roadmap）

建議將後續實作拆分為 4 個可獨立交付的里程碑，避免一次開發過大而難以除錯：

```mermaid
flowchart LR
    P1["Phase 1 (第 1 週)<br/>MVP 盤前早報管線<br/>抓數 + ADK + Markdown + 推播"]
    P2["Phase 2 (第 2 週)<br/>台股盤後籌碼與 A8 策略規劃<br/>TWSE/TAIFEX + 3萬/20萬/100萬試算"]
    P3["Phase 3 (第 3 週)<br/>動盪哨兵與 A6 雙重稽核<br/>TSI 分級 + 數值/預算硬核對"]
    P4["Phase 4 (第 4 週)<br/>紙上績效追蹤與自進化<br/>weekly_eval.yml + 容錯壓測"]

    P1 --> P2 --> P3 --> P4
```

### Phase 1：MVP 盤前早報閉環（核心價值驗證）
- **實作項目**：
  1. 建立 `config/watchlist.yaml`（美股科技 10 檔 + 台股 AI 核心 15 檔 + 核心 ETF）、`budget_tiers.yaml` 與 `rss_sources.yaml`。
  2. 完成美股／匯率／VIX（`yfinance` + FRED）與 TSM ADR 溢折價確定性計算模組。
  3. 實作 Google ADK `premarket_pipeline`（先上 A1 + A5 + A7）並串接 Discord / Telegram Webhook。
  4. 上線 `.github/workflows/premarket.yml` 並完成連續 3 個交易日自動排程驗證。
- **驗收標準（Definition of Done）**：
  - 台北時間 07:35 前於通訊軟體準時收到盤前摘要，且 Repo 自動產生正確 Markdown 檔。
  - 所有快照數值與 Yahoo Finance / TAIFEX 官方收盤完全一致。

### Phase 2：台股盤後籌碼與 A8 預算內策略模組
- **實作項目**：
  1. 串接 TWSE / TPEx / TAIFEX / MOPS 零月費 OpenAPI 與 FinMind 備援層，加入 A2（籌碼）與 A3（AI 供應鏈）組成 `ParallelAgent`。
  2. 完成 Python 確定性試算器 `budget_calculator.py`（支援台股零股／整張與 0.1425% 手續費）與 **A8 預算與策略規劃師**（產出 3 套策略 × 3 萬／20 萬／100 萬）。
  3. 升級 A7 為「雙段防截斷推播」，上線 `postmarket.yml` 並於盤前／盤後同步輸出三級距配置表。
- **驗收標準**：
  - 07:35 與 16:35 前皆可準時收到雙段推播卡片（盤勢摘要＋三級距精簡配置），無任何字元截斷。
  - 3 套方案 × 3 個級距（共 9 組）買進總金額＋手續費 100% 不超支，且無任何違禁工具。

### Phase 3：市場動盪哨兵（TSI）與 A6 反幻覺＋預算硬稽核
- **實作項目**：
  1. 實作 Python 零 Token 初篩漏斗、事件指紋與 `state/alerts_seen.json` 4 小時冷卻機制。
  2. 上線 A4（動盪哨兵，具條件式 Google Search Grounding）與 `sentinel.yml`。
  3. 在主報告與警訊管線中全面導入 ADK `LoopAgent`（A6 數值比對 ＋ 9 組預算零超支 ＋ 違禁工具黑名單 ＋ 合規語氣查核）。
- **驗收標準**：
  - 模擬餵入 10 組歷史重大事件與 10 組標題黨假警報：重大事件皆達 L3/L4 並推播，標題黨皆被擋在 L2 以下。
  - 刻意竄改 1 個漲跌幅、超支 1 元預算或塞入「融資／權證」，A6 必須 100% 攔截並打回修正。

### Phase 4：每週紙上績效追蹤（Paper Tracking）與自進化壓測
- **實作項目**：
  1. 啟用 `state/paper_ledger.json` 每日自動登錄策略，並上線每週六排程 `.github/workflows/weekly_eval.yml`。
  2. 自動以真實 TWSE 後續 1 日／5 日 OHLC 計算各策略風格模擬勝率、含稅費報酬與最大回撤，回寫 `state/paper_eval_summary.json` 供 A8 下週校準權重。
  3. 針對各免費 API 模擬斷線／HTTP 429，驗證 Fallback 與「降級透明揭露」正常運作。
- **驗收標準**：
  - 連續 4 週無未處理之排程失敗；單月 GitHub Actions 分鐘數 < 500 分鐘；A6 一次通過率 ≥ 95%；每週六準時產出 `reports/weekly-eval/` 回測報告。

---

## 四、下一步行動建議

全部 8 份規劃文件皆已歸檔於 `/home/antigravity/financial/`。當你審閱完成並確認無需調整後，可依下列順序展開實作：
1. 確認預設三個預算級距（3 萬／20 萬／100 萬）與核心追蹤股／ETF 清單（填入未來的 `config/watchlist.yaml` 與 `config/budget_tiers.yaml`）。
2. 備妥免費憑證：`GEMINI_API_KEY`（Google AI Studio）、`FRED_API_KEY`（免費申請）與 Discord Webhook URL 或 Telegram Bot Token。
3. 啟動 **Phase 1 MVP 實作**，先讓每日 07:30 的盤前早報在 GitHub Actions 穩定跑起來，再依序加上 A8 預算策略模組、動盪哨兵與紙上績效追蹤。
