@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
echo ============================================================
echo   yFinancial - 台股盤後覆盤與籌碼策略日報
echo ============================================================
powershell -ExecutionPolicy Bypass -File "%~dp0run_postmarket.ps1" %*
set "run_status=%ERRORLEVEL%"
if not "%run_status%"=="0" (
    echo [執行失敗] 請檢查上方錯誤訊息。
) else (
    echo [執行完成]
)
exit /b %run_status%
