# 05｜日報、動盪警訊與推播卡片標準範本

本文件定義 A7（報告排版與推播官）所使用的標準 Markdown 歸檔格式與通訊軟體推播卡片模板，確保每日閱讀體驗高度一致、重點 30 秒可掃讀，並兼顧深度研究的溯源需求。

---

## 一、檔名與歸檔路徑規範

所有產出皆自動提交至 Git 儲存庫，方便全文檢索與歷史回溯：

- **盤前早報（07:20 TST 排程觸發，目標 07:30 前送達）**：`reports/YYYY/MM/YYYY-MM-DD-premarket.md`
- **盤後總結（16:25 TST）**：`reports/YYYY/MM/YYYY-MM-DD-postmarket.md`
- **重大動盪即時警訊（L3/L4）**：`reports/alerts/YYYY/MM/YYYY-MM-DD-HHMM-L{3|4}-{slug}.md`

---

## 二、盤前美股連動早報範本（07:20 排程／07:30 TST）

````markdown
# 台股盤前美股連動早報｜{{ trade_date_tst }}

> **動盪風險燈號**：{{ alert_emoji }} **{{ alert_level }} {{ regime_label }}**（TSI：{{ tsi_score }} / 100）  
> **產出時間**：{{ generated_at_tst }} (TST)｜**資料健康狀態**：{{ data_health_status }}  
> **稽核狀態**：{{ audit_badge }}（數值核對通過 / 來源已綁定）

---

## 一、30 秒核心摘要（Executive TL;DR）
- **隔夜美股定調**：{{ one_line_us_summary }}
- **台股開盤牽引**：{{ one_line_tw_opening_bias }}
- **今日最大變數／訊號衝突**：{{ key_conflict_or_watchpoint }}

---

## 二、美股科技權值與跨市場快照（唯一權威數值表）

| 指標 / 標的 | 最新收盤 | 單日漲跌 | 關鍵備註 / 異常旗標 |
|---|---:|---:|---|
| S&P 500 (`^GSPC`) | {{ sp500.close }} | {{ sp500.chg_pct }} | {{ sp500.flag }} |
| Nasdaq 100 (`^IXIC`) | {{ nasdaq.close }} | {{ nasdaq.chg_pct }} | {{ nasdaq.flag }} |
| 費城半導體 (`^SOX`) | {{ sox.close }} | {{ sox.chg_pct }} | {{ sox.flag }} |
| 台積電 ADR (`TSM`) | {{ tsm.close }} | {{ tsm.chg_pct }} | 折合台幣約 {{ tsm.twd_equiv }} 元（溢折價 {{ tsm.premium_pct }}） |
| 台指期夜盤 (`TX_NIGHT`) | {{ tx_night.close }} | {{ tx_night.chg_pts }} 點 | 對照昨日加權收盤 |
| 輝達 (`NVDA`) | {{ nvda.close }} | {{ nvda.chg_pct }} | AI 伺服器／散熱風向球 |
| 美 10 年債殖利率 (`US10Y`) | {{ us10y.close }}% | {{ us10y.chg_bp }} bps | 科技股估值壓力指標 |
| 恐慌指數 (`VIX`) / 匯率 (`USD/TWD`) | {{ vix.close }} / {{ usdtwd.close }} | {{ vix.chg_pct }} / {{ usdtwd.chg_pct }} | 外資避險與匯兌溫度 |

---

## 三、美股連動與 AI 供應鏈重點解讀
1. **費半與 AI 龍頭歸因**：{{ sox_and_ai_analysis }}（來源：`[N001]`）
2. **台廠 AI 供應鏈焦點**（晶圓代工／CoWoS／ODM／散熱／高速傳輸）：
   - {{ supply_chain_bullet_1 }}（狀態：`官方公告`｜來源：`[N004]`）
   - {{ supply_chain_bullet_2 }}（狀態：`市場傳聞-未證實`｜來源：`[N007]`）
3. **前日台股籌碼與融資基準回顧**（含晚間最新融資變化）：
   - 外資現貨 {{ prev_foreign_spot }} 億｜外資台指期未平倉淨口數 {{ prev_foreign_futures_oi }} 口｜上市融資增減 {{ prev_margin_chg }} 億。

---

