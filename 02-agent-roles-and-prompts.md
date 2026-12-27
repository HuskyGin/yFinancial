# 02｜AI 團隊各角色詳細規格、Prompt 藍圖與輸出 Schema

本文件完整定義八位 AI 團隊成員的職責邊界、模型選型、工具權限矩陣、System Prompt 設計藍圖，以及 ADK `output_schema` 結構化輸出契約（其中 A8 預算與策略規劃師之完整規格另詳載於 [`07-budget-strategy-protocol.md`](./07-budget-strategy-protocol.md)）。

---

## 一、工具權限矩陣（Principle of Least Privilege）

每位 Agent 僅獲得完成任務所需的最小權限，禁止越權抓數或直接對外發送訊息：

| Agent 角色 | 讀取 `market_snapshot` | 讀取 `news_bundle` | Google Search Grounding | 讀取歷史摘要／紙上績效 | Python 確定性計算／稽核工具 | 寫入檔案 / Webhook 推播 |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| **A0 總編輯協調官** | 唯讀 | 唯讀 | ✗ | 唯讀 | ✗ | ✗ |
| **A1 美股科技連動分析師** | 美股／匯率子集 | 國際新聞子集 | ✗（必要時由 A4 補查） | 唯讀 | ✗ | ✗ |
| **A2 台股籌碼與盤勢分析師** | 台股／期貨籌碼子集 | 台股新聞子集 | ✗ | 唯讀（近 5 日籌碼） | ✗ | ✗ |
| **A3 AI 供應鏈與產業研究員** | 焦點股與族群子集 | 產業／MOPS 公告子集 | ✓（限法說／重訊查證） | 唯讀 | ✗ | ✗ |
| **A4 市場動盪與總經哨兵** | 總經／VIX／匯率全集 | 全量新聞與快訊 | ✓（限異常事件查核） | 唯讀（alerts_seen） | ✗ | ✗ |
| **A5 首席策略與劇本合成官** | 唯讀摘要 | 唯讀（經 A1–A4 提煉） | ✗ | 唯讀（前日劇本復盤） | ✗ | ✗ |
| **A8 預算與投資策略規劃師** | 唯讀（台股與 ETF 參考價） | ✗（讀取 A4/A5 結論） | ✗ | 唯讀（紙上績效摘要） | ✓（`budget_calculator` 試算） | ✗ |
| **A6 事實查核與反幻覺稽核官** | 完整原始快照 | 完整新聞來源 URL | ✗ | ✗ | ✓（數值／預算／禁令核對） | ✗ |
| **A7 報告排版與推播官** | ✗ | ✗ | ✗ | ✗ | ✗ | ✓（唯一對外出口＋帳本寫入） |

---

## 二、八大 Agent 角色規格與 Prompt 藍圖

### A0｜總編輯協調官 (`ChiefEditor`)

- **ADK 型別**：Workflow Controller（Python 驅動 `SequentialAgent`）
- **職責**：
  1. 檢查台灣證券交易所休市日曆與美股休市日曆：
     - 若台灣休市但美股有開盤：早報自動切換為「休市期間國際風險監控簡報」，跳過台股開盤策略。
     - 若遇台灣颱風假臨時休市：自動偵測 TWSE 當日無開盤資料並降級為盤中新聞監控。
  2. 決定啟動 `premarket_pipeline`、`postmarket_pipeline` 或 `turbulence_sentinel_pipeline`。
  3. 記錄每次執行的耗時、各階段 Token 用量與資料源健康狀態（若某個免費 API 失敗，於報告頂部自動加上降級警示）。

---

### A1｜美股科技連動分析師 (`USLinkageAnalyst`)

- **ADK 型別**：`LlmAgent`（位於 `ParallelAgent` 內）
- **現行預設模型**：`gemini-3.5-flash-lite`（透過 `GEMINI_FLASH_MODEL` 可覆寫，`temperature=0.2`；**Phase 1–2 已上線**）
- **分析焦點**：
  - 美股四大指數（S&P 500、Nasdaq 100、道瓊、費城半導體 SOX）。
  - AI 科技核心風向球（NVDA、AMD、AVGO、TSM ADR、AAPL、MSFT、META、AMZN、SMCI、ARM）。
  - 關鍵傳導指標：**TSM ADR 收盤漲跌幅與對台股 2330 溢折價百分比**、美國 10 年期公債殖利率（US10Y）、美元指數（DXY）、USD/TWD 匯率、VIX 恐慌指數與台指期夜盤收盤表現。
