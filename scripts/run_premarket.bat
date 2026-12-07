@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
echo ============================================================
echo   yFinancial - 台股盤前美股連動 AI 早報 (Phase 1)
echo ============================================================
powershell -ExecutionPolicy Bypass -File "%~dp0run_premarket.ps1" -Force -IgnoreHoliday
echo.
if %ERRORLEVEL% NEQ 0 (
    echo [執行失敗] 請檢查上方錯誤訊息與 .env 金鑰設定。
) else (
    echo [執行完成] 報告已儲存於 reports\ 資料夾。
)
pause
