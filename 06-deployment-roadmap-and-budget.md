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

| Workflow 檔案 | 實作狀態 | 台北時間 (TST) | GitHub Cron (UTC) | 觸發條件與執行說明 |
|---|---|---|---|---|
| `premarket.yml` | **已上線（Phase 1–2）** | 週一～週五 07:20（08:45 截止） | `20 23 * * 0-4` | 產生盤前早報、Commit 至 Repo、推播 Discord / Telegram |
| `postmarket.yml` | **已上線（Phase 2）** | 週一～週五 16:25 | `25 8 * * 1-5` | 待 TWSE/TAIFEX 16:00 籌碼全數更新後執行盤後總結 |
| `sentinel.yml` | **已上線（Phase 3B）** | 週一～週五重點時段每小時 1 次（09:15–13:15 台股盤中、20:15–03:15 美股數據與開盤時段） | `15 1-5,12-19 * * 1-5` | 先跑零 Token Python 初篩；無異常即結束，有異常才喚醒 A4 ADK |
| `weekly_eval.yml` | **已上線（Phase 4）** | 每週六 10:00 TST | `0 2 * * 6` | 純 Python 0 Token 紙上績效回測與 A8 權重回饋 |

> **為什麼哨兵不在週末或深夜無行情時段空轉？**  
> 在免費方案下，將哨兵巡檢集中在 **台股盤中（09:00–13:30）** 與 **美國重磅數據／美股交易時段（20:00–04:00）**，既可覆蓋 95% 以上的實質市場動盪，又能將 GitHub Actions 執行分鐘數大幅壓低，完全不爆免費額度。

---

### 1.2 GitHub Actions Workflow 架構藍圖（三 Job 權限隔離：`generate` → `archive` → `notify`）

> 現行 `.github/workflows/premarket.yml` 與 `.github/workflows/postmarket.yml` 採用相同之 **三 Job 分離架構**（差異僅為排程時間、`--mode premarket|postmarket` 與 artifact 名稱），落實 **Secrets 最小權限** 與 **先歸檔（`archive`）再推播（`notify`）**：

