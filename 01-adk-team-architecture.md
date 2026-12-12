# 01｜Google ADK 多 Agent 團隊架構與編排設計

本文件定義如何運用 **Google ADK (Agent Development Kit)** 的原生編排元件，建構一個低成本、高穩定、可維護的台股與美股科技連動 AI 分析團隊。

---

## 一、架構設計核心原則

1. **Workflow-First（確定性流程優先於自由對話）**  
   金融分析最忌諱 Agent 無限迴圈亂叫工具或耗光 Token。因此本系統不採用開放式聊天室（Swarm），而是以 Google ADK 的 **`SequentialAgent`**、**`ParallelAgent`** 與有上限的 **`LoopAgent`** 組合出可預測、可追蹤的管線（Pipeline）。
2. **Data-First（先確定性抓數、再由 AI 解讀）**  
   在進入 LLM 推理前，先由確定性 Python 模組透過免費 API 抓取最新行情、籌碼與 RSS 新聞，完成數值計算（例如 ADR 溢折價、5 日均量比、外資期貨淨空單增減），寫入 ADK 的 `session.state["market_snapshot"]`，大幅降低 LLM 幻覺與工具重複呼叫成本。
3. **Model Tiering（Gemini 分層模型策略）**  
   - **資料清洗與初篩**：純 Python 規則（零 Token）。
   - **資訊摘要、結構化分類、個股與新聞解讀（`GEMINI_FLASH_MODEL`）**：現行預設 `gemini-3.5-flash-lite`（高性價比、低延遲；用於 A1／A2／A3）。
   - **多維訊號衝突裁決、三情境劇本推演與預算策略規劃（`GEMINI_PRO_MODEL`）**：現行預設 `gemini-3.6-flash`（用於 A5／A8，可透過環境變數覆寫為其他高推理模型）。
   - **異質 Fallback 鏈（`src/agents/daily_team.py`）**：依序嘗試 `(GEMINI_FLASH_MODEL, GEMINI_PRO_MODEL)`（並行）→ `(gemini-3.5-flash, gemini-3.5-flash)` → `(gemini-3.1-flash-lite, gemini-3.5-flash-lite)` → `(gemini-3.6-flash, gemini-3.1-flash-lite)`（皆為串行並保留 checkpoint），全數失敗則退回確定性規則簡報。
   - **推播文案壓縮與格式轉換**：確定性 Python 渲染與字元截斷保護為主（零 Token）。
4. **單向狀態契約（Typed Session State）**  
   每個 Agent 透過 ADK 的 `output_key` 將嚴格符合 Pydantic Schema 的 JSON 寫入 `session.state`，下游 Agent 僅讀取明確的 state key，避免上下文污染。

---

## 二、三大運作管線（Three Execution Pipelines）

根據使用需求，系統由同一個程式碼庫驅動 **三條獨立管線**，分別對應三種排程情境：

| 管線名稱 | 實作狀態 | 觸發時間 (台北時間 TST) | 核心目的 | 參與 Agent（括號為現行實作） |
|---|---|---|---|---|
| **Pipeline A：盤前美股連動早報 (`premarket_pipeline`)** | **Phase 1–2 已上線** | 週一至週五 07:20 排程觸發（目標 07:30 前送達；08:45 截止） | 消化隔夜美股四大指數、SOX、AI 權值股、TSM ADR 溢折價與國際突發新聞，推導台股開盤節奏並產出 **3 套預算內投資策略（3 萬／20 萬／100 萬）** | 目標：A0 → [A1, A2, A3, A4] → A5 → A8 → A6(Loop) → A7（現行：`DailyReportPipeline` 執行 `[A1, A2, A3] → A5 → A8`） |
| **Pipeline B：盤後台股籌碼總結 (`postmarket_pipeline`)** | **Phase 2 已上線** | 週一至週五 16:25 | 結合台股收盤表現、三大法人現貨與期貨未平倉籌碼、族群輪動復盤早報，並產出 **次日 3 套預算內投資策略（3 萬／20 萬／100 萬）** | 目標：A0 → [A1, A2, A3, A4] → A5 → A8 → A6(Loop) → A7（現行：`DailyReportPipeline` 執行 `[A1, A2, A3] → A5 → A8`） |
| **Pipeline C：市場動盪哨兵 (`turbulence_sentinel_pipeline`)** | **Phase 3 規劃中** | 交易時段與美股開盤前後每小時 | 低成本巡檢重大總經、關稅、地緣政治、央行與指標企業暴雷事件；達 **L3／L4** 等級立即觸發即時警訊推播 | Python 前置過濾 → A4 → (若 ≥ L3) A5 快速影響評估 → A6 查核 → A7 推播 |