## 四、市場動盪監控與今日總經行事曆
- **主要風險事件追蹤**：{{ active_risk_summary }}
- **今日高衝擊事件時間表（台北時間）**：
  - {{ macro_event_1 }}
  - {{ macro_event_2 }}

---

## 五、今日台股三情境劇本與觀察清單（純研究輔助）

| 情境 | 盤中觸發條件 | 潛在盤勢特徵 | 建議重點觀察指標／族群 |
|---|---|---|---|
| **基準情境 (Base)** | {{ base_trigger }} | {{ base_behavior }} | {{ base_watch }} |
| **樂觀情境 (Bull)** | {{ bull_trigger }} | {{ bull_behavior }} | {{ bull_watch }} |
| **風險情境 (Bear)** | {{ bear_trigger }} | {{ bear_behavior }} | {{ bear_watch }} |

---

## 六、今日預算內 3 套投資策略方案（A8 規劃｜3 萬／20 萬／100 萬）

> 僅限台股現股（零股／整張）與台股掛牌 ETF；嚴禁槓桿、當沖與衍生品。所有股數與手續費均經 Python 試算器核對零超支。

### 方案 1：{{ strat_1.name }}（綜合可行性：{{ strat_1.feasibility_score.total }}/100｜風險等級：{{ strat_1.risk_level }}）
- **核心邏輯與可行性依據**：{{ strat_1.feasibility_score.rationale }}（F1 趨勢籌碼 {{ strat_1.f1 }}/35、F2 風報比 {{ strat_1.f2 }}/25、F3 流動性費用 {{ strat_1.f3 }}/20、F4 動盪適配 {{ strat_1.f4 }}/20）
- **進場觸發條件**：{{ strat_1.entry_trigger }}
- **停損／減碼防線**：{{ strat_1.stop_loss_rule }}｜**策略失效條件**：{{ strat_1.invalidation_condition }}

| 預算級距 | 配置明細（標的 / 股數 / 參考價） | 預估投入 + 手續費 | 現金留存 |
|---|---|---:|---:|
| **小資 3 萬** | {{ strat_1.tier_30k_summary }} | {{ strat_1.tier_30k_cost }} | {{ strat_1.tier_30k_cash }} |
| **中額 20 萬** | {{ strat_1.tier_200k_summary }} | {{ strat_1.tier_200k_cost }} | {{ strat_1.tier_200k_cash }} |
| **大額 100 萬** | {{ strat_1.tier_1000k_summary }} | {{ strat_1.tier_1000k_cost }} | {{ strat_1.tier_1000k_cash }} |

> （方案 2、方案 3 依相同表格結構按可行性評分由高至低展開）

---

## 七、資料來源索引與免責聲明
- `[N001]` [{{ news_title_1 }}]({{ news_url_1 }})（{{ news_source_1 }}，{{ news_time_tst_1 }}）
- *免責聲明：本報告與策略配置由自動化 AI 團隊彙整公開資料模擬生成，僅供財經研究參考，不構成任何投資建議、獲利保證或買賣依據。*
````

---

## 三、盤後台股籌碼總結範本（16:25 TST）

````markdown
# 台股盤後籌碼與族群總結｜{{ trade_date_tst }}

> **動盪風險燈號**：{{ alert_emoji }} **{{ alert_level }} {{ regime_label }}**（TSI：{{ tsi_score }} / 100）  
> **盤勢定調**：{{ tw_market_structure }}｜**早報劇本對照**：{{ morning_scenario_hit }}

---

## 一、大盤與法人籌碼快照

| 項目 | 今日數值 | 單日變動 / 近 5 日趨勢 | 解讀 |
|---|---:|---:|---|
| 加權指數 (`TAIEX`) | {{ taiex.close }} | {{ taiex.chg_pts }} 點 ({{ taiex.chg_pct }}) | 成交值 {{ taiex.turnover_bn }} 億（量比 {{ taiex.vol_ratio }}x） |
| 櫃買指數 (`OTC`) | {{ otc.close }} | {{ otc.chg_pct }} | 中小型股強弱對照 |
| 外資現貨 | {{ foreign.spot_bn }} 億 | 近 5 日累計 {{ foreign.spot_5d_bn }} 億 | {{ foreign.spot_note }} |
| 投信現貨 | {{ trust.spot_bn }} 億 | 近 5 日累計 {{ trust.spot_5d_bn }} 億 | {{ trust.spot_note }} |
| 自營商現貨 | {{ dealer.spot_bn }} 億 | 自行 {{ dealer.prop_bn }} / 避險 {{ dealer.hedge_bn }} | {{ dealer.note }} |
| 外資台指期未平倉 | {{ foreign.futures_oi }} 口 | 單日增減 {{ foreign.futures_chg }} 口 | {{ foreign.futures_signal }} |