```yaml
name: Premarket AI Financial Report

on:
  schedule:
    - cron: "20 23 * * 0-4" # 07:20 Asia/Taipei (Mon-Fri); postmarket.yml 為 "25 8 * * 1-5"
  workflow_dispatch:
    inputs:
      force:
        description: "Regenerate an existing report and override the premarket cutoff"
        type: boolean
        default: false
      mock:
        description: "Preview with offline mock data"
        type: boolean
        default: false
      budget:
        description: "Optional custom budget in TWD"
        type: string
      date:
        description: "Target trading date (YYYY-MM-DD in Asia/Taipei)"
        type: string
      dry_run:
        description: "Preview without writing reports or sending live webhooks"
        type: boolean
        default: false
      ignore_holiday:
        description: "Run even if the target is a Taiwan market holiday"
        type: boolean
        default: false

permissions: {} # 頂層零權限，由各 Job 按最小權限獨立宣告

env:
  PYTHONUTF8: "1"

jobs:
  generate:
    permissions: { contents: read } # 僅讀取 Repo，無寫入權限、不注入推播 Secrets
    runs-on: ubuntu-latest
    timeout-minutes: 10
    outputs:
      artifact_id: ${{ steps.upload.outputs.artifact-id }}
      report_key: ${{ steps.prepare.outputs.report_key }}
    steps:
      - name: Record job start
        id: start
        shell: bash
        run: echo "epoch=$(date +%s)" >> "$GITHUB_OUTPUT"
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.12"
          cache: pip
      - name: Install dependencies
        run: python -m pip install -r requirements.txt
      - name: Generate premarket report
        env:
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY || secrets.GOOGLE_API_KEY }}
          VERTEX_API_KEY: ${{ secrets.VERTEX_API_KEY }}
          FRED_API_KEY: ${{ secrets.FRED_API_KEY }}
          REPORT_FORCE: ${{ inputs.force }}
          REPORT_MOCK: ${{ inputs.mock }}
          REPORT_DRY_RUN: ${{ inputs.dry_run }}
          REPORT_IGNORE_HOLIDAY: ${{ inputs.ignore_holiday }}
          REPORT_BUDGET_TWD: ${{ inputs.budget }}
          REPORT_DATE: ${{ inputs.date }}
          JOB_START: ${{ steps.start.outputs.epoch }}
        shell: bash
        run: |
          args=(--mode premarket)
          if [[ "$REPORT_FORCE" == true ]]; then args+=(--force); fi
          if [[ "$REPORT_MOCK" == true ]]; then args+=(--mock); fi
          if [[ "$REPORT_IGNORE_HOLIDAY" == true ]]; then args+=(--ignore-holiday); fi
          if [[ -n "$REPORT_BUDGET_TWD" ]]; then args+=(--budget "$REPORT_BUDGET_TWD"); fi
          if [[ -n "$REPORT_DATE" ]]; then args+=(--date "$REPORT_DATE"); fi
          if [[ "$REPORT_DRY_RUN" == true || "$REPORT_MOCK" == true ]]; then
            args+=(--dry-run)
          else
            args+=(--skip-notify --notification-payload cache/report-bundle/notification.json)
          fi
          budget=$((570 - ($(date +%s) - JOB_START)))
          if (( budget > 450 )); then budget=450; fi
          if (( budget < 1 )); then budget=1; fi
          PIPELINE_TOTAL_DEADLINE_SECONDS="$budget" python -m src.main "${args[@]}"
      - name: Prepare archive artifact
        id: prepare
        if: ${{ hashFiles('cache/report-bundle/notification.json') != '' }}
        shell: bash
        run: |
          report_path="$(python -m src.publishers.archive_bundle prepare cache/report-bundle)"
          echo "report_key=$(basename "$report_path" .md)" >> "$GITHUB_OUTPUT"
      - name: Upload report and notification metadata
        id: upload
        if: ${{ steps.prepare.outputs.report_key != '' }}
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: premarket-report-${{ github.run_id }}-${{ github.run_attempt }}
          path: cache/report-bundle/
          if-no-files-found: error

  archive:
    needs: generate
    if: ${{ inputs.dry_run != true && inputs.mock != true && github.ref_type == 'branch' && needs.generate.outputs.artifact_id != '' }}
    permissions: { contents: write } # 唯一具 Repo 寫入權限，且不注入任何外部 Secrets
    concurrency: { group: financial-report-writer, cancel-in-progress: false }
    runs-on: ubuntu-latest
    timeout-minutes: 5
    outputs:
      commit_sha: ${{ steps.push.outputs.commit_sha }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          ref: ${{ github.ref }}
          fetch-depth: 0
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.generate.outputs.artifact_id }}
          path: cache/report-bundle
      - name: Archive and push generated report
        id: push
        env:
          ARCHIVE_REF: ${{ github.ref }}
        shell: bash
        run: |
          git show "$GITHUB_SHA:src/publishers/archive_bundle.py" > "$RUNNER_TEMP/archive_bundle.py"
          report_path="$(python3 -I "$RUNNER_TEMP/archive_bundle.py" apply cache/report-bundle)"
          git config user.name "financial-ai-bot"
          git config user.email "bot@users.noreply.github.com"
          git add -- "$report_path"
          if [[ -f state/tw_chips_history.json ]]; then git add -- state/tw_chips_history.json; fi
          if ! git diff --staged --quiet; then
            git commit -m "chore(report): archive $(basename "$report_path" .md)"
          fi
          git push origin "HEAD:$ARCHIVE_REF"
          echo "commit_sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"

  notify:
    needs: [generate, archive] # 僅在 archive 成功並產出 commit_sha 後才執行推播
    if: ${{ needs.archive.result == 'success' && needs.archive.outputs.commit_sha != '' && needs.generate.outputs.artifact_id != '' }}
    permissions: { contents: read } # 僅注入推播 Secrets，不接觸模型金鑰與 Repo 寫入
    concurrency:
      group: financial-report-notify-${{ needs.generate.outputs.report_key }}
      cancel-in-progress: false
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          ref: ${{ needs.archive.outputs.commit_sha }}
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.12"
          cache: pip
      - name: Install dependencies
        run: python -m pip install -r requirements.txt
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
        with:
          artifact-ids: ${{ needs.generate.outputs.artifact_id }}
          path: cache/report-bundle
      - name: Restore delivery journal
        id: journal
        uses: actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: cache/notification-delivery/
          key: financial-delivery-v1-${{ needs.generate.outputs.report_key }}-${{ github.run_id }}-${{ github.run_attempt }}
          restore-keys: financial-delivery-v1-${{ needs.generate.outputs.report_key }}-
      - name: Send archived report
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          GITHUB_REPO_URL: ${{ github.server_url }}/${{ github.repository }}
          ARCHIVE_SHA: ${{ needs.archive.outputs.commit_sha }}
          REPORT_FORCE: ${{ inputs.force }}
        shell: bash
        run: |
          args=(--notify-only --notification-payload cache/report-bundle/notification.json --report-commit-sha "$ARCHIVE_SHA")
          if [[ "$REPORT_FORCE" == true ]]; then args+=(--force); fi
          python -m src.main "${args[@]}"
      - name: Save successful deliveries even when another channel failed
        if: ${{ !cancelled() && hashFiles('cache/notification-delivery/*.sqlite3') != '' && steps.journal.outputs.cache-hit != 'true' }}
        uses: actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: cache/notification-delivery/
          key: ${{ steps.journal.outputs.cache-primary-key }}
```

