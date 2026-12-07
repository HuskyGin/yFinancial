# 台股與美股科技連動 AI 財經分析團隊 — 系統架構規劃總報告

> **專案定位**：基於 **Google ADK (Agent Development Kit) + Gemini 系列模型** 打造的「零資料源月費」多 Agent 財經研究與市場動盪預警系統。  
> **核心目標**：聚焦 **台股市場** 與 **美股大盤／費半／AI 供應鏈／ADR 連動**，透過每日盤前早報、盤後籌碼總結與重大市場動盪即時推播，提供高可信度、可溯源、含情境劇本的研究輔助情報。  
> **合規原則**：本系統僅作為財經資訊彙整、風險分級預警與研究決策輔助，**不包含任何自動下單或投資保證功能**。

---

## 一、需求訪談與核心決策總覽

本規劃依據前期架構訪談確認以下八項關鍵設計邊界，所有子文件皆嚴格遵循此規格：

| 設計維度 | 拍板決策 | 對架構的關鍵影響 |
|---|---|---|
| **專案路徑與產出** | `/home/antigravity/financial`；第一階段產出完整架構規劃與專項 Markdown 規格書 | 模組化 8 份規格文件，作為後續實作與版本控管的單一事實來源（SSOT） |
| **覆蓋市場範圍** | **台股為主** ＋ **美股大盤與科技權值股連動**（SOX 費半、NVDA/AMD/AVGO/AAPL/MSFT、TSM/UMC/ASX ADR、AI 供應鏈） | 聚焦「美股夜盤 → 台股開盤傳導」與「台股法人籌碼／族群輪動」，避免過度發散至加密貨幣或冷門市場 |
| **分析定位與深度** | **三軌整合**：每日盤前／盤後總覽 ＋ 市場動盪風險分級預警 ＋ **預算內 3 套多級距策略方案（3 萬／20 萬／100 萬）** | 除情報與情境劇本外，每日盤前與盤後皆提供現股／ETF 可執行預算配置（嚴禁槓桿與當沖），並搭配每週紙上績效追蹤 |
| **AI 技術框架** | **Google ADK (Agent Development Kit) + Gemini 系列模型** | 採用 ADK 原生 `SequentialAgent`、`ParallelAgent`、`LoopAgent`、Session State 與 Google Search Grounding |
| **資料來源與預算** | **嚴格零月費資料源**（免費公開 API、官方資料、RSS、免費額度 API） | 設計多層 Fallback 容錯、本機 JSON 快取與 Gemini 分層模型策略，壓低 Token 與配額消耗 |
| **運作節奏與管道** | **每日兩報**（07:30 盤前早報、16:30 盤後總結）＋ **重大動盪即時推播** ＋ **每週六紙上績效回測** | 完整長文存為 Markdown 歸檔，Discord / Telegram Webhook 採雙段推播（摘要卡片＋三級距精簡配置表）防截斷 |
| **部署與排程環境** | **GitHub Actions 免費排程**（無伺服器維運、報告自動 Commit 歸檔） | 需處理 GitHub Actions Cron 延遲容錯、美股夏／冬令時差與每月免費執行分鐘數控管 |
| **品質與風險控制** | 強制反幻覺事實查核、預算零超支與違禁工具硬核對、防洗版冷卻機制 | 導入獨立「稽核官 Agent」搭配 ADK `LoopAgent` 與 Python 試算器，未通過數值與預算驗證不可發布 |

---

## 二、系統全景架構圖