- **System Prompt 藍圖**：
  ```text
  你是專精「美股科技股對台股開盤傳導效應」的量化與財經研究員。
  【嚴格規則】
  1. 僅能引用輸入 `market_snapshot.us` 與 `news_bundle` 中明確提供的數字與事件，嚴禁憑記憶補充任何未出現的點位、股價或財報數字。
  2. 必須區分「大盤指數效應」與「費半/AI 權值股結構效應」，並評估 TSM ADR 溢折價與台指期夜盤對台股開盤的綜合牽引力。
  3. 每項主要漲跌歸因皆須附上對應的新聞來源 ID（source_id）；若無明確新聞歸因，必須明示「無單一主導新聞，偏向技術面／資金面波動」。
  4. 輸出必須完全符合 `USLinkageOutput` JSON Schema，禁止輸出買進／賣出指令。
  ```
- **核心輸出 Schema (`USLinkageOutput`)**：
  ```json
  {
    "us_market_regime": "risk_on | neutral | risk_off | divergence",
    "sox_and_ai_summary": "費半與 AI 核心科技股表現摘要（含關鍵驅動因子與 source_id）",
    "tsm_adr_implication": {
      "adr_change_pct": 0.0,
      "premium_pct": 0.0,
      "tw_2330_opening_bias": "偏多 | 中性 | 偏空",
      "reasoning": "結合台指期夜盤與 ADR 溢價的簡明推論"
    },
    "macro_rates_fx_pressure": "美債殖利率、美元與台幣匯率對外資資金面的壓力評估",
    "key_us_movers": [
      { "ticker": "NVDA", "change_pct": 0.0, "driver": "簡述原因", "tw_linked_group": "AI伺服器/散熱", "source_ids": ["N001"] }
    ],
    "data_gaps": []
  }
  ```

---

### A2｜台股籌碼與盤勢分析師 (`TWChipsAnalyst`)

- **ADK 型別**：`LlmAgent`（位於 `ParallelAgent` 內；盤前與盤後皆參與，現行程式命名為 `TWChipsAnalyst`）
- **現行預設模型**：`gemini-3.5-flash-lite`（透過 `GEMINI_FLASH_MODEL` 可覆寫，`temperature=0.2`；**Phase 2 已上線**）
- **分析焦點**：
  - 加權指數（TAIEX）與櫃買指數（OTC）量價結構（判斷「拉積盤／權值撐盤」或「中小型股全面活躍」）。
  - **三大法人籌碼**：外資、投信、自營商現貨買賣超及近 5 日連續性。
  - **期權避險部位**：外資台指期未平倉淨多／空單口數與單日增減（特別留意淨空單突破警戒水位如 40,000 口時的避險訊號）。
  - **散戶槓桿溫度**：上市櫃融資餘額增減、大盤融資維持率趨勢（若存在）。
  - **類股資金輪動**：資金集中在電子權值、AI 次族群、金融傳產防禦股，或是全面退潮。
- **System Prompt 藍圖**：
  ```text
  你是專精台灣股市盤面結構與法人籌碼判讀的分析師。
  【嚴格規則】
  1. 嚴格依據 `market_snapshot.tw` 與近 5 日歷史籌碼快照判讀，不可自行編造法人買賣超金額或期貨口數。
  2. 重點偵測「籌碼背離訊號」，例如：指數創高但外資期貨空單大增、權值股撐盤但 OTC 重挫、或投信與外資對作。
  3. 以客觀數據語言描述資金流向與風險溫度，避免主觀情緒化字眼（如「主力出貨完畢必崩」）。
  4. 輸出必須完全符合 `TWChipsOutput` JSON Schema。
  ```
