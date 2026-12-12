# yFinancial 第一次雙工試跑審查報告（供 Muse 評審）

- **產出日期**：2026-12-12（Asia/Taipei）
- **基線倉庫**：`HuskyGin/yFinancial`（`main` 基線 commit：`53ee1fd6e5eb42d4893e39df5b362a9f33a8ad25`，未修改、未 push、未 merge）
- **安全合規聲明**：兩份審查全程未讀取、未修改、未輸出任何 `.env`／secret／API Key／Webhook／Token 實際值，僅核對名稱引用與行為邏輯。

---

## 0. Worktree 與分支隔離總覽

| 角色 | Worktree 路徑 | 分支名 | `HEAD` Commit | 相對 `main` / `origin/main` | 狀態 |
|---|---|---|---|---|---|
| `main`（保護） | `D:/AI/yFinancial` | `main` | `53ee1fd` | — | 未修改、未 push、未 merge |
| **agy（規則固化＋任務 B）** | `C:/Users/qq/orca/workspaces/yFinancial/featherstar` | `HuskyGin/featherstar` | `435f925` | 落後 `0` / 超前 `1` | `codex-collaboration.md` 已提交並 push 至 `origin/HuskyGin/featherstar`（無 force push）；本審查報告檔為未追蹤匯出檔 |
| **Codex（任務 A）** | `C:/Users/qq/orca/workspaces/yFinancial/codex-premarket-review` | `HuskyGin/codex-premarket-review` | `53ee1fd` | 落後 `0` / 超前 `0` | 獨立 `new-child` worktree，嚴格只讀、零檔案修改、零新增 commit |

---

## 一、任務 A（Codex 獨立只讀審查）：盤前 Workflow 與 Fallback 邏輯

### 1.1 標準任務回報欄位
- **分支名**：`HuskyGin/codex-premarket-review`
- **Worktree 路徑**：`C:/Users/qq/orca/workspaces/yFinancial/codex-premarket-review`
- **Commit**：`53ee1fd6e5eb42d4893e39df5b362a9f33a8ad25`（無新增 commit）
- **改了哪些檔案**：無任何 repo 檔案修改（結束前 `git status --short --untracked-files=all` 為空，`git diff --check HEAD` 通過）
- **跑了哪些測試與結果**：
  - **已實測**：
    - 雙 Workflow YAML 解析與盤前 CLI 旗標對照檢查。
    - 於既有 Python 3.11 環境離線執行全套 `pytest`（停用 dotenv、外部連線與 repo 寫入）：**54 passed, 22 warnings**。
    - 記憶體故障注入實測：三個休市日誤判（`2026-02-12`、`2026-02-13`、`2027-01-01`）、`10:30` 仍執行盤前、舊 SOX 仍 `HEALTHY`、8 個 RSS 同時失效只回空清單、行情全缺仍輸出 `L0 / TSI 12`、`429/503` 與 `500/502/504` 重試分類差異、縮短時限下真實 Daily ADK 執行路徑取消 4 次 stalled iterator、推播錯誤出碼仍為 `0`、兩路推播皆未設定時無錯誤。
  - **未驗證**：GitHub Actions 雲端 runner 實際排程與跨工作流佇列、Python 3.12 冷啟動耗時、分支保護下的 Git 寫回、真實線上模型與 Discord／Telegram 渠道交付。
- **未完成事項**：上述雲端／真實渠道驗證項目，及下列審查發現之修復工作（本次任務嚴格只讀）。

### 1.2 核心結論
最優先處理的三類系統性風險為：**缺關鍵行情仍顯示「平靜」並出報／推播**、**休市或已開盤仍發盤前報**、以及**先推播後 Git Push 導致報告連結與交付狀態失去一致性**。

### 1.3 分級風險與建議清單

#### Critical（0 項）
- 審查範圍內未發現達此等級的問題。

#### High（5 項）

