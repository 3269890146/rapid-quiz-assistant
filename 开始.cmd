@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
rem 巴哈抢车号的双击与拖放入口，交给同目录的 Windows PowerShell 处理。
powershell.exe -NoLogo -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0baja.ps1" %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" echo 操作没有完成，请查看上方提示。
pause
exit /b %result%