---

## 二、早報劇本復盤與籌碼背離警訊
- **早報劇本驗證**：{{ postmarket_review_vs_premarket }}
- **籌碼與結構背離提醒**：{{ divergence_warnings_list }}

---

## 三、族群資金輪動與 AI 供應鏈收盤焦點
- **強勢領漲族群**：{{ leading_sectors }}
- **弱勢修正族群**：{{ lagging_sectors }}
- **盤後重要重訊／法說／月營收動態**：{{ after_hours_mops_highlights }}

---

## 四、今夜美股觀察重點（盤前電子盤與總經預告）
- 美股電子盤期貨（`NQ=F` / `ES=F`）初覽與今夜美國關鍵數據／財報提醒：{{ tonight_us_watch }}

---

## 五、下個交易日預算內 3 套策略預備方案（A8 規劃｜3 萬／20 萬／100 萬）
> 採與盤前早報相同之 3 套方案 × 三級距配置表結構（含綜合可行性評分 0–100、風險等級、進場觸發條件、停損防線與精確股數試算），並同步登錄至 `state/paper_ledger.json` 供每週紙上績效追蹤。
````

---

## 四、重大動盪即時警訊範本（L3 🟠 / L4 🔴）

````markdown
# {{ alert_emoji }} 【市場動盪即時警訊｜{{ alert_level }}】{{ headline }}

- **觸發時間**：{{ detected_at_tst }} (TST)
- **動盪風險指數 (TSI)**：**{{ tsi_score }} / 100**（{{ regime_label }}）
- **事件分類**：{{ category }}｜**證實程度**：{{ verification_status }}
- **跨市場價格驗證**：{{ market_pricing_confirmation }}

## 1. 發生了什麼事（事實摘要）
{{ verified_fact_summary }}

## 2. 傳導至台股的三步路徑
1. **國際跨資產反應**：{{ step1_global }}
2. **美股科技與匯率連動**：{{ step2_us_tech_fx }}
3. **台股受衝擊／相對避險族群**：{{ step3_tw_impact }}

## 3. 接下來 24 小時關鍵觀察指標
- {{ watch_metric_1 }}
- {{ watch_metric_2 }}

## 4. 原始權威來源
- [{{ source_title }}]({{ source_url }})（發布於 {{ published_at_tst }}）
````

---

## 五、Discord Embed 與 Telegram 雙段防截斷推播規範

為同時滿足「30 秒快速掌握盤勢」與「手機直接檢視 3 萬／20 萬／100 萬三套策略配置」，每次日報推播固定採 **雙段推播（2 個 Embed 或 2 則訊息）**，確保絕不觸發字元上限截斷：

### 5.1 Discord Webhook 多 Embed 結構
- **Embed 1（盤勢與動盪摘要）**：邊框顏色依 TSI 自動映射（`L0 綠 #2ECC71`、`L1 藍 #3498DB`、`L2 黃 #F1C40F`、`L3 橘 #E67E22`、`L4 紅 #E74C3C`），最多 5 個 Field。
- **Embed 2（預算內 3 套策略三級距卡片）**：使用獨立 Embed（若字數接近上限自動拆成 3 個子 Embed），呈現每套方案的可行率、風險等級、進出場條件與 3 萬／20 萬／100 萬單行精簡配置。

### 5.2 Telegram Bot 雙則推播結構（HTML / MarkdownV2）

**第 1 則：盤勢與連動摘要**
```text
🟡【台股盤前早報｜YYYY-MM-DD】TSI: 48 (L2 中度警戒)

📌 一句話定調
<30 字內核心結論>

📊 關鍵連動快照
• 費半 SOX：+X.XX%｜NVDA：+X.XX%
• TSM ADR：+X.XX%（溢價 XX.X%）｜台指期夜盤：+XXX 點
• US10Y：X.XX%｜VIX：XX.X｜USD/TWD：XX.XX

⚠️ 今日最大變數與觀察
1. <衝突點或風險事件>
2. <AI 供應鏈重點>

🧭 基準劇本：<一句話描述盤勢與觀察指標>
```