---

## 三、Google ADK 編排拓撲詳解

### 3.1 盤前與盤後主報告管線（Sequential + Parallel + Loop）

```mermaid
flowchart TD
    Start(["啟動入口: main.py --mode premarket | postmarket [--budget N]"])
    PreCheck["Pre-Flight Python 腳本<br/>1. 檢查台灣交易日曆 (休市則提前結束或切換國際摘要)<br/>2. 抓取零月費資料源並計算衍生指標<br/>3. 寫入 session.state['market_snapshot']"]

    subgraph RootSeq["Root: SequentialAgent (DailyReportPipeline)"]
        direction TB
        subgraph Par["Step 1: ParallelAgent (ResearchParallelStage)"]
            W1["A1: USLinkageAnalyst (已上線)<br/>output_key='us_linkage'"]
            W2["A2: TWChipsAnalyst (已上線)<br/>output_key='tw_chips'"]
            W3["A3: AISupplyChainAnalyst (已上線)<br/>output_key='supply_chain'"]
            W4["A4: TurbulenceSentinel (Phase 3 規劃中)<br/>output_key='turbulence_assessment'"]
        end

        S2["Step 2: LlmAgent — A5 ChiefStrategist (已上線)<br/>(GEMINI_PRO_MODEL, 預設 gemini-3.6-flash)<br/>讀取全部研究 JSON，輸出初版結構化報告與三情境<br/>output_key='draft_report'"]

        S25["Step 3: LlmAgent — A8 BudgetStrategyPlanner (已上線)<br/>(GEMINI_PRO_MODEL + Python budget_calculator)<br/>產出 3 套高可行率方案 × 3 萬/20 萬/100 萬精確配置<br/>output_key='strategy_blueprint'"]

        subgraph QALoop["Step 4: LoopAgent (FactCheckLoop, Phase 3 規劃中)"]
            C1["A6: FactCheckAuditor<br/>核對報告數值＋9 組預算零超支＋違禁工具掃描<br/>output_key='audit_result'"]
            C2{"audit_result.passed ?"}
            C3["A5 / A8 Revision Pass<br/>依審核缺失修正報告或策略"]
            C1 --> C2
            C2 -- "否 (數值/預算/合規異常)" --> C3
            C3 --> C1
            C2 -- "是 (Exit Loop Tool)" --> DoneQA["通過驗證"]
        end

        S4["Step 5: CustomAgent — A7 PublisherAgent<br/>1. Jinja2 渲染完整 Markdown 寫入 reports/<br/>2. 寫入 state/paper_ledger.json 供每週紙上追蹤<br/>3. 雙段防截斷推播 Discord / Telegram（摘要＋三級距策略表）"]
    end

    Start --> PreCheck --> Par --> S2 --> S25 --> QALoop --> S4
```

> **關鍵設計註記**：
> - 在 `premarket` 模式下，A2（台股籌碼）改以輕量模式讀取「前一日盤後已儲存的籌碼基準摘要」，不重複抓取當日尚未開盤的台股資料。
> - 在 `postmarket` 模式下，A1（美股連動）改以「美股盤前電子盤期貨（NQ/ES）與早報基準對照」模式執行，避免浪費 Token。
> - `LoopAgent` 嚴格設定 `max_iterations=2`。若第 2 輪仍出現無法自動修復的資料或試算缺漏，稽核官會強制插入「異常警示區塊」或隱藏異常策略並放行發布，絕不卡死排程或靜默失敗。

