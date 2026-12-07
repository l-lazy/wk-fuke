@echo off
chcp 65001 >nul
title wk-复刻 自检
cd /d "%~dp0"
if exist "%~dp0wk-复刻.exe" (
  "%~dp0wk-复刻.exe" --selftest
) else (
  python "%~dp0自检.py"
)
echo.
pause
