# wk-复刻

> 看清一个程序 / 网站 / APK 是怎么做的，再让任意 AI 照着做一个自己的版本。**不需要 API Key。**

一个本机外壳，把开源引擎 [Craft Anything](https://github.com/storytold/craft-anything)（纯 Rust，MIT OR Apache-2.0）
的 323 个分析工具，做成：**一个 exe + 一个中文控制台 + 17 个 AI 客户端的自动接入**。

```
启动.bat → ① 分析（支持批量）→ ② 复刻（出任务书）→ ③ 接入 AI（一键全接）
```

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| 批量分析 | 一行一个目标，exe / dll / 文件夹 / APK / 网址都行；每目标独立会话，最后出**合并报告** |
| 勾选分析项 | 7 个简单勾选项：它是什么 / 可疑字符串 / 函数清单 / APK 权限与组件 / 网站页面与截图 / 证据台账 / 生成报告 |
| 复刻 | 生成 `BRIEF.md`（证据 + 需求 + 技术栈）+ 给模型的提示词，代码交给你的 AI 写 |
| 多平台接入 | 17 个客户端一键写入 MCP 配置（自动备份），或给对话型客户端复制开场白 |
| 自检 | `自检.bat` 8 项：引擎、客户端表、接入回路、单目标、批量、工具调用、清理 |

分析与反汇编完全离线；写代码用你客户端里已登录的模型，所以不碰任何账号或 Key。

---

## 支持 17 个 AI 客户端

WorkBuddy 国内版 / 国际版、CodeBuddy、Claude Code、Cursor、Windsurf、Trae、Cline、
Gemini CLI、Qwen Code、iFlow CLI、Copilot CLI、ZCode、OpenCode、Codex CLI —— **自动写配置**；
DeepSeek Harness、豆包 —— **对话型**，复制开场白 + 命令台回流。

接入方式：MCP（stdio）。程序优先用 `wk-复刻.exe --mcp` 作为命令，所以客户端不需要装 Python。

---

## 快速开始

1. 双击 `启动.bat`（黑窗口别关）。
   - 如果提示找不到引擎：先双击 `补齐引擎.bat`（会从本机 Craft Anything 复制，或给出 Release 下载地址）。
2. 「① 分析」填目标，勾选项，点开始。
3. 「③ 接入 AI」点 **一键接入全部**，然后完全重启对应客户端。
4. 在新对话里说：`用 wk-复刻 打开 D:\Games\A\A.exe，告诉我它是什么程序`

> 仓库里没有放 40 MB 的分析引擎二进制，它是 Release 资产：
> <https://github.com/l-lazy/wk-fuke/releases/download/v1.0.0/craft-anything-cli.exe>
> 下载后放到 `engine\craft-anything-cli.exe` 即可（`补齐引擎.bat` 会自动处理）。

详细步骤见 **[使用说明.md](使用说明.md)**。

---

## 目录

```
wk-复刻/
├─ wk-复刻.exe                 主程序（9 MB，自带 Python 运行时）
├─ 启动.bat / 自检.bat          入口
├─ wk-fuke.py                  源码（exe 由它打包）
├─ engine/craft-anything-cli.exe 分析引擎（上游原版，未修改）
├─ web/index.html              控制台
├─ tools/qwen-launcher.exe     Qwen Code 的 .cmd → exe 包装器
├─ 报告/  projects/            输出
└─ 使用说明.md
```

---

## 命令行

```bat
wk-复刻.exe --serve                 控制台 http://127.0.0.1:8765
wk-复刻.exe --serve --port 8766     换端口
wk-复刻.exe --mcp                   stdio MCP（客户端用）
wk-复刻.exe --selftest              内置自检
wk-复刻.exe clients                 17 个客户端状态
wk-复刻.exe install all             全部接入已安装的
wk-复刻.exe install cursor          只接一个
wk-复刻.exe uninstall cursor        取消接入
wk-复刻.exe batch list.txt          批量分析（每行一个目标）
wk-复刻.exe study "D:\x.exe"        单目标出报告
wk-复刻.exe build "D:\x" "复刻它"    生成任务书
```

---

## 从源码构建 exe

```bat
pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --console --name "wk-复刻" --distpath . --workpath build --specpath build wk-fuke.py
```

---

## 许可

- `engine/craft-anything-cli.exe`：Craft Anything 0.6.1，MIT OR Apache-2.0，原版未修改。
- 其余（`wk-fuke.py`、`web/`、`tools/`）：MIT。

仅供在本机对自有目标做结构与功能分析。