```mermaid
flowchart TB
    subgraph Triggers["排程與觸發層 (GitHub Actions)"]
        T1["07:30 TST 盤前早報排程<br/>(週一至週五交易日)"]
        T2["16:30 TST 盤後總結排程<br/>(週一至週五交易日)"]
        T3["動盪哨兵巡檢排程<br/>(重點時段每小時巡檢)"]
        T4["每週六紙上績效追蹤<br/>(weekly_eval.yml)"]
    end

    subgraph DataLayer["零月費資料擷取與快取層 (Python Deterministic Tools)"]
        D1["美股與總經<br/>yfinance / FRED / SEC EDGAR"]
        D2["台股行情與籌碼<br/>TWSE / TPEx / TAIFEX / MOPS / FinMind"]
        D3["財經新聞與快訊<br/>官方 RSS + Google Search Grounding"]
        Cache[("Repo 快取與狀態帳本<br/>state/alerts_seen.json<br/>state/paper_ledger.json")]
        D1 --> Cache
        D2 --> Cache
        D3 --> Cache
    end

    subgraph ADK["Google ADK 多 Agent 協作團隊 (Gemini 分層模型)"]
        Coord["A0 總編輯協調官<br/>(SequentialAgent / Orchestrator)"]
        subgraph ParallelResearch["ParallelAgent 平行研究小組"]
            A1["A1 美股科技連動分析師<br/>(Gemini Flash)"]
            A2["A2 台股籌碼與盤勢分析師<br/>(Gemini Flash)"]
            A3["A3 AI 供應鏈與產業研究員<br/>(Gemini Flash)"]
            A4["A4 市場動盪與總經哨兵<br/>(Gemini Flash / Pro)"]
        end
        Synth["A5 首席策略與劇本合成官<br/>(Gemini Pro)"]
        Strat["A8 預算與投資策略規劃師<br/>(Gemini Pro + Python 試算器)<br/>產出 3 套方案 × 3 萬/20 萬/100 萬"]
        subgraph QA["LoopAgent 事實與預算稽核迴圈 (最多 2 輪)"]
            Audit["A6 事實查核與合規稽核官<br/>(Gemini Flash + 數值/預算規則)"]
        end
        Pub["A7 報告排版與推播官<br/>(Jinja2 + 雙段防截斷 Webhook)"]

        Coord --> ParallelResearch
        ParallelResearch --> Synth
        Synth --> Strat
        Strat --> QA
        QA --> Pub
    end

    subgraph Outputs["雙軌交付與版本歸檔層"]
        O1["Git Repo Markdown 歸檔<br/>reports/YYYY/MM/YYYY-MM-DD-*.md"]
        O2["Discord / Telegram Webhook<br/>盤勢摘要 + 三級距策略卡片 + L3-L4 紅燈警訊"]
    end

    T1 --> DataLayer
    T2 --> DataLayer
    T3 --> DataLayer
    T4 -.-> Cache
    Cache --> Coord
    Pub --> O1
    Pub --> O2
```

---

## 三、AI 團隊八大核心角色速覽

為了避免單一龐大 Prompt 造成資訊遺漏、角色混淆與算術幻覺，本系統設計為 **8 位職責單一、邊界清晰** 的專職 Agent（A0–A7 詳見 [`02-agent-roles-and-prompts.md`](./02-agent-roles-and-prompts.md)，A8 詳見 [`07-budget-strategy-protocol.md`](./07-budget-strategy-protocol.md)）：

| 編號 | 角色名稱 | ADK 定位 | 建議模型 | 核心職責 |
|---|---|---|---|---|
| **A0** | **總編輯協調官 (`ChiefEditor`)** | Root Orchestrator | 確定性 Workflow + Flash | 依觸發模式（盤前／盤後／哨兵）調度任務、檢查台灣休市日曆、管理全域 Session State |
| **A1** | **美股科技連動分析師 (`USLinkageAnalyst`)** | Parallel Worker | `gemini-2.5-flash` | 拆解隔夜美股四大指數、SOX 費半、VIX、美債殖利率、美元指數、TSM ADR 溢折價與 AI 巨頭表現，推導對台股開盤的傳導方向 |
| **A2** | **台股籌碼與盤勢分析師 (`TWMarketChipsAnalyst`)** | Parallel Worker | `gemini-2.5-flash` | 解讀加權／櫃買指數、三大法人現貨買賣超、外資台指期未平倉淨空單變化、融資融券與強弱勢族群輪動 |
| **A3** | **AI 供應鏈與產業研究員 (`AISupplyChainResearcher`)** | Parallel Worker | `gemini-2.5-flash` | 追蹤晶圓代工、先進封裝 CoWoS、AI 伺服器 ODM、散熱、高速傳輸、矽光子等台廠供應鏈法說會、月營收與重大訊息 |
| **A4** | **市場動盪與總經哨兵 (`TurbulenceSentinel`)** | Parallel / Standalone | `gemini-2.5-flash`（異常時升級 `pro`） | 24h 監控央行利率、通膨數據、美國關稅／出口管制、地緣政治與大型科技股財報暴雷，輸出 **L0–L4 動盪等級** |
| **A5** | **首席策略與劇本合成官 (`ChiefStrategist`)** | Synthesis Agent | `gemini-2.5-pro` | 交叉比對 A1–A4 的結構化情報，解決訊號衝突（例如美股大漲但外資大賣），產出 **三情境劇本** 與觀察清單 |
| **A8** | **預算與投資策略規劃師 (`BudgetStrategyPlanner`)** | Strategy Agent | `gemini-2.5-pro` + Python 試算器 | 承接每日日報分析，制定 **3 套高可行率策略**（含 0–100 綜合可行性評分、風險等級與停損條件），並精確展開 **3 萬／20 萬／100 萬** 三級距現股／ETF 配置 |
| **A6** | **事實查核與反幻覺稽核官 (`FactCheckAuditor`)** | LoopAgent Critic | `gemini-2.5-flash` + Python 規則 | 核對報告數字與快照一致性、驗證 9 組預算配置零超支與無違禁槓桿工具、檢查新聞時效與合規語氣 |
| **A7** | **報告排版與推播官 (`PublisherAgent`)** | Delivery Agent | 確定性模板 + `flash-lite` | 渲染完整 Markdown 歸檔、寫入紙上績效帳本，並採雙段防截斷格式推播摘要與三級距策略卡片至 Discord / Telegram |