**第 2 則：預算內 3 套策略精簡配置表（3 萬／20 萬／100 萬）**
```text
💼【今日預算內 3 套策略選項｜現股與 ETF】

🥇 方案 1：權值核心分批佈局｜可行率 85 分｜風險：低-中
• 進場：開盤 15 分鐘不破前低量穩｜停損：跌破 10 日線或 -4%
• 3萬：0050 (100股) + 現金 約34%
• 20萬：0050 (500股) + 2330 (50股) + 現金 約25%
• 100萬：0050 (2張) + 2330 (300股) + 00891 (8張) + 現金 約20%

🥈 方案 2：AI 供應鏈右側順勢｜可行率 78 分｜風險：中-高
• 進場：族群帶量突破早盤高點｜停損：單筆 -5% 嚴格執行
• 3萬：00891 (1張) + 現金 約35%
• 20萬：2317 (500股) + 2382 (200股) + 現金 約22%
• 100萬：2317 (2張) + 2382 (1張) + 3017 (200股) + 現金 約18%

🥉 方案 3：防禦高息＋現金待機｜可行率 74 分｜風險：低
• 進場：不追開高，僅於回測平盤分批｜停損：系統性跌破季線減碼
• 3萬：00878 (500股) + 現金 約60%
• 20萬：00878 (3張) + 美債ETF (1張) + 現金 約50%
• 100萬：00878 (12張) + 美債ETF (6張) + 現金 約48%

🔗 完整報告與詳細股數試算：<GitHub Blob URL>
⚠️ 純研究模擬非投資建議，不含自動下單。
```

---

## 六、擬真結構示範範例（虛構模擬數據，僅供版面驗證）

> **⚠️ 重要聲明**：以下範例中的所有日期、指數點位、股價、股數、漲跌幅與新聞事件皆為 **虛構模擬數據（Mock Example）**，僅用來預覽最終系統產出的語氣、精細度與資訊密度，並非任何真實市場行情或投資建議。

```markdown
# 台股盤前美股連動早報｜2026-XX-XX（模擬示範）

> **動盪風險燈號**：🟡 **L2 中度警戒**（TSI：48 / 100）  
> **產出時間**：2026-XX-XX 07:31 (TST)｜**資料健康狀態**：🟢 全部來源正常  
> **稽核狀態**：✅ A6 事實查核與 9 組預算試算全數通過（第 1 輪即通過）

## 一、30 秒核心摘要
- **隔夜美股定調**：雲端巨頭資本支出展望穩健帶動費半反彈 +1.85%，但 10 年期美債殖利率同步走高至 4.42%，壓抑盤尾漲幅。
- **台股開盤牽引**：TSM ADR 上漲 +2.10%（溢價約 14.2%）且台指期夜盤上漲 +165 點，開盤偏向跳空開高，由權值電子與 AI 伺服器領軍。
- **今日最大變數／訊號衝突**：隔夜美股偏多，但前日外資台指期未平倉淨空單已增至 -41,200 口，留意開高後是否出現獲利了結與外資逢高調節。

## 二、今日預算內策略首選範例（模擬示範）
### 方案 1：權值核心分批佈局（綜合可行性：85/100｜風險等級：低-中）
- **進場觸發條件**：早盤不追跳空高點，待開盤 15–30 分鐘量能未爆量收黑、且守住開盤缺口一半以上分批進場。
- **停損／減碼防線**：加權指數收盤跌破 10 日均線，或單一標的回撤達 -4.0% 時啟動減碼。

| 預算級距 | 模擬配置明細（虛構參考價） | 預估投入 + 手續費 | 現金留存 |
|---|---|---:|---:|
| **小資 3 萬** | 0050 零股 100 股（參考價 195 元） | 19,528 元 | 10,472 元 (34.9%) |
| **中額 20 萬** | 0050 零股 500 股（195 元）＋ 2330 零股 50 股（1,050 元） | 150,214 元 | 49,786 元 (24.9%) |
| **大額 100 萬** | 0050 2 張（195 元）＋ 2330 零股 300 股（1,050 元）＋ 00891 5 張（19 元） | 801,140 元 | 198,860 元 (19.9%) |
```