1. **關鍵行情失效仍可發「平靜」報告／推播**
   - **證據位置**：`src/collectors/market_data.py:269-311,340-356`、`src/calculators/market_metrics.py:54-126`、`src/agents/daily_team.py:475-490,626-632`、`src/publishers/webhooks.py:173-199,231-250`
   - **風險描述**：指標缺值未計入異常，行情全缺實測仍產出 `L0 / TSI 12`；Markdown 有缺口提示但 Discord／Telegram 短訊沒有資料品質狀態；舊 Yahoo bar 或缺 previous close 也可能跳過補源。
   - **改進建議**：定義必要指標、覆蓋率完整性與最後交易日新鮮度檢查；遇關鍵缺口標記為「不可評估」，停止方向性推論與定額試算，並讓 Markdown／Discord／Telegram 三種輸出都帶上資料日期與缺口揭露。

2. **休市與過時排程仍出盤前報**
   - **證據位置**：`.github/workflows/premarket.yml:4-6,68-72`、`src/main.py:85-134`、`src/calculators/market_metrics.py:131-136`、`config/thresholds.yaml:46-62`、`src/collectors/market_data.py:232-238`
   - **風險描述**：cron 正確為台北週一至週五 `07:20` 且已有週末判斷，但 `2026-02-12`、`2026-02-13` 與 `2027-01-01` 實測被當成交易日（也會連帶影響前一交易日計算），且 `10:30` 已開盤仍走盤前路徑；GitHub cron 可能延遲、丟棄或排到跨日。
   - **改進建議**：導入證交所按年交易日曆及臨時休市更新機制（未知年份停送並告警）；固定排程交易日，執行與發布前都核對盤前截止時限，並增設獨立缺報監控與帶 `--date` 的手動補跑機制。

3. **10 分鐘 Workflow Timeout 可能先殺掉降級產出**
   - **證據位置**：`.github/workflows/premarket.yml:32-44`、`src/main.py:41-49,154-227,240-260`、`src/agents/daily_team.py:62-63,708-729,758-817`、`src/collectors/market_data.py:115-134,285-300`、`src/collectors/news_rss.py:149-164`、`src/publishers/webhooks.py:282-312,345-363`
   - **風險描述**：正式盤前走 Daily ADK（設定 Flash／Pro 並行研究，接著以 `3.5-flash/3.5-flash`、`3.1-flash-lite/3.5-flash-lite`、`3.6-flash/3.1-flash-lite` 串行補跑，3 次重試保留 checkpoint）；4 次 `120s` 串流時限加 `2/4/6s` backoff 名義上已達 `492s`，僅剩 `108s` 給依賴安裝、多個串行網路採集、輸出、推播與 Git，且 `120s` 未包住整個 attempt。
   - **改進建議**：設定整條 pipeline 的總 deadline 與各資料源／各模型剩餘預算，預留足夠時間給規則降級寫檔、Git 歸檔與推播，並壓測到時仍能完整落地規則報告。

4. **先推播後 Git Push，報告連結與交付狀態分叉**
   - **證據位置**：`src/main.py:93-115,215-224,240-268,327-330`、`src/publishers/webhooks.py:327-330,345-367`、`.github/workflows/premarket.yml:34-35,74-85`、`.github/workflows/postmarket.yml:91-102`
   - **風險描述**：Git push 遇外部更新、rebase 衝突或分支保護失敗時，推播已先發出不存在或舊報告的連結；手動在非 `main` ref 執行時，連結仍硬指向 `main`；報告已入庫但單一渠道失敗時，再開新 run 會因同日檔案存在被冪等檢查擋住無法補送；GitHub Re-run（使用原 ref/SHA）、`--force` 或降級版成功升級時則可能重複發送。
   - **改進建議**：先把報告原子寫檔並確認目的 ref／SHA 已歸檔，再送出綁定 commit SHA 的連結；以「日期／模式／版本／渠道／訊息」粒度保存投遞狀態，對已接收但回應遺失採保守重試；從最新目標 ref 生成，遇競爭更新有限次重新核對，避免覆蓋同日結果。