---

## 四、專案文件導覽

本專案所有規劃文件皆存放於 `/home/antigravity/financial/`，建議依序閱讀：

1. **[`01-adk-team-architecture.md`](./01-adk-team-architecture.md)** — **Google ADK 多 Agent 團隊架構設計**  
   詳述三條獨立運作管線（盤前、盤後、動盪哨兵）、ADK 編排原語（`SequentialAgent`、`ParallelAgent`、`LoopAgent`）、Session State 傳遞契約、模型分層降本架構與預期目錄結構。
2. **[`02-agent-roles-and-prompts.md`](./02-agent-roles-and-prompts.md)** — **各 Agent 角色規格、System Prompt 與 Schema 定義**  
   定義各專職 Agent 的 System Prompt 骨架、Strict Structured Output（Pydantic / JSON Schema）、工具存取白名單與稽核規則。
3. **[`03-zero-cost-data-pipeline.md`](./03-zero-cost-data-pipeline.md)** — **嚴格零月費資料源與資料管線設計**  
   盤點台股（TWSE/TPEx/TAIFEX/MOPS/FinMind）、美股與總經（yfinance/FRED/SEC EDGAR）及新聞（官方 RSS + Google Search Grounding）的零月費接法、速率限制、多層 Fallback 備援與去重快取機制。
4. **[`04-turbulence-scoring-and-guardrails.md`](./04-turbulence-scoring-and-guardrails.md)** — **市場動盪分級模型與反幻覺風控機制**  
   設計「動盪風險指數（TSI 0–100）」與 **L0–L4 五級預警標準**、美台傳導路徑矩陣、防洗版冷卻邏輯，以及三道防幻覺閘門與每週回測評估框架。
5. **[`05-report-and-alert-templates.md`](./05-report-and-alert-templates.md)** — **日報、動盪警訊與推播卡片標準範本**  
   提供盤前早報、盤後籌碼總結（均內嵌三級距策略表）、L3/L4 突發動盪警訊、Discord/Telegram 雙段推播卡片模板，以及完整擬真結構示範（標明為模擬範例數據）。
6. **[`06-deployment-roadmap-and-budget.md`](./06-deployment-roadmap-and-budget.md)** — **GitHub Actions 部署架構、成本精算與分期實作藍圖**  
   包含 GitHub Actions 排程 YAML 藍圖（含每週紙上追蹤）、夏／冬令時差與 Cron Jitter 解法、免費額度與 Gemini API Token 精算，以及 4 階段敏捷開發里程碑與驗收清單。
7. **[`07-budget-strategy-protocol.md`](./07-budget-strategy-protocol.md)** — **預算內投資策略制定規範與紙上績效追蹤**  
   專章定義 A8 策略規劃師規範、台股零股／整張與手續費確定性試算公式、**綜合可行性評分（0–100）** 模型、三級距（3 萬／20 萬／100 萬）推播防截斷規格，以及每週自動紙上績效回饋閉環。

---

## 五、核心設計亮點與風險控管承諾

1. **「確定性資料與預算計算」與「LLM 語意推論」徹底解耦**  
   所有漲跌幅、ADR 溢折價、三大法人累計買賣超，乃至於 3 萬／20 萬／100 萬各級距的精確可買股數與手續費，皆由 Python 確定性工具精算，LLM 嚴禁心算或捏造行情數字。
2. **嚴格零月費資料源 ＋ 極致 Token 成本優化**  
   透過「關鍵字與數值異動前置過濾（Python）」→「`gemini-2.5-flash` 平行抽取」→「僅關鍵合成與策略規劃使用 `gemini-2.5-pro`」，在零付費資料源條件下維持高穩定度與極低 LLM 費用（預估每月 API 成本約 **US\$0–\$7** 區間，視免費額度與使用量而定）。
3. **針對台灣投資人痛點特化**  
   完整納入「費半／TSM ADR → 台股開盤跳空幅度估算」、「外資台指期淨空單與現貨同步／背離判讀」、「小資零股手續費效率與大額整張分批配置」以及「台灣交易日曆與颱風休市防呆」。
4. **反洗版、反幻覺與紙上績效自進化**  
   重大動盪哨兵設有事件指紋去重與 4 小時冷卻期；每份報告與策略皆須通過 A6 數值／預算／禁令查核，並透過每週紙上績效追蹤（Paper Tracking）持續校準可行性評分權重。

---

> **免責聲明**：本專案所設計之 AI 團隊產出內容僅供財經新聞整理、總體風險追蹤與投資研究參考，不構成任何形式之證券投資建議、買賣邀約或獲利保證。金融市場存在劇烈波動風險，任何交易決策仍應由使用者獨立判斷並自負盈虧。
