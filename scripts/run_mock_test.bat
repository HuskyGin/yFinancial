@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0.."
echo ============================================================
echo   yFinancial - 離線測試與模擬驗證 (pytest + --mock --dry-run)
echo ============================================================
.venv\Scripts\python.exe -m pytest -v
if %ERRORLEVEL% NEQ 0 (
    echo [測試未通過] 請檢查上方錯誤訊息。
    pause
    exit /b 1
)
echo.
echo >>> 執行離線模擬早報預覽...
.venv\Scripts\python.exe -m src.main --mode premarket --mock --dry-run
echo.
echo [全部驗證通過]
pause