> **關鍵工程細節**：
> - **Secrets 與權限最小化隔離**：頂層設 `permissions: {}`；`generate` 僅具 `contents: read` 與 LLM／資料金鑰（`GEMINI_API_KEY`／`GOOGLE_API_KEY`、`VERTEX_API_KEY`、`FRED_API_KEY`）；`archive` 僅具 `contents: write` 且不注入任何外部 Secrets；`notify` 僅具 `contents: read` 與推播憑證（`DISCORD_WEBHOOK_URL`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`）。
> - **先歸檔再推播（`archive` → `notify`）**：`generate` 以 `--skip-notify` 產生報告與 `notification.json` 並上傳 artifact；待 `archive` 完成 commit 與 push 輸出 `commit_sha` 後，`notify` 才以 `--notify-only --report-commit-sha` 發送推播，確保卡片內完整報告連結指向已入庫的確定版本，並以 `cache/notification-delivery/` 投遞日誌避免單管道重試重複推播。
> - **併發保護與動態總預算**：`archive` 使用 `concurrency: { group: financial-report-writer, cancel-in-progress: false }` 防止多個排程同時 `git push` 衝突；`notify` 以 `financial-report-notify-<report_key>` 保護同份報告的投遞序列；`generate` 依 `JOB_START` 動態計算 `PIPELINE_TOTAL_DEADLINE_SECONDS`（夾限 1–450 秒），在 `timeout-minutes: 10` 內保留規則保底與 artifact 上傳餘裕。
> - **供應鏈安全**：所有 GitHub Actions 均鎖定完整 commit SHA，且非寫入階段 `checkout` 一律設定 `persist-credentials: false`；嚴禁硬編碼金鑰或將憑證寫入 Markdown 報告。

### 1.3 Secrets 與環境變數總表（單一事實來源 SSOT）

> **金鑰路由規則（與 `src/config_loader.py` 一致）**：讀取優先序為 `VERTEX_API_KEY` → `GEMINI_API_KEY` → `GOOGLE_API_KEY`。**只要 `VERTEX_API_KEY` 有值，程式一律走 Vertex AI（並覆寫 `GOOGLE_GENAI_USE_VERTEXAI=TRUE`），設定 `GOOGLE_GENAI_USE_VERTEXAI=FALSE` 無法覆寫**。**Google AI Studio 新版金鑰同樣以 `AQ.` 開頭**，要走 Google AI Studio（Gemini Developer API）**必須移除／不設定 `VERTEX_API_KEY`**，並將金鑰填入 `GEMINI_API_KEY`（或備援 `GOOGLE_API_KEY`）；僅在明確使用 Google Cloud Vertex AI Express Mode 時才設定 `VERTEX_API_KEY`。

| 名稱 | 類型 | 必要性 | 說明與預設值 |
|---|---|---|---|
| `GEMINI_API_KEY` | GitHub Secret / `.env` | 建議必填（與 `VERTEX_API_KEY` 二擇一） | Google AI Studio API Key（支援舊版 `AIza...` 與新版 `AQ....`；須確保未設 `VERTEX_API_KEY` 才會走 AI Studio） |
| `GOOGLE_API_KEY` | GitHub Secret / `.env` | 選填（備援） | 若未設 `GEMINI_API_KEY` 時由程式與 workflow 自動作為備援讀取 |
| `VERTEX_API_KEY` | GitHub Secret / `.env` | 選填（僅 Vertex AI） | Vertex AI Express Mode 金鑰；只要有值即一律走 Vertex AI（自動寫入 `GOOGLE_GENAI_USE_VERTEXAI=TRUE`，**無法以 `GOOGLE_GENAI_USE_VERTEXAI=FALSE` 覆寫**） |
| `FRED_API_KEY` | GitHub Secret / `.env` | 選填 | FRED 總經免費 API Key（缺省時改以 `yfinance` 備援） |
| `DISCORD_WEBHOOK_URL` | GitHub Secret / `.env` | 選填 | Discord 雙段推播 Webhook URL（僅注入 `notify` job） |
| `TELEGRAM_BOT_TOKEN` | GitHub Secret / `.env` | 選填 | Telegram Bot Token（需搭配 `TELEGRAM_CHAT_ID`，僅注入 `notify` job） |
| `TELEGRAM_CHAT_ID` | GitHub Secret / `.env` | 選填 | Telegram 目標聊天室／頻道 ID（僅注入 `notify` job） |
| `GITHUB_REPO_URL` | Workflow 自動注入 / `.env` | 選填 | 推播卡片附加完整報告連結用（Actions 於 `notify` job 自動注入 `${{ github.server_url }}/${{ github.repository }}`） |
| `GEMINI_FLASH_MODEL` | 環境變數 / `.env` | 選填 | 覆寫 A1–A3 平行研究模型，現行預設 **`gemini-3.5-flash-lite`** |
| `GEMINI_PRO_MODEL` | 環境變數 / `.env` | 選填 | 覆寫 A5／A8 合成與策略模型，現行預設 **`gemini-3.6-flash`** |
| `GOOGLE_GENAI_USE_VERTEXAI` | 環境變數 / `.env` | 選填 | 設為 `TRUE` 時可在未設 `VERTEX_API_KEY` 下強制改走 Vertex AI；**`FALSE` 不是強制開關**——只要 `VERTEX_API_KEY` 有值仍會走 Vertex AI，要走 AI Studio 必須移除或不設定 `VERTEX_API_KEY` |
| `HTTP_TRUST_ENV` | 環境變數 / `.env` | 選填 | 是否讓 `httpx` 繼承系統代理環境變數，預設 `true` |
| `PIPELINE_TOTAL_DEADLINE_SECONDS` | 環境變數 / `.env` / Workflow 動態注入 | 選填 | 單次管線總時間預算（單位：秒，須為正有限數），預設 **`450.0`**；GitHub Actions `generate` job 會依啟動後已耗時動態夾限於 `1`–`450` 秒，保留 artifact 上傳時間 |
| `PIPELINE_FALLBACK_RESERVE_SECONDS` | 環境變數 / `.env` | 選填 | 總時間預算內保留給確定性規則降級與收尾的緩衝秒數（須為正有限數），預設 **`60.0`**；剩餘時間低於此區間即停止遠端資料抓取與 ADK 等待，改產規則降級簡報 |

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

### 2.2 Gemini API Token 用量與成本預估（搭配現行分層模型策略）

> **現行預設模型與異質 Fallback 鏈（`src/config_loader.py` & `src/agents/daily_team.py`）**：
> - 預設層級：`GEMINI_FLASH_MODEL = gemini-3.5-flash-lite`（A1／A2／A3），`GEMINI_PRO_MODEL = gemini-3.6-flash`（A5／A8）。
> - Daily ADK 失敗重試鏈（保留已完成 checkpoint）：`(flash, pro)` 並行 → `(gemini-3.5-flash, gemini-3.5-flash)` → `(gemini-3.1-flash-lite, gemini-3.5-flash-lite)` → `(gemini-3.6-flash, gemini-3.1-flash-lite)`，全數失敗則退回確定性規則簡報。

| 管線與角色 | 現行預設模型（可覆寫） | 單次估計 Input / Output Tokens | 每月呼叫次數 | 狀態與成本控制說明 |
|---|---|---|---:|---|
| A1–A3 平行分析師（早／盤後） | `gemini-3.5-flash-lite` | ~8K in / ~1.5K out × 3 | 44 次 | **已上線**；先經 Python 去重與數值計算，精簡輸入 |
| A5 首席策略合成官（早／盤後） | `gemini-3.6-flash` | ~12K in / ~2.5K out | 44 次 | **已上線**；僅接收結構化 JSON，不吃原始長新聞 |
| **A8 預算與策略規劃師（早／盤後）** | `gemini-3.6-flash` | ~10K in / ~2.5K out | 44 次 | **已上線**；股數與手續費由 Python 試算器完成，不浪費推論 Token |
| A6 事實與預算稽核官（平均 1.2 輪） | `gemini-3.5-flash-lite` | ~12K in / ~0.9K out | ~53 次 | **已上線（Phase 3A）**；9 組預算與違禁工具由 Python 零 Token 核對 |
| 哨兵快篩（估計 10% 過 Python 漏斗） | `gemini-3.5-flash-lite` | ~5K in / ~0.8K out | ~30 次 | **已上線（Phase 3B）**；90% 平靜時段完全 0 Token |
| 哨兵 L3/L4 深度評估（估計每月 3–6 次） | `gemini-3.6-flash` | ~10K in / ~1.5K out | ~5 次 | **已上線（Phase 3B）**；僅重大事件升級高階模型 |
| 每週紙上績效追蹤 (`weekly_eval.yml`) | 純 Python（0 Token） | 0 | 4 次 | **已上線（Phase 4）**；確定性計算勝率、含稅費報酬率與最大回撤 |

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

## 四、目前實作進度與下一步建議

全部規劃與實作檔案均歸檔於倉庫 `HuskyGin/yFinancial`（Windows 本機 `D:\AI\yFinancial`）：
1. **已完成（Phase 1–4 全數已上線）**：`config/*`、零月費美股／台股／RSS 採集與資料品質門檻、Daily ADK 管線（A1／A2／A3／A5／A8）、A6 事實與合規 `LoopAgent`、A4 動盪哨兵與冷卻狀態機、每週紙上績效追蹤與 A8 自我校準閉環，以及 `.github/workflows/{premarket,postmarket,sentinel,weekly_eval}.yml`。
2. **備妥憑證**：依本文件第 1.3 節 Secrets 總表設定 `GEMINI_API_KEY`（或 `VERTEX_API_KEY`）、選填 `FRED_API_KEY` 與 Discord／Telegram 推播憑證。
3. **後續維運**：持續觀察正式交易日早／晚報、哨兵巡檢與週六紙上回測；可視需求部署 `infra/cloudflare-worker/` 取代原生 GitHub `schedule`。
