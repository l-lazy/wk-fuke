@echo off
chcp 65001 >nul
title wk-复刻
cd /d "%~dp0"

echo.
echo  ==================================================
echo    wk-复刻  正在启动
echo    地址： http://127.0.0.1:8765
echo.
echo    三步用法：
echo     1) 「① 分析」填目标，点【开始分析】
echo     2) 「② 复刻」填需求，点【生成重建任务书】
echo     3) 「③ 接入 AI」点【一键接入全部】，重启那些客户端
echo.
echo    这个黑窗口不要关，关了就是停止服务。
echo  ==================================================
echo.

if exist "%~dp0wk-复刻.exe" (
  "%~dp0wk-复刻.exe" --serve
  goto :end
)

if not exist "%~dp0engine\craft-anything-cli.exe" (
  echo  [!] 还没放分析引擎，先运行一次 补齐引擎.bat
  echo.
  call "%~dp0补齐引擎.bat"
  if not exist "%~dp0engine\craft-anything-cli.exe" exit /b 1
)

where python >nul 2>nul
if errorlevel 1 (
  echo  [x] 没装 Python，也没有 wk-复刻.exe。
  echo      装 Python： https://www.python.org/downloads/windows/
  echo      安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)
python "%~dp0wk-fuke.py" serve --open

:end
if errorlevel 1 (
  echo.
  echo  启动失败。若端口被占，先关掉另一个窗口，或换端口：
  echo    wk-复刻.exe --serve --port 8766
  echo.
  pause
)