5. **RSS 部分或全部失敗失去健康狀態與時間邊界**
   - **證據位置**：`src/collectors/news_rss.py:133-164,173-207`、`src/main.py:164-176`、`src/publishers/markdown_renderer.py:29-35,249-265`
   - **風險描述**：per-feed catch 只寫 log，8 路全失效實測回傳空 list；上層只在整個 collector 拋錯時才標記降級，導致行情健康時報告仍顯示「全部來源正常」；手動指定歷史 `--date` 時，RSS 仍以當下時間做 lookback，可能混入未來新聞。
   - **改進建議**：回傳各來源健康狀態與最後成功時間，明確區分「真的無新聞」與「抓取失敗未取得」，依報告截止時間過濾新聞，並在 Markdown／Discord／Telegram 同步揭露。

#### Medium（5 項）

1. **後端與重試分類不足**（`src/config_loader.py:63-87`、`src/agents/premarket_team.py:112-118`、`src/agents/daily_team.py:711-717,758-817`、`.github/workflows/premarket.yml:46-65`）
   - Vertex 優先，Gemini／Google 同時存在也只選單一後端，換模型組仍共享同後端配額；字串匹配涵蓋 `429/503/404` 與 `TimeoutError`，但一般 `500/502/504` 不重試且忽略 `Retry-After`；事件只取 `error_code`；金鑰存在性檢查不代表可用，且模型覆寫 env 未從 Actions `vars` 載入。
   - **建議**：改用結構化錯誤分類與有時限退避，獨立記錄後端錯誤；若雙後端皆備則定義受控切換並驗證模型可用性。

2. **推播缺可操作的失敗訊號**（`src/publishers/webhooks.py:282-314,339-367`、`src/main.py:327-330`、`.github/workflows/premarket.yml:46-85`）
   - 缺 Discord／Telegram 設定靜默跳過；已配置但失敗只寫 log warning 且 exit code 為 `0`；Telegram 第二則失敗時無法辨識第一則已送出；`4xx` 與暫時故障一概重試。
   - **建議**：明確區分 `skipped / partial / failed`，依必要渠道與 HTTP 狀態決定 CI annotation、exit code 與補送策略，監控寫回與 timeout 類整體失敗。

3. **排程並行保護與寫入權限範圍過寬**（`.github/workflows/premarket.yml:22-44,79-84`、`.github/workflows/postmarket.yml:30-50,96-101`、`src/collectors/tw_market_data.py:318-350`）
   - 共用 `concurrency` group 雖可序列化盤前與盤後，但 GitHub Actions 僅保留 1 個 pending，重疊觸發時 pending 可能被替換，也無法序列化外部寫入；盤前 `git add state/` 而盤後只 `git add state/tw_chips_history.json`；`contents: write` 與 checkout 預設憑證暴露在安裝、運算與 `dry_run` 步驟。
   - **建議**：拆分為只讀產生 job（`contents: read` 且 `persist-credentials: false`）與最終 writer job（`contents: write`），收斂暫存檔案範圍並監控 pending 遺失與外部更新。

4. **部分規則降級只在 Markdown 策略附註**（`src/agents/daily_team.py:615-662,798-816`、`src/calculators/budget_calculator.py:30-55,76-85,234-244`、`src/publishers/markdown_renderer.py:401`、`src/publishers/webhooks.py:173-209,265-278`）
   - A8 規則備援雖保留合法研究結果且具白名單／文案驗證，但 A1–A5 自由文仍主要靠 prompt／schema，A8 規則試算與替代劇本欠缺一致輸出狀態，且過期正數收盤價仍可供試算。
   - **建議**：各段標註來源與降級旗標並同步帶入推播；發布前驗證來源、敘事數字與研究語氣，限制試算僅使用符合時效的報價。