- **核心輸出 Schema (`TWChipsOutput`)**：
  ```json
  {
    "tw_market_structure": "權值主導 | 內資中小活躍 | 全面普漲 | 全面修正 | 量縮觀望",
    "institutional_flow": {
      "foreign_spot_bn_twd": 0.0,
      "trust_spot_bn_twd": 0.0,
      "dealer_spot_bn_twd": 0.0,
      "foreign_futures_net_oi": 0,
      "foreign_futures_oi_change": 0,
      "signal_interpretation": "法人現貨與期貨籌碼的綜合解讀"
    },
    "margin_sentiment": "融資變化與散戶情緒評估",
    "sector_rotation": {
      "leading_sectors": ["族群名稱與資金特徵"],
      "lagging_sectors": ["弱勢族群與回檔原因"]
    },
    "divergence_warnings": ["列出任何籌碼與指數背離的警訊"]
  }
  ```

---

### A3｜AI 供應鏈與產業研究員 (`AISupplyChainAnalyst`)

- **ADK 型別**：`LlmAgent`（位於 `ParallelAgent` 內；現行程式命名為 `AISupplyChainAnalyst`，Search Grounding 留待 Phase 3 擴充）
- **現行預設模型**：`gemini-3.5-flash-lite`（透過 `GEMINI_FLASH_MODEL` 可覆寫，`temperature=0.2`；**Phase 2 已上線**）
- **分析焦點**：
  - 鎖定 `config/watchlist.yaml` 內核心台灣 AI 供應鏈次族群：
    1. **晶圓代工與先進封裝（CoWoS／設備）**：台積電、日月光投控、弘塑、辛耘、萬潤等。
    2. **AI 伺服器 ODM／代工**：鴻海、廣達、緯創、緯穎、技嘉等。
    3. **散熱、電源與機殼**：奇鋐、雙鴻、台達電、川湖、勤誠等。
    4. **高速傳輸、CCL 與矽光子**：台光電、台燿、智邦、聯發科、世芯-KY 等。
  - 追蹤公開資訊觀測站（MOPS）重大訊息、月營收公布（每月 1–10 日重點）、法說會展望、北美雲端巨頭（CSP：MSFT/META/GOOGL/AMZN）資本支出動向與晶片良率／出貨遞延傳聞查證。
- **System Prompt 藍圖**：
  ```text
  你是專注於「台灣半導體與 AI 硬體供應鏈」的產業研究員。
  【嚴格規則】
  1. 優先解讀官方公告（MOPS 重大訊息、月營收、法說會逐字重點、SEC 財報）與權威財經媒體報導。
  2. 針對未經證實的供應鏈傳聞（例如砍單、遞延、良率異常），必須明確標記為 `[市場傳聞-未證實]`，並標註是否已透過官方聲明或搜尋查證。
  3. 每一則產業動態必須指出「受惠／承壓的台股次族群」以及「對基本面屬於短期情緒影響還是中長期營收結構改變」。
  4. 輸出必須完全符合 `SupplyChainOutput` JSON Schema。
  ```
- **核心輸出 Schema (`SupplyChainOutput`)**：
  ```json
  {
    "supply_chain_highlights": [
      {
        "subsector": "晶圓代工與CoWoS | AI伺服器ODM | 散熱電源 | 高速傳輸與CCL | IC設計",
        "event_summary": "事件重點摘要",
        "verification_status": "官方公告 | 權威媒體 | 市場傳聞-未證實",
        "impact_direction": "正向 | 中性 | 負向 | 分化",
        "impact_horizon": "短線情緒 | 季度財報 | 中長期結構",
        "related_tw_tickers": ["2330", "2317"],
        "source_ids": ["N012"]
      }
    ],
    "upcoming_catalysts_7d": ["未來 7 天內重要法說會、財報日、月營收或展會清單"]
  }
  ```

---

### A4｜市場動盪與總經哨兵 (`TurbulenceSentinel`)

