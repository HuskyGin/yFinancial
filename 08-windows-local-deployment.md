# 08｜Windows 本機部署指南（`D:\AI\yFinancial`）與 GitHub 雙向同步

本文件說明如何在 Windows 10/11 本機將本專案部署至 **`D:\AI\yFinancial`**，並保持與 **GitHub Actions 免費雲端排程** 的無縫銜接。

---

## 一、一鍵安裝步驟（使用 `setup-yFinancial.ps1`）

1. 將產出的單檔安裝腳本 **`setup-yFinancial.ps1`** 儲存至你的電腦（例如桌面或下載資料夾）。
2. 在該檔案上按右鍵 → **以 PowerShell 執行**；或開啟 PowerShell 執行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup-yFinancial.ps1
   ```
3. 腳本會自動完成以下 7 個步驟：
   - 檢查本機 **Python 3.11+** 與 **Git**（若尚未安裝會顯示 `winget` 一鍵安裝指令）。
   - 解壓完整 8+ 份規劃文件與 Phase 1 專案程式碼至 **`D:\AI\yFinancial`**（若目錄已存在，會自動保留既有的 `.env` 檔案不覆蓋）。
   - 建立獨立虛擬環境 `D:\AI\yFinancial\.venv` 並安裝 `requirements.txt`（已內含 Windows 必備之 `tzdata` 時區套件，避免 `Asia/Taipei` 報錯）。
   - 以隱藏輸入方式互動詢問你的**金鑰來源（Google AI Studio 或 Vertex AI）**與 API 金鑰，安全寫入本機 `.env`（Google AI Studio 的 `AIza...` 與新版 `AQ....` 金鑰均寫入 `GEMINI_API_KEY`；僅明確選擇 Vertex AI Express Mode 時才寫入 `VERTEX_API_KEY`；`.env` 已列於 `.gitignore`，絕不會被提交至 Git）。
   - 初始化本地 Git 儲存庫並建立 `main` 分支初次提交。
   - 自動執行 `pytest -v` 單元測試與 `--mock --dry-run` 離線驗證。
   - 完成後自動開啟 Windows 檔案總管顯示 `D:\AI\yFinancial`。

---

## 二、日常使用方式（本機一鍵啟動）

部署完成後，直接打開 `D:\AI\yFinancial\scripts\` 即可雙擊執行：

| 啟動檔案 | 功能說明 |
|---|---|
| `scripts\run_mock_test.bat` | 雙擊即可跑完整 `pytest` 測試＋離線模擬早報預覽（不花任何 API 配額） |
| `scripts\run_premarket.bat` | 雙擊立即以真實行情、真實 RSS 與 Google ADK 產出最新早報至 `reports\YYYY\MM\` |
| `scripts\run_premarket.ps1` | PowerShell 進階參數版，支援 `-Mock`、`-DryRun`、`-Force`、`-IgnoreHoliday`、`-Date 2026-12-07` |

---

## 三、如何將 `D:\AI\yFinancial` 同步上 GitHub 並啟用每日自動排程

當你準備好讓 **GitHub Actions** 幫你在週一～週五 07:20 TST 自動執行（免開電腦）時，於 `D:\AI\yFinancial` 開啟 PowerShell：

```powershell
cd D:\AI\yFinancial
git remote add origin https://github.com/<你的帳號>/<你的儲存庫名稱>.git
git push -u origin main
```

推送完成後，至 GitHub 儲存庫的 **Settings → Secrets and variables → Actions** 新增對應金鑰（**請依金鑰來源選擇，勿僅憑 `AQ.` 前綴判斷**）：
- **Google AI Studio 金鑰**（包含舊版 `AIza...` 與新版 `AQ....` 開頭）：新增 **`GEMINI_API_KEY`**（系統將走 Gemini Developer API，`GOOGLE_GENAI_USE_VERTEXAI=FALSE`）。
- **Google Cloud Vertex AI Express Mode 金鑰**（僅在明確使用 Vertex AI 時設定）：新增 **`VERTEX_API_KEY`**（系統會自動啟用 `GOOGLE_GENAI_USE_VERTEXAI=TRUE`；**切勿**將 Google AI Studio 的 `AQ....` 金鑰填入 `VERTEX_API_KEY`，否則會誤切至 Vertex AI 端點而驗證失敗）。
- 選填推播：`DISCORD_WEBHOOK_URL` 或 `TELEGRAM_BOT_TOKEN` ＋ `TELEGRAM_CHAT_ID`

之後進入 **Actions → Premarket AI Financial Report → Run workflow** 即可於雲端立即測試！