5. **執行環境重現性不足**（`.github/workflows/premarket.yml:29-44`、`requirements.txt:1-10`）
   - Python `3.12` 未鎖 patch、`ubuntu-latest`、Actions 僅鎖 major tag、開放式依賴版本與 pip 快取無法保證可重現；ADK／GenAI 套件變動可能令降級鏈本身失效。
   - **建議**：鎖定 Actions commit SHA、受控 runner／Python 版本與含雜湊的完整依賴鎖，搭配定期更新與 smoke test。

#### Low（2 項）

1. **手動操作介面不對稱**（`.github/workflows/premarket.yml:7-20,67-72`、`.github/workflows/postmarket.yml:7-28,75-92`、`scripts/run_premarket.ps1:1-11,21-26`、`scripts/run_premarket.bat:8`、`src/main.py:271-310`）
   - `premarket.yml` 缺 CLI 已支援的 `date`／`mock`／`budget`，且未如 `postmarket.yml` 使用 Bash 陣列傳參；`run_premarket.bat` 硬寫 `-Force -IgnoreHoliday`。
   - **建議**：統一陣列參數與安全預設，補齊日期與離線模式，驗證不推播／不寫回的手動路徑。

2. **關鍵邊界測試不足**（`tests/test_fallback_no_key.py:44,82,146,165,203,225,249`、`tests/test_pipeline_e2e.py:284,356,417,472`、`tests/test_tw_collectors.py:145,176`）
   - `503` 專測仍走舊團隊，Daily timeout 測試僅模擬拋錯。
   - **建議**：補齊正式 CLI 總時限、`429/401/500/502/504`、雙後端選擇、RSS 全掛、跨年休市、過期／缺失必要報價、投遞部分失敗、Git 寫回失敗與重跑測試。

### 1.4 Codex Top 5 優先行動
1. 建立關鍵行情覆蓋率、新鮮度與「不可評估」門檻，Markdown／Discord／Telegram 共用。
2. 導入 TWSE 年度交易日曆與盤前截止時間守住開盤前發送，補上獨立缺報監控。
3. 建立總執行時間預算，先保證規則產出與歸檔，再消耗模型重試預算。
4. 改為先歸檔再推播，連結綁定 commit SHA，按渠道與訊息粒度保留可補送狀態。
5. 讓 RSS、模型後端、A8 與推播各自回傳可辨識的降級／失敗狀態，納入 CI 告警與回歸測試。

### 1.5 官方參考來源（Codex 附註）
- TWSE 2026 春節市場暫停交易：<https://eshop.twse.com.tw/zh/news/detail/8a82e9e69c3aecea019c513b97850026>
- TWSE 2027 市場開休市日期：<https://www.twse.com.tw/holidaySchedule/holidaySchedule?response=html>
- TWSE 交易時段：<https://www.twse.com.tw/en/products/system/trading.html>
- GitHub 排程延遲：<https://docs.github.com/en/actions/how-tos/troubleshoot-workflows>
- GitHub `concurrency`：<https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#concurrency>
- GitHub Re-run：<https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs>
- Checkout v4 設定：<https://raw.githubusercontent.com/actions/checkout/v4/action.yml>

---

## 二、任務 B（agy 只讀盤點）：README／文件與現行程式一致性審查

### 2.1 標準任務回報欄位
- **分支名**：`HuskyGin/featherstar`
- **Worktree 路徑**：`C:/Users/qq/orca/workspaces/yFinancial/featherstar`
- **Commit**：`435f925ef18210ea20bbc5e9f36467b8ba9c2891`（僅固化規則提交）
- **改了哪些檔案**：已提交並推送 `codex-collaboration.md`；任務 B 本身嚴格只讀，未修改任何程式碼或既有文件（事後應使用者要求新增本彙整報告檔 `reviews/2026-12-12-muse-review-report.md`，尚未 commit）
- **跑了哪些測試與結果**：
  - **已實測**：`D:\AI\yFinancial\.venv\Scripts\python.exe -m pytest -q` → **54 passed, 22 warnings in 3.90s**；人工比對 `README.md`、`01`–`08` 規格文件、`.env.example`、`setup-yFinancial.ps1`、`.github/workflows/{premarket,postmarket}.yml`、`scripts/*`、`src/{config_loader,main}.py`、`src/agents/{daily_team,premarket_team}.py`。
  - **未驗證**：未實際觸發線上 GitHub Actions、未讀取 `.env` 實際值、未呼叫真實 Gemini／Webhook API。