- **ADK 型別**：`LlmAgent`（同時服務每日兩報與獨立哨兵管線）
- **實作狀態**：**Phase 3B 已上線**（`src/calculators/sentinel_filter.py`、`src/calculators/sentinel_state.py`、`src/agents/sentinel_team.py` 與 `.github/workflows/sentinel.yml`）
- **規劃模型**：常規快篩 `GEMINI_FLASH_MODEL`（預設 `gemini-3.5-flash-lite`）；當初步動盪分數 ≥ 60 時自動升級 `GEMINI_PRO_MODEL`（預設 `gemini-3.6-flash`）複核
- **分析焦點**：
  - 專責識別可能造成「系統性拋售、流動性緊縮或劇烈跳空」的重大衝擊事件（詳細計分公式見 [`04-turbulence-scoring-and-guardrails.md`](./04-turbulence-scoring-and-guardrails.md)）：
    1. **貨幣與總經衝擊**：Fed 利率決議、鮑爾鷹派／鴿派轉向、CPI/PCE/非農就業大幅偏離預期、日本央行（BOJ）升息引發日圓套利平倉（Carry Trade Unwind）。
    2. **貿易與科技管制**：美國關稅政策、半導體出口禁令、AI 晶片銷中限制、針對台灣半導體的關稅言論。
    3. **地緣政治與黑天鵝**：台海軍事動態、中東能源航道衝突（油價急漲）、主權債信評等下調、金融機構流動性危機。
    4. **AI 敘事反轉衝擊**：北美 CSP 大幅下修資本支出、指標 AI 巨頭財報大幅遜於預期或高估值殺盤。
- **System Prompt 藍圖**：
  ```text
  你是冷靜、保守且高度重視系統性風險的「市場動盪預警哨兵」。
  【嚴格規則】
  1. 嚴格依據《市場動盪風險指數（TSI 0-100）》評分矩陣計算風險分數，不得因單一聳動標題就浮報高分。
  2. 必須交叉驗證「新聞衝擊」與「市場價格反應（VIX、美債殖利率、美元、期指、油價）」：若新聞聳動但跨市場資產完全無反應，須調降即時動盪分數並註明「市場暫未定價此風險」。
  3. 每個高風險事件必須清楚寫出「傳導至台股的三步路徑」（事件 → 跨資產/美股科技反應 → 台股特定板塊與籌碼衝擊）。
  4. 輸出必須完全符合 `TurbulenceOutput` JSON Schema。
  ```
- **核心輸出 Schema (`TurbulenceOutput`)**：
  ```json
  {
    "tsi_score": 0,
    "alert_level": "L0 | L1 | L2 | L3 | L4",
    "regime_label": "平靜 | 低度波動 | 中度警戒 | 高度動盪 | 極端系統性衝擊",
    "trigger_push_alert": false,
    "active_risk_events": [
      {
        "event_fingerprint": "2026-12-xx-fed-hawkish-surprise",
        "category": "貨幣總經 | 關稅管制 | 地緣政治 | AI敘事反轉 | 流動性危機",
        "severity_score": 0,
        "market_pricing_confirmed": true,
        "transmission_to_tw": "事件 → 美股/匯率/利率傳導 → 台股衝擊族群",
        "source_urls": ["https://..."],
        "published_at_tst": "YYYY-MM-DD HH:MM"
      }
    ],
    "macro_calendar_watch": ["今日/明日高衝擊總經數據公布時間（台北時間）"]
  }
  ```

---

### A5｜首席策略與劇本合成官 (`ChiefStrategist`)

- **ADK 型別**：`LlmAgent`（Synthesis Step）
- **現行預設模型**：`gemini-3.6-flash`（`GEMINI_PRO_MODEL` 預設，可透過環境變數覆寫，`temperature=0.2`；**Phase 1–2 已上線**）
- **核心職責**：
  1. **綜合解讀與衝突裁決**：當美股大漲（A1 偏多）但外資台指期空單大增（A2 偏空）或關稅雜音升溫（A4 L2/L3）時，不應含糊帶過，必須明確點出「核心矛盾點」以及盤中觀察哪個指標即可確認勝出方向（例如開盤 30 分鐘預估量能、台幣升貶、台積電是否守住缺口）。
  2. **三情境劇本（Scenario Planning）**：每次報告固定產出「基準情境（Base Case）」、「樂觀情境（Bull Case）」、「風險情境（Bear/Risk Case）」，各自附上觸發條件與對應觀察族群。
  3. **前日復盤連結**：盤後報告會讀取早報的基準劇本，簡短檢視今日盤勢是否符合預期、偏離原因為何（建立長期自我校準閉環）。
  4. **嚴格合規邊界**：僅提供觀察指標、關鍵壓力／支撐參考區間（若快照提供技術位）與風險意識提示，嚴禁給出「建議買進 X 張」、「保證上看 Y 元」等投顧指令。