### 3.2 動盪哨兵輕量管線（Event-Driven Filter First）

為了確保在 GitHub Actions 免費額度內高頻巡檢而不消耗過多 Gemini Token，Pipeline C 採用 **三層漏斗設計**：

```mermaid
flowchart LR
    L1["第一層：Python 確定性漏斗 (0 Token)<br/>- 抓取官方 RSS + 指標行情 (VIX/期指/匯率)<br/>- 關鍵字權重評分 + 價格異動門檻<br/>- 比對 alerts_seen.json 排除已處理事件"]
    L2{"超過初篩門檻?"}
    Exit0["安靜結束 (耗時 < 15 秒, 0 Token)"]
    L3["第二層：A4 動盪哨兵快篩 [Phase 3 規劃中]<br/>(GEMINI_FLASH_MODEL + Search Grounding)<br/>交叉確認新聞真偽與計算 TSI 動盪分數"]
    L4{"TSI >= 60 (L3/L4)?"}
    LogOnly["僅寫入每日事件日誌<br/>留待下次早報/盤後彙整"]
    L5["第三層：深度衝擊分析與推播 [Phase 3 規劃中]<br/>- A5 (GEMINI_PRO_MODEL) 產出台股傳導路徑與情境<br/>- A6 事實查核 (來源網址與時間戳必驗)<br/>- A7 寫入 alerts/*.md 並即時推播 Discord/Telegram"]

    L1 --> L2
    L2 -- "否" --> Exit0
    L2 -- "是" --> L3
    L3 --> L4
    L4 -- "否 (L0-L2)" --> LogOnly
    L4 -- "是 (L3-L4)" --> L5
```

---

## 四、ADK Session State 資料契約設計

所有跨 Agent 傳遞的資訊皆以標準化 Key 儲存於 ADK 的 `InvocationContext.session.state`，確保可觀測與可重播（Replayable）：

| State Key | 寫入者 | 資料型別 | 說明 |
|---|---|---|---|
| `run_meta` | Pre-Flight | `RunMetadata` | `run_id`, `mode` (`premarket`/`postmarket`/`sentinel`), `trade_date_tst`, `is_tw_holiday`, `custom_budget_twd` |
| `market_snapshot` | Pre-Flight | `MarketSnapshot` | 經 Python 計算好的美股、台股、匯率、VIX、期貨籌碼、ADR 溢折價等**唯一權威數值表** |
| `news_bundle` | Pre-Flight | `list[NewsItem]` | 去重後的新聞清單，含標題、發布時間（UTC/TST）、來源媒體、URL、初步分類標籤 |
| `us_linkage` | A1 | `USLinkageOutput` | 美股夜盤重點、費半與 AI 龍頭漲跌歸因、TSM ADR 溢折價與台股開盤推導 |
| `tw_chips` | A2 | `TWChipsOutput` | 大盤與櫃買結構、三大法人現貨／期貨未平倉判讀、融資變化、族群資金流向 |
| `supply_chain` | A3 | `SupplyChainOutput` | 台廠 AI 核心族群（晶圓代工／CoWoS／ODM／散熱／高速傳輸）重大訊息、法說與訂單動向 |
| `turbulence_assessment` | A4 | `TurbulenceOutput` | 動盪分數（0–100）、等級（L0–L4）、核心衝擊因子、傳導至台股的路徑分析 |
| `draft_report` | A5 | `DailyReportSchema` | 整合後的完整報告結構（總覽、衝突解讀、多空／風險三情境劇本、焦點觀察清單） |
| `strategy_blueprint` | A8 | `A8BudgetStrategyDraft`（經 `budget_calculator` 展開為 `BudgetStrategyOutput`） | 3 套高可行率策略（含可行性評分 0–100、風險等級、進出場規則與 3 萬／20 萬／100 萬精確股數配置） |
| `audit_result` | A6 | `AuditResult` | `passed: bool`, `numerical_mismatches: list`, `budget_violations: list`, `policy_violations: list`, `fix_instructions: str` |
| `published_artifacts` | A7 | `PublishRecord` | 輸出的 Markdown 路徑、紙上帳本寫入狀態、Webhook 雙段推播狀態碼、本輪總 Token 統計 |