- **未完成事項**：下列所有文件與程式不一致項均僅盤點回報，尚未修訂，待 Muse 評審與使用者決議後再安排實作。

### 2.2 不一致清查詳表

#### 維度 1：盤前＋盤後 Workflow 排程、參數與實作範圍

| 嚴重度 | 項目 | 文件記載（含行號） | 現行程式／Workflow 實況（含行號） | 影響／建議方向 |
|---|---|---|---|---|
| **High** | **盤後排程時間落差 65–70 分鐘** | `README.md:20,32`、`01-adk-team-architecture.md:30`、`05-report-and-alert-templates.md:12` 寫 **16:30 TST**；`06-deployment-roadmap-and-budget.md:22` 寫 **16:25 TST**（cron `25 8 * * 1-5`，說明「待 TWSE/TAIFEX 16:00 籌碼全數更新後執行」） | `.github/workflows/postmarket.yml:5-6` 設為 **15:20 TST**（cron `20 7 * * 1-5`） | 實況早於 16:00 籌碼全數公布時間，需裁決要改 cron 到 16:25/16:30 還是改文件說明（例如分批收盤 vs 完整籌碼） |
| **Low** | **盤前排程時間文件內部不一致** | `README.md:20,31`、`01-adk-team-architecture.md:29`、`05-report-and-alert-templates.md:11` 寫 **07:30 TST** | `.github/workflows/premarket.yml:5-6`、`06-deployment-roadmap-and-budget.md:21,37`、`08-windows-local-deployment.md:39` 為 **07:20 TST**（cron `20 23 * * 0-4`） | 統一文件口徑為「排程 07:20 TST 觸發、目標 07:30–07:35 TST 前送達」 |
| **Medium** | **規劃 4 支 Workflow，實際僅 2 支** | `README.md:33-34`、`01-adk-team-architecture.md:153`、`06-deployment-roadmap-and-budget.md:23,95-96,159,167` 列 `premarket.yml`、`postmarket.yml`、`sentinel.yml`、`weekly_eval.yml` | `.github/workflows/` 僅有 `premarket.yml` 與 `postmarket.yml`；`src/main.py:277` `--mode` 僅支援 `premarket`/`postmarket` | 在 `README.md` 與 `01`/`06` 明確標示「已上線（Phase 1–2）」與「規劃中（Phase 3–4）」 |
| **Medium** | **盤前／盤後 inputs 與本機腳本文件不同步** | `06-deployment-roadmap-and-budget.md:38-43` 藍圖僅有 `force`；`08-windows-local-deployment.md:29-34,52` 與 `setup-yFinancial.ps1:1431-1435` 僅記載盤前腳本與 `Premarket AI Financial Report` | `premarket.yml:7-20` 有 `force/dry_run/ignore_holiday` 但缺 `mock/budget`（`postmarket.yml:7-28` 有）；`scripts/run_postmarket.ps1` 與 `.bat` 已存在但 `08` 未記載；`scripts/run_premarket.ps1:1-7` 缺 `-Budget` | 補齊 `08` 文件與盤前／盤後參數對稱性 |
| **Low** | **Git 提交 `state/` 範圍不一致** | `06-deployment-roadmap-and-budget.md:75` 寫 `git add reports/ state/` | `premarket.yml:79-80` 提交整個 `state/`；`postmarket.yml:96-97` 僅提交 `state/tw_chips_history.json` | 統一兩支 workflow 僅提交明確白名單檔案 |