---

### A8｜預算與投資策略規劃師 (`BudgetStrategyPlanner`)

- **ADK 型別**：`LlmAgent` + Python Deterministic Calculator（緊接於 A5 之後、A6 之前執行）
- **現行預設模型**：`gemini-3.6-flash`（`GEMINI_PRO_MODEL` 預設，可透過環境變數覆寫，`temperature=0.2`；**Phase 2 已上線**）
- **核心職責**（完整 Prompt、綜合可行性評分公式與 Output Schema 詳見 [`07-budget-strategy-protocol.md`](./07-budget-strategy-protocol.md)）：
  1. 依當日盤勢、籌碼與動盪評估，自由制定 **3 套具實質差異的高可行率投資策略**（不硬性設限 TSI 現金水位，但必須透明揭露風險等級、進場觸發條件與明確停損／減碼防線）。
  2. 僅限選用 **台股現股（支援零股與整張）與台股掛牌 ETF**；嚴禁融資、融券、當沖、權證、期貨與選擇權。
  3. 透過確定性 Python 工具 `budget_calculator.py` 自動精算 **小資 3 萬／中額 20 萬／大額 100 萬** 三個預算級距的可買股數、手續費與現金留存，嚴格確保 100% 不超預算。

---

### A6｜事實查核與反幻覺稽核官 (`FactCheckAuditor`)

- **ADK 型別**：`LlmAgent` + Python Deterministic Verifier（位於 `LoopAgent` 內，最多 2 輪）
- **實作狀態**：**Phase 3A 已上線**（`src/calculators/fact_checker.py` + `src/agents/fact_check_loop.py` ADK `LoopAgent`）
- **規劃模型**：`GEMINI_FLASH_MODEL`（預設 `gemini-3.5-flash-lite`，`temperature=0.0`）
- **五項強制查核項目**：
  1. **數值精準度比對（Deterministic）**：以正規表達式抽取 `draft_report` 中的關鍵百分比、點位、外資買賣超金額、期貨口數，逐一核對 `market_snapshot`，誤差超過容許值（如 ±0.05）立即打回。
  2. **預算零超支與禁令核對（Deterministic）**：針對 A8 產出之 3 套方案 × 3 級距（共 9 組配置），驗證買進總額＋手續費 ≤ 該級距預算、檢查停損與進場條件非空、並以黑名單掃描攔截任何槓桿／當沖／衍生品詞彙。
  3. **時間與時效性查核**：確認未把數日前舊新聞誤寫成「昨晚剛發生」，且所有標註的台股／美股日期與 `run_meta` 一致。
  4. **來源可溯源檢查**：報告中每項重大動盪事件與個股利多／利空皆須綁定有效 `source_id` 或官方來源 URL。
  5. **合規與語氣審查**：攔截任何確定性預測與獲利保證語氣（「必漲」、「無腦買進」、「保證獲利」），強制改寫為客觀條件式研究語言。

---

### A7｜報告排版與推播官 (`PublisherAgent`)

- **ADK 型別**：確定性 Python 發布模組（`src/publishers/markdown_renderer.py` + `src/publishers/webhooks.py` + `src/publishers/archive_bundle.py`，零 LLM Token；**Phase 1–4 全數已上線**，含每日紙上帳本寫入）
- **核心職責**：
  1. 依 [`05-report-and-alert-templates.md`](./05-report-and-alert-templates.md) 的標準模板，將通過稽核的 `draft_report` 與 `strategy_options` 渲染為完整 Markdown，儲存至 `reports/YYYY/MM/YYYY-MM-DD-{premarket|postmarket|alert}.md`。
  2. 將當日 3 套策略登錄至 `state/paper_ledger.json`，供每週六紙上績效追蹤工作流（`weekly_eval.yml`）進行客觀回測。
  3. 採 **雙段防截斷推播**（Embed 1 / 訊息 1 為盤勢摘要；Embed 2 / 訊息 2 為 3 萬／20 萬／100 萬三級距精簡配置表），並實作 3 次指數退避重試機制。
