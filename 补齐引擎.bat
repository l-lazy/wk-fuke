@echo off
chcp 65001 >nul
title wk-复刻 · 补齐分析引擎
cd /d "%~dp0"
set ENG=%~dp0engine\craft-anything-cli.exe

if exist "%ENG%" (
  echo 引擎已存在：%ENG%
  goto :end
)

if not exist "%~dp0engine" mkdir "%~dp0engine"

echo 1) 先看本机有没有现成的 Craft Anything 引擎…
for %%P in (
  "D:\CraftAnything\CraftAnything-0.6.1\craft-anything-cli.exe"
  "%LOCALAPPDATA%\craft-anything\craft-anything-cli.exe"
) do (
  if exist %%P (
    echo    找到 %%P，正在复制…
    copy /y %%P "%ENG%" >nul && goto :ok
  )
)

echo 2) 本机没有，需要下载（约 40 MB）…
echo    下载地址：
echo    https://github.com/l-lazy/wk-fuke/releases/download/v1.0.0/craft-anything-cli.exe
echo.
echo    用浏览器打开上面地址下载，保存到：
echo    %~dp0engine\craft-anything-cli.exe
echo.
pause
goto :end

:ok
echo.
echo 引擎已就位：%ENG%

:end
echo.
pause