#### 維度 2：預設模型、Fallback 鏈與 Agent 實作

| 嚴重度 | 項目 | 文件記載（含行號） | 現行程式實況（含行號） | 影響／建議方向 |
|---|---|---|---|---|
| **High** | **預設模型世代與分層全面脫節** | `README.md:92-99,129`、`01:15-17,53-90`、`02:42-240`、`04:34,75`、`06:108-113`、`07:56` 全數標示 **`gemini-2.5-flash` / `gemini-2.5-pro` / `gemini-2.5-flash-lite`** | `src/config_loader.py:86-87` 與 `.env.example:9-10` 預設：`GEMINI_FLASH_MODEL=gemini-3.5-flash-lite`（A1/A2/A3）、`GEMINI_PRO_MODEL=gemini-3.6-flash`（A5/A8；欄位名為 `pro_model`，預設實為 Flash） | 文件與月度 Token 成本表已失效；需同步更新文件並釐清 `pro_model` 命名與實配模型 |
| **Medium** | **兩支 Team 檔案的 Fallback 鏈未載明且互異** | 文件未列出實際模型 fallback 順序 | `src/agents/daily_team.py:760-765`（主線）：`(flash, pro)` → `(3.5-flash, 3.5-flash)` → `(3.1-flash-lite, 3.5-flash-lite)` → `(3.6-flash, 3.1-flash-lite)`；舊 `src/agents/premarket_team.py:202-207`：`(flash, pro)` → `(3.5-flash, pro)` → `(3.1-flash-lite, 3.5-flash)` → `(3.6-flash, 3.6-flash)` | 確認是否收斂／廢棄舊 `premarket_team.py` 執行路徑，並將正式 fallback 鏈寫入規格書 |
| **Medium** | **Agent 管線組成與命名差異** | `README.md:85-100`、`01:29-30` 記載 A0–A8 共 9 角色（盤前 `[A1,A3,A4]`、盤後 `[A2,A3,A4]`、含 A6 `LoopAgent`），A2 名 `TWMarketChipsAnalyst`、A3 名 `AISupplyChainResearcher` | `src/agents/daily_team.py:248-291` 盤前與盤後統一跑 `ParallelAgent([A1, A2, A3]) → A5 → A8`；A4 與 A6 `LoopAgent` 尚未實作；程式命名為 `TWChipsAnalyst`、`AISupplyChainAnalyst` | 更新 `README.md` 與 `01`/`02` 標明現行實作拓撲與命名 |

#### 維度 3：Secret 與環境變數名稱／金鑰路由（僅列名稱，無任何值）

