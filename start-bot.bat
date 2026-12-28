@echo off
rem Double-click to run the SMC 15m Telegram bot continuously (scans after every 15m candle close).
cd /d "%~dp0"
python smc_bot.py --loop
echo.
echo Bot stopped. Press any key to close this window.
pause >nul
