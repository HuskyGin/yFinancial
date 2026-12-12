# agy × Codex 協作與分支隔離規範

本文件為 `yFinancial` 專案中 **agy（Gemini）** 與 **Codex（Orca Worker）** 協同工作的強制規範。所有派發、開發、審查與交付流程均須遵守以下條款。

## 1. agy 專屬 Worktree 與分支規範

- **固定工作區**：`C:/Users/qq/orca/workspaces/yFinancial/featherstar`
- **固定分支**：`HuskyGin/featherstar`
- **開工前同步檢查**：每次開工前必須先執行 `git fetch`，並向使用者回報當前分支相對於 `main`（及 `origin/main`）的**落後／超前 commit 數**。
- **推送限制**：只可推送至自己的工作分支（`HuskyGin/featherstar`），**嚴禁 `force push`**（含 `--force`、`--force-with-lease`）。

## 2. Codex 獨立 Worktree 與分支規範

- **強制隔離**：每次透過 Orca 派發 Codex Worker，一律使用 `--worktree new-child --name <short-name>` 建立**獨立 worktree 與獨立分支**。
- **禁止共用**：即使是單一 Worker 或只讀審查任務，也**嚴禁使用 `--worktree current`**，不得與 agy 共用 `featherstar` worktree 或分支。
- **多行任務書規範**：一律先寫入檔案再透過 `--spec-file` / `--body-file` 傳遞，禁止使用 heredoc（`<<`）或 here-string（`<<<`）。
- **非同步監工**：派發後等待 Orca 非同步通知，禁止輪詢或透過終端強行干預 Worker；若為只讀任務，規格書中必須明確禁止修改任何檔案。

## 3. `main` 分支保護規範

- **禁止直改**：主倉庫 `main`（`D:/AI/yFinancial`）對 agy 與 Codex 雙方皆為只讀保護，**嚴禁直接修改**。
- **禁止推送與合併**：嚴禁 push `main`、嚴禁自行將任何分支 merge 至 `main`；所有 merge 決策一律由使用者親自執行。

## 4. 機密資訊安全紅線

- **零讀取／零修改／零輸出**：嚴禁讀取、修改或輸出任何 secret、`.env` 內容、API key、Webhook URL 或 token 的實際值。
- **允許範圍**：僅可檢查並回報環境變數／secret **名稱**是否存在，以及程式碼、workflow 與文件之間的名稱引用是否一致。

## 5. 任務完成標準回報格式

每個任務（不論 agy 或 Codex 執行、不論只讀或有改動）完成後，皆須固定回報以下項目：

1. **分支名**：實際執行的 Git 分支名稱（及 worktree 路徑）。
2. **Commit**：當前 `HEAD` commit SHA（若無新提交，標明基線 commit 並註明無新增 commit）。
3. **改了哪些檔案**：完整變更清單（只讀任務明確註明「無任何檔案修改」）。
4. **跑了哪些測試與結果**：實際執行的命令與通過／失敗／未執行狀態（嚴格區分「已實測」與「未驗證」）。
5. **未完成事項**：尚待確認的決策、遺留風險或後續建議項目。

## 6. 角色分工與評審決策原則

- **agy（主控／架構／文件／彙整）**：負責需求拆解、撰寫自包含任務書、非同步答疑、文件與設定維護以及跨角色彙報；**agy 不自行驗收自己的產出**，完成修改與測試後須如實依第 5 條回報，交由使用者轉 Muse 評審。
- **Codex（獨立執行／獨立審校）**：在獨立 `new-child` worktree 與獨立分支中嚴格依規格執行程式實作、測試或獨立 Code Review，產出附證據的回報並推送至自己的分支。
- **Muse（獨立評審與任務裁決）**：負責審查報告與規格方案之任務裁決，並對 agy 與 Codex 提交之各分支 commit 進行獨立評審，明確給出 **通過／有條件通過／不通過** 結論。
- **使用者（最終合併決策者）**：掌握最終 `main` merge 決策權；任何分支在未經使用者親自核准與操作前，均不得 merge 或推送至 `main`。