| 嚴重度 | 項目 | 文件／腳本記載（含行號） | 現行程式／Workflow 實況（含行號） | 影響／建議方向 |
|---|---|---|---|---|
| **High** | **`AQ.` 金鑰路由規則直接衝突** | `08-windows-local-deployment.md:18,48-49` 與 `setup-yFinancial.ps1:1394-1399` 一律把 `AQ.` 開頭金鑰當作 Vertex AI Express 寫入 **`VERTEX_API_KEY`**，僅 `AIza` 寫入 `GEMINI_API_KEY` | `src/config_loader.py:63-77`、`.env.example:1-6`、`src/main.py:185-186` 明確說明：Google AI Studio 新版金鑰也以 `AQ.` 開頭，應填入 **`GEMINI_API_KEY`**；僅確定使用 Vertex AI 時才填 `VERTEX_API_KEY`（會強制開啟 `GOOGLE_GENAI_USE_VERTEXAI=TRUE`） | **高踩坑風險**：照 `08` 文件或 `setup-yFinancial.ps1` 設定新版 AI Studio `AQ.` key 會誤切 Vertex AI 導致驗證失敗；須修正 `08` 文件與安裝腳本判斷邏輯 |
| **Medium** | **GitHub Secrets 清單分散且不完整** | `06-deployment-roadmap-and-budget.md:65-69,179` 漏列 `VERTEX_API_KEY`、`GOOGLE_API_KEY`、`GITHUB_REPO_URL`；`08-windows-local-deployment.md:47-50` 漏列 `FRED_API_KEY`、`GOOGLE_API_KEY` | `premarket.yml:58-66` 與 `postmarket.yml:66-74` 實際引用 7 個 secrets：`GEMINI_API_KEY`、`GOOGLE_API_KEY`、`VERTEX_API_KEY`、`FRED_API_KEY`、`DISCORD_WEBHOOK_URL`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`（另自動注入 `GITHUB_REPO_URL`） | 建立單一權威 Secrets／環境變數對照表，各文件統一引用 |
| **Low** | **`.env.example` 與舊報錯漏列備援環境變數** | `.env.example:1-26` 未註明 `GOOGLE_API_KEY` 備援與 `GOOGLE_GENAI_USE_VERTEXAI` 手動開關；`src/agents/premarket_team.py:199` 缺 key 報錯僅提 `GEMINI_API_KEY` | `src/config_loader.py:63-77` 讀取優先序為 `VERTEX_API_KEY` → `GEMINI_API_KEY` → `GOOGLE_API_KEY`，另讀 `GOOGLE_GENAI_USE_VERTEXAI`、`HTTP_TRUST_ENV`、`GEMINI_FLASH_MODEL`、`GEMINI_PRO_MODEL` | 補齊 `.env.example` 註解與一致的錯誤提示 |

#### 維度 4：其他文件與專案現況落差

- **專案路徑過時**：`README.md:15,105` 與 `06-deployment-roadmap-and-budget.md:177` 仍寫 `/home/antigravity/financial`，與 Windows 實作路徑 `D:\AI\yFinancial` 及 GitHub 倉庫 `HuskyGin/yFinancial` 不符。
- **文件導覽遺漏**：`README.md:103-121` 僅列 `01`–`07`，漏列 `08-windows-local-deployment.md`（以及新加入的 `codex-collaboration.md`）。
- **目錄結構落差**：`01-adk-team-architecture.md:148-151` 記載之 `src/guardrails/`、`src/evaluation/`、`state/alerts_seen.json`、`state/paper_ledger.json`、`state/paper_eval_summary.json` 皆尚未存在；實際 `state/` 僅有 `state/tw_chips_history.json`。

---

## 三、建議提請 Muse 評審裁決的關鍵問題（Decision Checklist）

1. **P0 排程與交易日曆**：
   - `postmarket.yml` 應調整回 **16:25 TST**（待 16:00 籌碼齊備）還是維持 **15:20 TST** 並改文件？
   - 台灣交易日曆（補齊 `2026-02-12/13`、`2027-01-01` 與未知年份保護）與盤前截止時間（避免 09:00 開盤後仍發早報）是否列為第一批優先修復？
2. **P0 資料品質與「不可評估」門檻**：
   - 當關鍵行情或全部 RSS 失效時，是否明確禁止輸出 `L0 / 平靜` 與定額試算，改為「資料不足／不可評估」降級警報並同步顯示在 Markdown／Discord／Telegram？
3. **P0 歸檔與推播順序＋執行總時限**：
   - 是否將 Workflow 拆為「只讀產生 → 確認歸檔 commit SHA → 再推播（帶狀態追蹤）」並為整條 pipeline 加上總 deadline（避免 10 分鐘 timeout 殺掉降級保底產出）？
4. **P1 金鑰路由與文件單一事實來源（SSOT）**：
   - 是否優先修復 `08-windows-local-deployment.md` 與 `setup-yFinancial.ps1` 的 `AQ.` 金鑰誤判為 `VERTEX_API_KEY` 問題，並同步更新全套文件中的預設模型（`gemini-3.5-flash-lite` / `gemini-3.6-flash`）、Secrets 清單與實作進度標記？