---

## 五、專案目錄對應與實作現況

以下對照目前已完成之 **Phase 1–2 目錄結構** 與 **Phase 3–4 規劃中模組**：

```text
yFinancial/
├── README.md                          # 專案總覽與架構規格索引
├── 01-adk-team-architecture.md        # ADK 多 Agent 團隊架構（本文件）
├── 02-agent-roles-and-prompts.md      # Agent 角色、Prompt 與 Schema 規格
├── 03-zero-cost-data-pipeline.md      # 零月費資料源與資料管線設計
├── 04-turbulence-scoring-and-guardrails.md # 動盪分級與反幻覺風控
├── 05-report-and-alert-templates.md   # 日報、策略與推播卡片範本
├── 06-deployment-roadmap-and-budget.md# GitHub Actions 部署、Secrets 總表與分期藍圖
├── 07-budget-strategy-protocol.md     # 預算內投資策略規範與紙上績效追蹤
├── 08-windows-local-deployment.md     # Windows 本機部署與操作指南
├── codex-collaboration.md             # agy × Codex 分支隔離與 Muse 評審規範
│
├── config/                            # [已上線] watchlist / budget_tiers / rss_sources / thresholds
├── scripts/                           # [已上線] run_premarket / run_postmarket / run_mock_test
├── src/
│   ├── collectors/                    # [已上線] TWSE/TPEx/TAIFEX/yfinance/FRED/RSS
│   ├── calculators/                   # [已上線] ADR 溢折價、資料品質門檻、預算與手續費試算器
│   ├── agents/                        # [已上線] daily_team.py (A1/A2/A3/A5/A8) + premarket_team.py
│   ├── schemas/                       # [已上線] Pydantic 嚴格輸出模型
│   ├── publishers/                    # [已上線] Markdown 渲染、資料揭露與雙段 Webhook
│   ├── guardrails/                    # [Phase 3 規劃中] 獨立語意與數值稽核套件
│   └── evaluation/                    # [Phase 4 規劃中] 每週自動紙上績效追蹤引擎
├── tests/                             # [已上線] 離線自動化測試套件
├── state/                             # [已上線] tw_chips_history.json；[規劃中] alerts_seen.json / paper_ledger.json
├── reports/                           # [已上線] 每日自動歸檔 Markdown (YYYY/MM/)；[規劃中] weekly-eval/
└── .github/workflows/                 # [已上線] premarket.yml / postmarket.yml；[規劃中] sentinel.yml / weekly_eval.yml
```

---

## 六、關鍵架構取捨（Trade-offs）

1. **為何不讓每個 Agent 各自上網搜尋？**  
   若讓 4 個平行 Agent 各自開啟 Google Search Grounding，不僅容易搜到重複新聞、浪費免費配額，還會因為抓到不同時間點的報價而產生內部矛盾。**解法**：統一由 Pre-Flight 確定性抓數，僅授權 **A3（產業研究員）** 與 **A4（動盪哨兵）** 在新聞資訊不足或偵測到重大異動時，有條件啟用 Google Search Grounding 補查最新官方聲明。
2. **為何選擇 `LoopAgent` 而非單純 Prompt 要求「不要幻覺」？**  
   Prompt 約束屬於軟性提醒，在多來源長文本合成時仍有約 3%–8% 機率出現數字張冠李戴（例如把美股前日收盤寫成昨日收盤，或把外資現貨與期貨單位搞混）。將 A6 設計為獨立稽核迴圈並搭配 Python 數值比對，可將顯性數值錯誤壓低至近乎為零。
3. **為何以 Git Repo 儲存狀態而非外部資料庫？**  
   為符合「嚴格零月費、免伺服器維運」的目標，將每日 Markdown 報告與輕量 JSON 狀態檔（最近 30 天事件指紋、昨日籌碼摘要）直接透過 GitHub Actions Commit 至儲存庫，天然具備版本歷史、Diff 追蹤與零外部資料庫維運成本的優勢。
