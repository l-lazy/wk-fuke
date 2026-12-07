#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wk-复刻 - 免 API 版外壳
=================================
把开源的 Craft Anything 引擎（CraftAnything 0.6.1 / MIT OR Apache-2.0）封装成：

  1) 本地 Web 控制台        http://127.0.0.1:8765     —— 一键分析 / 一键重建，零配置、零 API Key
  2) MCP over HTTP          http://127.0.0.1:8765/mcp —— WorkBuddy 等支持 MCP 的客户端直接接入
  3) MCP over stdio         wk-fuke.py mcp-bridge    —— 给只支持 stdio 的 MCP 客户端
  4) 命令台                 wk <工具> <参数>           —— 网页版 AI 输出指令，粘贴即执行（dk 前缀也认）

引擎本身不需要任何 AI：字符串、结构、反汇编、反编译、报告都能离线跑。
"重建"这一步不需要本程序持有 API Key：由你已经在用的 DeepSeek / 豆包 / WorkBuddy 自己的模型来写代码。
"""

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

# 控制台统一 UTF-8（Windows 默认 GBK 会把中文/符号打成乱码）
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

VERSION = "1.0.0"
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
ENGINE_EXE = ROOT / "engine" / "craft-anything-cli.exe"
WEB_DIR = ROOT / "web"
REPORT_DIR = ROOT / "报告"
PROJECT_DIR = ROOT / "projects"
WORK_DIR = ROOT / ".wkwork"
SESSION = WORK_DIR / "session.cany"
LOG_FILE = WORK_DIR / "wk-fuke.log"

IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0


# ----------------------------------------------------------------------------
# Windows Job 对象：父进程被强杀时，引擎子进程跟着死，避免残留占内存/占文件
# ----------------------------------------------------------------------------
_KILLJOB = None


def _killjob():
    global _KILLJOB
    if not IS_WIN:
        return None
    if _KILLJOB is False:
        return None
    if _KILLJOB is not None:
        return _KILLJOB
    try:
        import ctypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_uint64),
                        ("WriteOperationCount", ctypes.c_uint64),
                        ("OtherOperationCount", ctypes.c_uint64),
                        ("ReadTransferCount", ctypes.c_uint64),
                        ("WriteTransferCount", ctypes.c_uint64),
                        ("OtherTransferCount", ctypes.c_uint64)]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", ctypes.c_uint32),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", ctypes.c_uint32),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", ctypes.c_uint32),
                        ("SchedulingClass", ctypes.c_uint32)]

        class EXT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise OSError("CreateJobObjectW 失败")
        info = EXT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError("SetInformationJobObject 失败")
        _KILLJOB = job
        return job
    except Exception as exc:  # noqa: BLE001
        log(f"Job 对象不可用（不影响功能）：{exc}")
        _KILLJOB = False
        return None


def _bind_child(proc) -> None:
    job = _killjob()
    if not job:
        return
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject(job, int(proc._handle))
    except Exception as exc:  # noqa: BLE001
        log(f"绑定子进程到 Job 失败：{exc}")


# ----------------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------------
def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# 引擎（MCP stdio 子进程，常驻一个会话，证据在同一会话里累积）
# ----------------------------------------------------------------------------
class EngineError(RuntimeError):
    pass


class Engine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._id = 1000
        self._pending: dict[int, queue.Queue] = {}
        self.proc: subprocess.Popen | None = None
        self.tools: list[dict] = []
        self.ready = False
        self.project: str | None = None

    # -- 生命周期 ---------------------------------------------------------
    def start(self, project=None) -> None:
        if not ENGINE_EXE.exists():
            raise EngineError(f"找不到引擎：{ENGINE_EXE}")
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        self.project = str(project or SESSION)
        args = [
            str(ENGINE_EXE), "mcp",
            "--all-tools",          # 全部 323 个工具
            "--deep",               # 深度模式：可读目标内部代码/文件（本机自有目标）
            "--allow-run",          # 不弹审批
            "--project", self.project,
        ]
        log("启动引擎：" + " ".join(args))
        self.proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        _bind_child(self.proc)
        threading.Thread(target=self._reader, name="engine-reader", daemon=True).start()
        res = self.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "wk-fuke", "version": VERSION},
        }, timeout=120)
        self.server_info = res.get("serverInfo", {})
        self.notify("notifications/initialized", {})
        listing = self.request("tools/list", {}, timeout=120)
        self.tools = listing.get("tools", [])
        self.ready = True
        log(f"引擎就绪：{len(self.tools)} 个工具，{self.server_info.get('name')} {self.server_info.get('version')}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.kill()
            except Exception:
                pass

    # -- 收发 -------------------------------------------------------------
    def _reader(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            mid = msg.get("id")
            if mid is None:
                continue  # 通知，忽略
            q = self._pending.get(mid)
            if q:
                q.put(msg)

    def _send(self, obj: dict) -> None:
        if not self.proc or self.proc.poll() is not None or not self.proc.stdin:
            raise EngineError("引擎进程已退出")
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict) -> None:
        with self.lock:
            self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict, timeout: float = 300) -> dict:
        with self.lock:
            self._id += 1
            mid = self._id
            q: queue.Queue = queue.Queue()
            self._pending[mid] = q
            self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
            try:
                msg = q.get(timeout=timeout)
            except queue.Empty:
                raise EngineError(f"引擎超时（{method}，{timeout}s）")
            finally:
                self._pending.pop(mid, None)
        if "error" in msg:
            err = msg["error"]
            raise EngineError(f"{err.get('message', err)}")
        return msg.get("result", {})

    # -- 工具 -------------------------------------------------------------
    def call_tool(self, name: str, arguments: dict, timeout: float = 900) -> tuple[str, dict]:
        result = self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        if result.get("isError"):
            txt = _content_text(result)
            if not txt:
                txt = json.dumps(result, ensure_ascii=False)[:600]
            raise EngineError(txt)
        return _content_text(result), result


def _content_text(result: dict) -> str:
    parts = []
    for c in result.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(c.get("text", ""))
    return "\n".join(parts).strip()


ENGINE = Engine()


# ----------------------------------------------------------------------------
# 分析流水线
# ----------------------------------------------------------------------------
def _try_tool(name: str, args: dict, timeout: float = 600) -> tuple[bool, str]:
    try:
        text, _ = ENGINE.call_tool(name, args, timeout=timeout)
        return True, text
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _prune_studies(keep: int = 12) -> None:
    """只保留最近若干次分析的会话目录，别把磁盘塞满。"""
    try:
        root = WORK_DIR / "studies"
        if not root.exists():
            return
        dirs = sorted([p for p in root.iterdir() if p.is_dir()],
                      key=lambda p: p.stat().st_mtime, reverse=True)
        for old in dirs[keep:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass


def run_study(path: str, limit_strings: int = 80) -> dict:
    """兼容旧调用：跑一套标准分析项，并带上证据台账。"""
    res = analyze_target(path, ["what", "web", "apk", "strings", "evidence", "report"],
                         limit_strings)
    res["evidence"] = res.get("texts", {}).get("core_evidence_show", "")
    return res


BRIEF_TMPL = """# 重建任务书 {name}

- 生成时间：{when}
- 目标：`{target}`
- 分析模式：Deep（本机自有目标，可读内部结构）
- 需求：{request}

## 一、目标概况（引擎判定）
{triage}

## 二、分析证据
- 完整报告：`{report}`
- 证据台账导出：`wk core-evidence-export {{"path": "{evidence_json}"}}`

### 证据台账（摘要）
```
{evidence}
```

## 三、要做的事
1. 按上面的证据还原目标的功能清单（页面/窗口/菜单/交互/数据流/存档格式）。
2. 用下面指定的技术栈实现同等功能的独立版本（不复制原目标的代码与素材，只复刻可见行为）。
3. 自检：功能逐条对照，跑通主要流程，记录差异。

## 四、技术栈
{stack}

## 五、给编码代理的提示词
> 你是资深全栈工程师。请依据 `{brief}` 里的证据，在 `{project}` 下新建可运行项目，
> 复刻上述目标的功能，保持交互一致。先产出目录结构，再逐个模块实现并自测。
> 不要引入任何需要付费 API Key 的外部服务；所有模型调用走调用方（DeepSeek/豆包/WorkBuddy）自身。
"""


def _slug(text: str) -> str:
    text = re.sub(r"[^\w\-.]+", "-", text, flags=re.UNICODE).strip("-")
    return text[:40] or "target"


def run_build(target: str, request: str, stack: str = "自动选择（网页→HTML/CSS/JS，桌面→Python/Tauri，游戏→HTML5 Canvas）") -> dict:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = (target or "").strip().strip('"').strip("'")
    if target.startswith(("http://", "https://")):
        base = _slug(target.split("//", 1)[-1].split("/")[0] or "website")
    else:
        base = _slug(Path(target).stem or "target")
    name = f"{base}-{stamp}"
    project = PROJECT_DIR / name
    project.mkdir(parents=True, exist_ok=True)

    study = None
    triage_text = "（未做分析）"
    report = ""
    evidence_text = "（无）"
    if Path(target).exists() or target.startswith(("http://", "https://")):
        try:
            study = run_study(target)
            triage_text = _humanize(study.get("triage") or "", "core_target_triage").strip() or "（引擎未返回判定）"
            report = study.get("report", "")
            evidence_json = str(project / "evidence.json")
            _try_tool("core_evidence_export", {"path": evidence_json}, timeout=300)
            ev = study.get("evidence") or ""
            evidence_text = _humanize_evidence(ev) if ev else "（无）"
            if "未返回判定" in triage_text:
                web = [s for s in (study.get("steps") or []) if s["tool"].startswith("web_site") and s["ok"]]
                if web:
                    triage_text = "\n\n".join(
                        f"**{s['label']}**\n```\n{_humanize(s['preview'], s['tool'])[:1200]}\n```" for s in web)
        except Exception as exc:  # noqa: BLE001
            triage_text = f"（分析失败：{exc}）"

    brief = BRIEF_TMPL.format(
        name=name, when=time.strftime("%Y-%m-%d %H:%M:%S"), target=target, request=request,
        triage=triage_text, report=report or "（无）", evidence=evidence_text,
        evidence_json=str(project / "evidence.json"), stack=stack,
        brief=str(project / "BRIEF.md"), project=str(project),
    )
    brief_path = project / "BRIEF.md"
    brief_path.write_text(brief, encoding="utf-8")

    prompt = (
        f"你是资深全栈工程师。工作目录 `{project}`。\n"
        f"请先读 `{brief_path}`，然后按里面的功能清单，在 `{project}\\app` 下实现一个可运行的项目，"
        f"复刻目标 `{target}` 的功能与交互。要求：单文件可启动、无外部付费依赖、"
        f"先给目录与文件清单，再逐个文件写出完整代码，最后给启动命令。"
    )
    prompt_path = project / "给模型的提示词.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    (project / "需求.txt").write_text(request, encoding="utf-8")

    return {
        "ok": True,
        "project": str(project),
        "brief": str(brief_path),
        "prompt": prompt,
        "prompt_file": str(prompt_path),
        "study": study,
        "next": [
            f"1) 在 DeepSeek / 豆包 / WorkBuddy 里打开 `{prompt_path}` 的内容，让它写代码到 `{project}\\app`",
            f"2) 或点控制台「继续用引擎重建」，走 craft-anything rebuild（需本机已登录的编码代理）",
        ],
    }


def agents_status() -> dict:
    """本机哪些编码代理能被引擎直接用来写代码（决定「自动重建」是否可用）。"""
    try:
        out = subprocess.run([str(ENGINE_EXE), "ai", "list", "--format", "json"],
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
        cfg = json.loads(out.stdout or "[]")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "backends": []}
    try:
        d = subprocess.run([str(ENGINE_EXE), "ai", "detect", "--format", "json"],
                           capture_output=True, text=True, encoding="utf-8", timeout=120)
        found = json.loads(d.stdout or "[]")
    except Exception:
        found = []
    auto = [f.get("suggestion", {}).get("name") for f in found if not f.get("needs_key")]
    return {"ok": True, "backends": [b.get("name") for b in cfg],
            "detected_no_key": auto,
            "hint": "已配置的代理可直接用于自动重建；没有就按「BRIEF + 客户端模型」走，一样能出代码。"}


# ----------------------------------------------------------------------------
# 多平台接入：一张客户端表，能自动写配置的就写，只能对话的就给提示词
# ----------------------------------------------------------------------------
HOME = Path(os.environ.get("USERPROFILE", str(Path.home())))
APPDATA = Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming")))
ENTRY_NAME = "wk-fuke"


def _mcp_launch() -> tuple[str, list[str]]:
    """优先用打包好的 wk-复刻.exe；没有就用 python + 脚本。"""
    exe = ROOT / "wk-复刻.exe"
    if exe.exists():
        return str(exe), ["--mcp"]
    return sys.executable, [str(ROOT / "wk-fuke.py"), "--mcp"]


CLIENTS: list[dict] = [
    # kind: json(mcpServers) / toml([mcp_servers]) / prompt(只能对话)
    {"id": "workbuddy-cn", "name": "WorkBuddy 国内版", "kind": "json",
     "path": HOME / ".workbuddy" / "mcp.json", "probe": HOME / ".workbuddy"},
    {"id": "workbuddy-intl", "name": "WorkBuddy 国际版", "kind": "json",
     "path": HOME / ".workbuddy-ai" / "mcp.json", "probe": HOME / ".workbuddy-ai"},
    {"id": "codebuddy", "name": "CodeBuddy", "kind": "json",
     "path": HOME / ".codebuddy" / "mcp.json", "probe": HOME / ".codebuddy"},
    {"id": "claude", "name": "Claude Code", "kind": "json",
     "path": HOME / ".claude.json", "probe": HOME / ".claude"},
    {"id": "cursor", "name": "Cursor", "kind": "json",
     "path": HOME / ".cursor" / "mcp.json", "probe": HOME / ".cursor"},
    {"id": "windsurf", "name": "Windsurf", "kind": "json",
     "path": HOME / ".codeium" / "windsurf" / "mcp_config.json", "probe": HOME / ".codeium"},
    {"id": "trae", "name": "Trae", "kind": "json",
     "path": HOME / ".trae" / "mcp.json", "probe": HOME / ".trae"},
    {"id": "cline", "name": "Cline", "kind": "json",
     "path": APPDATA / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
     "probe": APPDATA / "Code"},
    {"id": "gemini", "name": "Gemini CLI", "kind": "json",
     "path": HOME / ".gemini" / "settings.json", "probe": HOME / ".gemini"},
    {"id": "qwen", "name": "Qwen Code", "kind": "json",
     "path": HOME / ".qwen" / "settings.json", "probe": HOME / ".qwen"},
    {"id": "iflow", "name": "iFlow CLI", "kind": "json",
     "path": HOME / ".iflow" / "settings.json", "probe": HOME / ".iflow"},
    {"id": "copilot", "name": "Copilot CLI", "kind": "json",
     "path": HOME / ".copilot" / "mcp-config.json", "probe": HOME / ".copilot"},
    {"id": "zcode", "name": "ZCode", "kind": "json",
     "path": HOME / ".zcode" / "mcp.json", "probe": HOME / ".zcode"},
    {"id": "opencode", "name": "OpenCode", "kind": "json",
     "path": HOME / ".config" / "opencode" / "opencode.json", "probe": HOME / ".config" / "opencode"},
    {"id": "codex", "name": "Codex CLI", "kind": "toml",
     "path": HOME / ".codex" / "config.toml", "probe": HOME / ".codex"},
    {"id": "dsh", "name": "DeepSeek Harness", "kind": "prompt", "path": None, "probe": None},
    {"id": "doubao", "name": "豆包", "kind": "prompt", "path": None, "probe": None},
]


def _client(cid: str) -> dict:
    for c in CLIENTS:
        if c["id"] == cid:
            return c
    raise EngineError(f"未知客户端：{cid}")


def _json_entry() -> dict:
    cmd, args = _mcp_launch()
    return {"command": cmd, "args": args, "env": {}}


def _toml_section() -> str:
    cmd, args = _mcp_launch()
    arg_list = ", ".join(json.dumps(a, ensure_ascii=False) for a in args)
    return (f'\n[mcp_servers.{ENTRY_NAME}]\ncommand = {json.dumps(cmd, ensure_ascii=False)}\n'
            f'args = [{arg_list}]\n')


def client_status(c: dict) -> dict:
    base = {"id": c["id"], "name": c["name"], "kind": c["kind"],
            "path": str(c["path"]) if c["path"] else ""}
    if c["kind"] == "prompt":
        base.update(installed=True, registered=False, note="只能对话，用「复制提示词」")
        return base
    installed = bool(c["probe"] and Path(c["probe"]).exists()) or bool(c["path"] and Path(c["path"]).exists())
    base["installed"] = installed
    if not installed:
        base.update(registered=False, note="未安装")
        return base
    p = Path(c["path"])
    if not p.exists():
        base.update(registered=False, note="已安装，未接入")
        return base
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        base.update(registered=False, note=f"读不到：{exc}")
        return base
    if c["kind"] == "json":
        try:
            cfg = json.loads(text or "{}")
            reg = ENTRY_NAME in (cfg.get("mcpServers") or {})
        except Exception:
            reg = False
    else:
        reg = f"[mcp_servers.{ENTRY_NAME}]" in text
    base.update(registered=reg, note="已接入" if reg else "已安装，未接入")
    return base


def clients_status() -> dict:
    items = [client_status(c) for c in CLIENTS]
    return {"ok": True, "count": len(items),
            "installed": sum(1 for i in items if i["installed"]),
            "registered": sum(1 for i in items if i["registered"]),
            "clients": items}


def _backup(p: Path) -> Path | None:
    if not p.exists():
        return None
    b = p.with_name(f"{p.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(p, b)
    return b


def install_client(cid: str) -> dict:
    c = _client(cid)
    if c["kind"] == "prompt":
        return {"ok": True, "id": cid, "prompt": prompt_for_model(c["id"]),
                "note": "这个客户端只支持对话：把 prompt 复制给它，用「指令回流」方式工作。"}
    p: Path = Path(c["path"])
    if not client_status(c)["installed"]:
        raise EngineError(f"{c['name']} 没装（找不到 {c['probe']}）")
    p.parent.mkdir(parents=True, exist_ok=True)
    backup = _backup(p)

    if c["kind"] == "json":
        cfg = {}
        if p.exists():
            try:
                cfg = json.loads(p.read_text(encoding="utf-8") or "{}")
            except Exception as exc:  # noqa: BLE001
                raise EngineError(f"{p.name} 不是合法 JSON，先手动修好：{exc}")
        cfg.setdefault("mcpServers", {})[ENTRY_NAME] = _json_entry()
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    else:  # toml
        text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        if f"[mcp_servers.{ENTRY_NAME}]" not in text:
            p.write_text(text.rstrip() + "\n" + _toml_section(), encoding="utf-8")

    log(f"已接入 {c['name']}：{p}（备份 {backup}）")
    return {"ok": True, "id": cid, "name": c["name"], "path": str(p),
            "backup": str(backup) if backup else None,
            "entry": _json_entry() if c["kind"] == "json" else _toml_section().strip(),
            "next": f"重启 {c['name']} 生效"}


def install_all() -> dict:
    done, skipped = [], []
    for c in CLIENTS:
        if c["kind"] == "prompt" or not client_status(c)["installed"]:
            skipped.append({"id": c["id"], "name": c["name"], "why": "只能对话" if c["kind"] == "prompt" else "未安装"})
            continue
        try:
            done.append(install_client(c["id"]))
        except Exception as exc:  # noqa: BLE001
            skipped.append({"id": c["id"], "name": c["name"], "why": str(exc)})
    return {"ok": True, "installed": done, "skipped": skipped}


def uninstall_client(cid: str) -> dict:
    c = _client(cid)
    if c["kind"] == "prompt":
        return {"ok": True, "id": cid, "note": "对话型客户端不需要接入配置"}
    p = Path(c["path"])
    if not p.exists():
        return {"ok": True, "id": cid, "note": "配置文件不存在，无需移除"}
    backup = _backup(p)
    if c["kind"] == "json":
        cfg = json.loads(p.read_text(encoding="utf-8") or "{}")
        cfg.get("mcpServers", {}).pop(ENTRY_NAME, None)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        text = p.read_text(encoding="utf-8", errors="replace")
        idx = text.find(f"[mcp_servers.{ENTRY_NAME}]")
        if idx >= 0:
            p.write_text(text[:idx].rstrip() + "\n", encoding="utf-8")
    return {"ok": True, "id": cid, "path": str(p), "backup": str(backup) if backup else None}


def workbuddy_status() -> dict:
    c = client_status(_client("workbuddy-cn"))
    return {"path": c["path"], "exists": Path(c["path"]).exists(),
            "registered": c["registered"], "note": c["note"]}


def register_workbuddy() -> dict:
    return install_client("workbuddy-cn")


# ----------------------------------------------------------------------------
# 分析项（界面上就是几个勾选框）与批量分析
# ----------------------------------------------------------------------------
CHECKS: list[dict] = [
    {"id": "what", "label": "它是什么", "desc": "格式、架构、是否加壳、入口点", "default": True},
    {"id": "strings", "label": "可疑字符串", "desc": "网址、路径、命令、密钥特征（最多 80 条）", "default": True},
    {"id": "functions", "label": "函数清单", "desc": "原生程序的函数名与地址（最多 60 条）"},
    {"id": "apk", "label": "APK 权限与组件", "desc": "清单、权限、四大组件（APK 专用）"},
    {"id": "web", "label": "网站页面与截图", "desc": "起浏览器抓页面，存 1440/390 截屏（网址专用）"},
    {"id": "evidence", "label": "证据台账", "desc": "每条结论附证据编号"},
    {"id": "report", "label": "生成报告", "desc": "Markdown 存到 报告\\ 目录", "default": True},
]
CHECK_IDS = {c["id"] for c in CHECKS}

PROMPT_TOOLS = """常用工具（共 323 个）：
wk core-target-open {"path":"<绝对路径>"}      打开目标
wk core-target-triage {"path":"<绝对路径>"}    判定：格式/架构/语言/是否加壳
wk core-overview-show {}                       结构总览：函数数、字符串数、导入表
wk native-strings-find {"pattern":"http"}      搜字符串
wk native-functions-list {"limit":60}          列函数
wk android-package-show {"path":"<apk>"}       APK 清单/权限/组件
wk core-evidence-show {"detail":"summary"}     证据台账
wk core-report-write {"format":"markdown","path":"报告\\\\x.md"}
wk tools <关键词>                              搜工具名"""


def prompt_for_model(cid: str = "deepseek") -> str:
    head = ("你现在是我的逆向 / 软件结构分析助手，配合本机的 wk-复刻 引擎工作。"
            if cid != "doubao" else
            "你是逆向分析助手，通过指令操作我本机的 wk-复刻 引擎。")
    return f"""{head}

规则：
1. 你不能直接访问我的电脑。需要信息时只输出一行指令，格式固定：
   wk <工具名> <JSON参数>
   例：wk core-target-open {{"path":"D:\\\\Games\\\\A.exe"}}
2. 我执行后把回显贴回来。你据此继续，每次最多给一条指令，等我回显。
3. 不要求我安装东西，不要求 API Key，不编造回显里没有的地址、偏移、哈希。
4. 结论必须来自回显；没有依据的标「待验证」。

{PROMPT_TOOLS}

开始时先问我：目标的绝对路径是什么？要解决的问题是什么？"""


def _is_url(p: str) -> bool:
    return p.startswith(("http://", "https://"))


def analyze_target(path: str, checks: list[str], strings_limit: int = 80) -> dict:
    """对一个目标跑勾选的分析项，返回步骤、文本、报告路径。"""
    path = (path or "").strip().strip('"').strip("'")
    checks = [c for c in checks if c in CHECK_IDS] or ["what", "strings", "report"]
    is_url = _is_url(path)
    if is_url:
        name = _slug(path.split("//", 1)[-1].split("/")[0] or "site")
    else:
        path = str(Path(path).expanduser())
        if not Path(path).exists():
            raise EngineError(f"路径不存在：{path}")
        name = _slug(Path(path).stem or "target")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ext = "" if is_url else Path(path).suffix.lower()
    is_apk = ext in (".apk", ".aab", ".dex")

    # 每个目标一个干净会话，报告不会串
    proj = WORK_DIR / "studies" / f"{name}-{stamp}.cany"
    if ENGINE.project != str(proj):
        ENGINE.stop()
        ENGINE.start(proj)
        _prune_studies()

    steps: list[dict] = []
    texts: dict[str, str] = {}

    def step(label: str, tool: str, args: dict, timeout: float = 900) -> str:
        ok, text = _try_tool(tool, args, timeout=timeout)
        steps.append({"label": label, "tool": tool, "ok": ok, "chars": len(text),
                      "preview": text[:900]})
        if ok:
            texts[tool] = text
        return text

    if is_url:
        step("打开网站", "web_site_open", {"url": path})
    else:
        step("打开目标", "core_target_open", {"path": path})

    if "what" in checks:
        step("它是什么", "core_target_triage", {"path": path})
        if is_apk:
            step("APK 概览", "android_package_show", {"path": path})
    if "apk" in checks and is_apk:
        step("APK 权限与组件", "android_package_show", {"path": path})
    if "web" in checks and is_url:
        step("抓取页面与截图", "web_site_capture",
             {"output_directory": str(REPORT_DIR / f"网站快照-{name}-{stamp}")})
    if "strings" in checks and not is_url:
        step(f"字符串（前 {strings_limit} 条）", "native_strings_browse",
             {"limit": strings_limit, "offset": 0}, timeout=300)
    if "functions" in checks and not is_url and not is_apk:
        step("函数清单", "native_functions_list", {"limit": 60, "offset": 0}, timeout=600)
    if "evidence" in checks:
        step("证据台账", "core_evidence_show", {"detail": "summary"}, timeout=300)

    report_path = ""
    if "report" in checks:
        rp = REPORT_DIR / f"wk-报告-{name}-{stamp}.md"
        ok, _ = _try_tool("core_report_write",
                          {"format": "markdown", "include_evidence": True, "path": str(rp)})
        if not ok:
            ok, _ = _try_tool("core_report_write",
                              {"include_evidence": True, "path": str(rp)})
        report_path = str(rp) if rp.exists() else ""

    md = _compose_markdown(path, steps, texts, report_path)
    if report_path:
        try:
            Path(report_path).write_text(md, encoding="utf-8")
        except Exception:
            pass

    return {"ok": True, "target": path, "name": name, "kind": "url" if is_url else (ext or "file"),
            "steps": steps, "texts": texts, "report": report_path, "markdown": md,
            "triage": texts.get("core_target_triage", "")}


def _compose_markdown(path: str, steps: list[dict], texts: dict, report_file: str) -> str:
    head = ["## 快速结论（wk-复刻 自动生成）", "", f"- 目标：`{path}`",
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- 完成 {sum(1 for s in steps if s['ok'])}/{len(steps)} 步", ""]
    for tool in ("core_target_triage", "android_package_show", "web_site_capture",
                 "core_overview_show", "native_strings_browse", "native_functions_list",
                 "core_evidence_show"):
        if tool in texts:
            head += [f"**{tool}**", "", "```", _humanize(texts[tool], tool)[:3000], "```", ""]
    body = ""
    if report_file and Path(report_file).exists():
        try:
            body = Path(report_file).read_text(encoding="utf-8", errors="replace")
        except Exception:
            body = ""
    return "\n".join(head) + ("\n---\n\n" + body if body else "")


# ----------------------------------------------------------------------------
# 批量任务：多目标 × 勾选项，边跑边报进度，最后合并成一份报告
# ----------------------------------------------------------------------------
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _new_job(targets: list[str], checks: list[str]) -> str:
    jid = f"j{int(time.time()*1000)%1000000}"
    job = {"id": jid, "targets": targets, "checks": checks, "status": "running",
           "done": 0, "total": len(targets), "current": "", "results": [],
           "merged": "", "started": time.strftime("%Y-%m-%d %H:%M:%S"), "error": ""}
    with JOBS_LOCK:
        JOBS[jid] = job
    threading.Thread(target=_run_job, args=(jid,), daemon=True).start()
    return jid


def _run_job(jid: str) -> None:
    job = JOBS[jid]
    try:
        for i, t in enumerate(job["targets"], 1):
            job["current"] = t
            job["index"] = i
            try:
                res = analyze_target(t, job["checks"])
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "target": t, "name": Path(t).stem if not _is_url(t) else t,
                       "error": str(exc), "steps": [], "markdown": f"## {t}\n\n失败：{exc}\n"}
            job["results"].append(res)
            job["done"] = i
        job["merged"] = _write_merged(job)
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(exc)
    finally:
        log(f"批量任务 {jid} 结束：{job['status']} {job['done']}/{job['total']}")


def _write_merged(job: dict) -> str:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = REPORT_DIR / f"wk-合并报告-{stamp}.md"
    lines = [f"# wk-复刻 合并报告", "",
             f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
             f"- 目标数：{len(job['results'])}",
             f"- 分析项：{', '.join(job['checks'])}", "",
             "| # | 目标 | 结果 | 步骤 | 报告 |", "|---|---|---|---|---|"]
    for i, r in enumerate(job["results"], 1):
        ok = sum(1 for s in r.get("steps", []) if s["ok"])
        tot = len(r.get("steps", []))
        lines.append(f"| {i} | `{r['target']}` | {'成功' if r.get('ok') else '失败'} | {ok}/{tot} | "
                     f"{Path(r['report']).name if r.get('report') else '—'} |")
    lines.append("")
    for i, r in enumerate(job["results"], 1):
        lines += [f"---", "", f"# {i}. {r['target']}", ""]
        if not r.get("ok"):
            lines += [f"> 失败：{r.get('error')}", ""]
            continue
        for s in r.get("steps", []):
            mark = "✓" if s["ok"] else "✗"
            lines += [f"- {mark} {s['label']}（{s['tool']}，{s['chars']} 字符）"]
        lines += ["", r.get("markdown", ""), ""]
    out.write_text("\n".join(lines), encoding="utf-8")
    return str(out)


# ----------------------------------------------------------------------------
# 命令台：解析 `wk <工具> [参数]`（也认 dk 前缀）
# ----------------------------------------------------------------------------
TOOL_ALIASES = {t["name"]: t for t in []}  # 占位，启动后填充


def _alias_map() -> dict:
    m = {}
    for t in ENGINE.tools:
        m[t["name"]] = t["name"]
        m[t["name"].replace("_", "-")] = t["name"]
    return m


def _humanize(text: str, tool: str) -> str:
    """引擎回的是 JSON 台账；控制台里给人看，压成可读摘要。"""
    try:
        d = json.loads(text)
    except Exception:
        return text
    if not isinstance(d, dict):
        return text
    r = d.get("result") if isinstance(d.get("result"), dict) else d
    out: list[str] = []
    for k in ("plain_english", "description"):
        v = r.get(k)
        if isinstance(v, str) and v and v not in out:
            out.append(v)
    for k in ("format", "format_name", "kind", "architecture", "bits", "operating_system",
              "entry_point", "sha256", "stripped", "packed", "total", "examined", "count",
              "name", "path", "target_id"):
        if k in r and not isinstance(r[k], (dict, list)):
            out.append(f"{k}: {r[k]}")
    for k in ("libraries", "toolchain_hints", "next_steps"):
        v = r.get(k)
        if isinstance(v, list) and v:
            if k == "next_steps":
                items = [x.get("tool") for x in v if isinstance(x, dict) and x.get("tool")]
                if items:
                    out.append("建议下一步: " + ", ".join(items[:8]))
            elif k == "libraries":
                out.append("导入库: " + ", ".join(str(x) for x in v[:14]))
    if not out:
        out = [json.dumps(r, ensure_ascii=False, indent=1)[:4000]]
    body = "\n".join(out)
    if "evidence" in d and isinstance(d["evidence"], list):
        body += f"\n（证据 {len(d['evidence'])} 条）"
    return body[:8000]


def _humanize_evidence(text: str) -> str:
    """把证据台账 JSON 压成「编号 - 操作 - 结论」几行，方便模型直接引用。"""
    try:
        d = json.loads(text)
    except Exception:
        return text[:2000]

    def find_list(o):
        if isinstance(o, list) and o and isinstance(o[0], dict):
            return o
        if isinstance(o, dict):
            for k in ("records", "evidence", "items", "entries"):
                v = o.get(k)
                if isinstance(v, list) and v:
                    return v
            for v in o.values():
                r = find_list(v)
                if r:
                    return r
        return None

    lst = find_list(d)
    if not lst:
        return json.dumps(d, ensure_ascii=False, indent=1)[:2000]
    lines = []
    for e in lst[:20]:
        if not isinstance(e, dict):
            continue
        eid = e.get("id") or e.get("evidence_id") or "?"
        op = e.get("operation") or e.get("tool") or ""
        summ = e.get("summary")
        if not summ:
            r = e.get("result")
            if isinstance(r, dict):
                summ = r.get("summary") or r.get("plain_english")
            elif isinstance(r, str):
                summ = r
        summ = (summ or "").strip().replace("\n", " ")
        lines.append(f"{eid} - {op} - {summ[:160]}")
    return f"共 {len(lst)} 条\n" + "\n".join(lines)


def _friendly(err: str) -> str:
    """把引擎的英文错误翻成一句能照做的中文。"""
    low = err.lower()
    if "nothing is open yet" in low:
        return '还没有打开目标。先执行：wk core-target-open {"path":"<目标的绝对路径>"}'
    m = re.search(r"missing field [`'\"]([^`'\"]+)[`'\"]", err)
    if m:
        f = m.group(1)
        return f'缺参数 {f}。用法：wk <工具名> {{"{f}":"..."}}'
    if "bad_input" in low or "invalid params" in low:
        return f"参数不对（引擎原话）：{err}"
    if "not_found" in low and "path" in low:
        return f"路径不存在或读不到：{err}"
    if "unsupported" in low:
        return f"这个目标不支持该工具：{err}"
    if "clean room" in low:
        return f"Clean room 模式拦下了读取内部结构的工具，请用 Deep 模式（本程序默认 Deep）：{err}"
    return err


def _lenient_json(text: str) -> dict:
    """Windows 路径里常写成单反斜杠（D:\\x.exe），直接 json.loads 会失败，这里自动补成双斜杠。"""
    try:
        return json.loads(text)
    except Exception:
        fixed = re.sub(r'(?<!\\)\\(?!["\\/bfnrtu])', r"\\\\", text)
        return json.loads(fixed)


def run_command(line: str) -> dict:
    line = line.strip()
    low = line.lower()
    if low.startswith("wk "):
        line = line[3:].strip()
    elif low.startswith("dk "):
        line = line[3:].strip()
    if not line:
        raise EngineError("空指令")
    tool = None
    rest = ""
    if "{" in line:
        idx = line.index("{")
        tool = line[:idx].strip()
        rest = line[idx:]
    else:
        parts = line.split(None, 1)
        tool, rest = parts[0], (parts[1] if len(parts) > 1 else "")

    if tool in ("tools", "help"):
        kw = rest.strip().lower()
        rows = []
        for t in ENGINE.tools:
            title = (t.get("annotations") or {}).get("title", "")
            desc = (t.get("description") or "")
            if not kw or kw in t["name"].lower() or kw in desc.lower() or kw in title.lower():
                rows.append(f"{t['name']}\t{title}\t{desc[:110]}")
        return {"ok": True, "tool": "tools", "arguments": {"q": kw},
                "text": f"共 {len(rows)} 个工具（关键词：{kw or '全部'}）\n" + "\n".join(rows[:120])}

    aliases = _alias_map()
    tool = aliases.get(tool) or aliases.get(tool.replace("-", "_"))
    if not tool:
        raise EngineError(f"未知工具：{tool}（`wk tools` 可列出全部）")

    args: dict = {}
    if rest.strip().startswith("{"):
        try:
            args = _lenient_json(rest)
        except Exception as exc:
            raise EngineError(f"参数不是合法 JSON：{exc}")
    elif rest.strip():
        # 单个位置参数：按工具习惯映射
        val = rest.strip().strip('"').strip("'")
        if tool in ("native_strings_find",):
            args = {"pattern": val}
        elif tool.startswith(("core_target_open", "core_target_triage", "core_investigation_show", "native_")):
            args = {"path": val} if tool in ("core_target_open", "core_target_triage") else {}
            if tool == "native_strings_find":
                args = {"pattern": val}
        else:
            args = {"path": val}

    text, _ = ENGINE.call_tool(tool, args)
    return {"ok": True, "tool": tool, "arguments": args,
            "text": _humanize(text, tool), "raw": text}


def safe_command(line: str) -> dict:
    try:
        return run_command(line)
    except EngineError as exc:
        raise EngineError(_friendly(str(exc)))


# ----------------------------------------------------------------------------
# HTTP 服务
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = f"wk-fuke/{VERSION}"
    protocol_version = "HTTP/1.1"

    # -- 基础 -------------------------------------------------------------
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text: str, code: int = 200, ctype: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def log_message(self, fmt, *args):  # 静音
        pass

    # -- 路由 -------------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p in ("/", "/index.html"):
            f = WEB_DIR / "index.html"
            if f.exists():
                return self._text(f.read_text(encoding="utf-8"), ctype="text/html; charset=utf-8")
            return self._text("<h1>wk-复刻</h1><p>缺 web/index.html</p>", 500, "text/html; charset=utf-8")
        if p == "/api/health":
            return self._json({
                "ok": True, "version": VERSION, "engine_ready": ENGINE.ready,
                "tools": len(ENGINE.tools),
                "server": getattr(ENGINE, "server_info", {}),
                "mcp_http": f"http://127.0.0.1:{self.server.server_port}/mcp",
                "uptime": int(time.time() - self.server.started_at),
            })
        if p == "/api/tools":
            q = (parse_qs(u.query).get("q", [""])[0] or "").lower()
            items = [{"name": t["name"], "title": (t.get("annotations") or {}).get("title", ""),
                      "description": (t.get("description") or "")[:160]} for t in ENGINE.tools]
            if q:
                items = [i for i in items if q in i["name"].lower() or q in i["description"].lower()
                         or q in i["title"].lower()]
            return self._json({"ok": True, "count": len(items), "tools": items[:400]})
        if p == "/api/file":
            rel = unquote(parse_qs(u.query).get("path", [""])[0])
            if not rel:
                return self._json({"ok": False, "error": "缺 path"}, 400)
            fp = (ROOT / rel).resolve()
            try:
                fp.relative_to(ROOT.resolve())
            except Exception:
                return self._json({"ok": False, "error": "越界路径"}, 403)
            if not fp.exists() or not fp.is_file():
                return self._json({"ok": False, "error": "文件不存在"}, 404)
            data = fp.read_bytes()
            ctype = "text/markdown; charset=utf-8" if fp.suffix == ".md" else "text/plain; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        if p == "/mcp":
            return self._sse()
        return self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        try:
            raw = self._body()
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            return self._json({"ok": False, "error": f"JSON 解析失败：{exc}"}, 400)

        try:
            if p == "/mcp":
                return self._mcp(data)
            if p == "/api/call":
                tool = data.get("tool") or data.get("name")
                args = data.get("arguments") or data.get("args") or {}
                text, _ = ENGINE.call_tool(tool, args)
                return self._json({"ok": True, "tool": tool, "text": text})
            if p == "/api/study":
                res = analyze_target(data.get("path", ""),
                                     data.get("checks") or ["what", "strings", "report"],
                                     int(data.get("strings", 80)))
                return self._json(res)
            if p == "/api/batch":
                targets = [t for t in (data.get("targets") or []) if t.strip()]
                if not targets:
                    return self._json({"ok": False, "error": "目标列表是空的"}, 400)
                checks = [c for c in (data.get("checks") or ["what", "strings", "report"])
                          if c in CHECK_IDS]
                jid = _new_job(targets, checks)
                return self._json({"ok": True, "job": jid, "total": len(targets)})
            if p == "/api/job":
                job = JOBS.get(data.get("id", ""))
                if not job:
                    return self._json({"ok": False, "error": "没有这个任务"}, 404)
                return self._json({"ok": True, **job})
            if p == "/api/clients":
                return self._json(clients_status())
            if p == "/api/clients/install":
                return self._json(install_client(data.get("id", "")))
            if p == "/api/clients/install-all":
                return self._json(install_all())
            if p == "/api/clients/uninstall":
                return self._json(uninstall_client(data.get("id", "")))
            if p == "/api/checks":
                return self._json({"ok": True, "checks": CHECKS})
            if p == "/api/build":
                res = run_build(data.get("target", ""), data.get("request", ""),
                                data.get("stack") or "自动选择")
                return self._json(res)
            if p == "/api/cmd":
                return self._json(safe_command(data.get("line", "")))
            if p == "/api/register-workbuddy":
                return self._json(register_workbuddy())
            if p == "/api/workbuddy-status":
                return self._json(workbuddy_status())
            if p == "/api/agents":
                return self._json(agents_status())
            if p == "/api/evidence":
                text, _ = ENGINE.call_tool("core_evidence_show", {"detail": "summary"})
                return self._json({"ok": True, "text": text})
            if p == "/api/open":
                target = (data.get("path") or "").strip()
                if not target:
                    return self._json({"ok": False, "error": "缺 path"}, 400)
                fp = Path(target)
                if not fp.exists():
                    return self._json({"ok": False, "error": "路径不存在"}, 404)
                if IS_WIN:
                    if fp.is_file():
                        subprocess.Popen(["explorer", "/select,", str(fp)])
                    else:
                        os.startfile(str(fp))  # noqa: S606
                return self._json({"ok": True, "path": str(fp)})
            return self._json({"ok": False, "error": "not found"}, 404)
        except EngineError as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            log("ERR " + traceback.format_exc())
            return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    # -- MCP over HTTP ----------------------------------------------------
    def _mcp(self, payload):
        batch = payload if isinstance(payload, list) else [payload]
        out = []
        for req in batch:
            method = req.get("method")
            if method == "initialize":
                proto = (req.get("params") or {}).get("protocolVersion") or "2024-11-05"
                out.append({"jsonrpc": "2.0", "id": req.get("id"), "result": {
                    "protocolVersion": proto if proto in ("2024-11-05", "2025-03-26", "2025-06-18") else "2024-11-05",
                    "capabilities": {"tools": {"listChanged": True}, "resources": {}, "prompts": {}},
                    "serverInfo": {"name": "wk-fuke", "version": VERSION},
                    "instructions": "wk-复刻：323 个逆向/分析工具。先用 core_target_open 打开绝对路径目标，"
                                    "再 core_target_triage / core_overview_show / core_investigation_show，"
                                    "需要证据时 core_evidence_show，写报告用 core_report_write。",
                }})
                continue
            if method == "notifications/initialized" or (method or "").startswith("notifications/"):
                continue
            if req.get("id") is None:
                try:
                    ENGINE.notify(method, req.get("params") or {})
                except Exception:
                    pass
                continue
            try:
                result = ENGINE.request(method, req.get("params") or {}, timeout=900)
                out.append({"jsonrpc": "2.0", "id": req.get("id"), "result": result})
            except EngineError as exc:
                out.append({"jsonrpc": "2.0", "id": req.get("id"),
                            "error": {"code": -32603, "message": str(exc)}})
        body = out[0] if not isinstance(payload, list) and out else out
        if isinstance(payload, list) and not out:
            return self._text("", 202)
        self._json(body)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(b": wk-fuke mcp\n\n")
            self.wfile.flush()
            while True:
                time.sleep(15)
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except Exception:
            return


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self.started_at = time.time()


# ----------------------------------------------------------------------------
# mcp-bridge：stdio 透传（给只支持 stdio 的客户端，如 WorkBuddy 的 stdio 配置）
# ----------------------------------------------------------------------------
def mcp_bridge() -> int:
    args = [str(ENGINE_EXE), "mcp", "--all-tools", "--deep", "--allow-run", "--project", str(SESSION)]
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(args, stdin=sys.stdin.buffer, stdout=sys.stdout.buffer,
                            stderr=sys.stderr.buffer, creationflags=CREATE_NO_WINDOW)
    _bind_child(proc)
    return proc.wait()


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------
def cmd_serve(args) -> int:
    url = f"http://{args.host}:{args.port}/"
    # 先看端口上是不是本程序的另一个实例——是就只开浏览器，不重复起引擎（避免会话文件锁冲突）
    try:
        urllib.request.urlopen(url + "api/health", timeout=3)
        print(f"已有实例在运行：{url}")
        if args.open:
            webbrowser.open(url)
        return 0
    except Exception:
        pass

    try:
        ENGINE.start()
    except Exception as exc:  # noqa: BLE001
        log(f"引擎启动失败：{exc}")
        print(f"引擎启动失败：{exc}", file=sys.stderr)
        return 1
    for d in (REPORT_DIR, PROJECT_DIR):
        d.mkdir(parents=True, exist_ok=True)
    try:
        srv = Server((args.host, args.port), Handler)
    except OSError as exc:
        print(f"端口 {args.port} 被占用（{exc}）。换一个：python wk-fuke.py serve --port 8766 --open")
        ENGINE.stop()
        return 1
    log(f"控制台：{url}")
    print(f"\n  wk-复刻 {VERSION} 已启动")
    print(f"  控制台      {url}")
    print(f"  MCP (HTTP)  {url}mcp")
    print(f"  工具数      {len(ENGINE.tools)}")
    try:
        st = workbuddy_status()
        print(f"  WorkBuddy   {'已接入' if st.get('registered') else '未接入 → 打开控制台第③页点一键接入'}")
    except Exception:
        pass
    print("  关闭窗口即停止\n")
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ENGINE.stop()
    return 0


def selftest() -> int:
    """内置自检：引擎、客户端表、接入回路、批量分析、MCP。"""
    rows: list[tuple[str, str, str]] = []

    def rec(name: str, ok: bool, detail: str, skip: bool = False) -> None:
        rows.append((name, "SKIP" if skip else ("PASS" if ok else "FAIL"), detail))
        print(f"{'SKIP' if skip else ('PASS' if ok else 'FAIL')} {name} :: {detail}", flush=True)

    rec("引擎文件", ENGINE_EXE.exists(),
        f"{(ENGINE_EXE.stat().st_size if ENGINE_EXE.exists() else 0)} 字节")

    st = clients_status()
    rec("客户端表", st["count"] == 17, f"17 个，已安装 {st['installed']}，已接入 {st['registered']}")

    try:
        before = client_status(_client("workbuddy-cn"))["registered"]
        install_client("workbuddy-cn")
        ok_i = client_status(_client("workbuddy-cn"))["registered"]
        rec("接入 WorkBuddy", ok_i, "写入成功并回读为已接入")
    except Exception as exc:  # noqa: BLE001
        rec("接入 WorkBuddy", False, str(exc))

    try:
        ENGINE.start()
        rec("引擎启动", ENGINE.ready, f"{len(ENGINE.tools)} 个工具")
    except Exception as exc:  # noqa: BLE001
        rec("引擎启动", False, str(exc))
        return 1

    try:
        res = analyze_target(str(ENGINE_EXE), ["what", "strings", "report"])
        ok_steps = sum(1 for s in res["steps"] if s["ok"])
        rec("单目标分析", ok_steps >= 3 and Path(res["report"]).exists() if res["report"] else False,
            f"{ok_steps}/{len(res['steps'])} 步，报告 {Path(res['report']).stat().st_size if res['report'] else 0} 字节")
    except Exception as exc:  # noqa: BLE001
        rec("单目标分析", False, str(exc))

    try:
        job_id = _new_job([str(ENGINE_EXE), str(ENGINE_EXE)], ["what", "report"])
        for _ in range(120):
            time.sleep(1)
            job = JOBS.get(job_id, {})
            if job.get("status") in ("done", "error"):
                break
        merged = job.get("merged", "")
        rec("批量分析", job.get("status") == "done" and merged and Path(merged).exists(),
            f"2 个目标，合并报告 {Path(merged).stat().st_size if merged and Path(merged).exists() else 0} 字节")
    except Exception as exc:  # noqa: BLE001
        rec("批量分析", False, str(exc))

    try:
        text, _ = ENGINE.call_tool("core_session_show", {})
        rec("工具调用", bool(text), f"core_session_show 返回 {len(text)} 字节")
    except Exception as exc:  # noqa: BLE001
        rec("工具调用", False, str(exc))

    ENGINE.stop()
    rec("清理进程", True, "引擎已停止")
    (WORK_DIR / "selftest.log").write_text(
        "\n".join(f"{s}\t{n}\t{d}" for n, s, d in rows), encoding="utf-8")

    bad = [r for r in rows if r[1] == "FAIL"]
    print("\n==== 汇总 ====")
    print(f"通过 {sum(1 for r in rows if r[1]=='PASS')}/{len(rows)}")
    for n, s, d in rows:
        if s == "FAIL":
            print("  未通过：", n, d)
    return 0 if not bad else 2


def main() -> int:
    ap = argparse.ArgumentParser(prog="wk-fuke", description="wk-复刻 免 API 版")
    ap.add_argument("--version", action="version", version=f"wk-复刻 {VERSION}")
    ap.add_argument("--mcp", action="store_true", help="stdio MCP 服务（给客户端调用）")
    ap.add_argument("--serve", action="store_true", help="启动控制台（默认端口 8765）")
    ap.add_argument("--selftest", action="store_true", help="内置自检")
    ap.add_argument("--port", type=int, default=8765, help="控制台端口")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="启动本地控制台 + MCP HTTP 服务")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--open", action="store_true", help="启动后自动打开浏览器")

    st = sub.add_parser("study", help="命令行一键分析目标")
    st.add_argument("path")
    st.add_argument("--strings", type=int, default=60)

    b = sub.add_parser("build", help="生成重建任务书 + 给模型的提示词")
    b.add_argument("target")
    b.add_argument("request")
    b.add_argument("--stack", default="自动选择")

    c = sub.add_parser("call", help="直接调用一个工具，如 wk-fuke.py call native_strings_find {\"pattern\":\"http\"}")
    c.add_argument("tool")
    c.add_argument("arguments", nargs="?", default="{}")

    sub.add_parser("mcp-bridge", help="stdio 透传 MCP（给 stdio 客户端）")

    sub.add_parser("register-workbuddy", help="把本程序写进 WorkBuddy 的 MCP 配置（自动备份）")

    ib = sub.add_parser("install", help="接入任意客户端：install <id> 或 install all")
    ib.add_argument("target", help="客户端 id（clients 命令可列出）或 all")

    sub.add_parser("clients", help="列出 17 个 AI 客户端的安装/接入状态")

    bt = sub.add_parser("batch", help="批量分析多个目标（每行一个路径）")
    bt.add_argument("file", help="目标清单 txt 文件，或直接给一个目标")
    bt.add_argument("--checks", default="what,strings,report")
    bt.add_argument("--strings", type=int, default=80)

    sub.add_parser("selftest", help="跑一遍内置自检")

    sub.add_parser("doctor", help="环境检查")

    args = ap.parse_args()
    if getattr(args, "selftest", False):
        return selftest()
    if getattr(args, "mcp", False):
        return mcp_bridge()
    if getattr(args, "serve", False):
        return cmd_serve(argparse.Namespace(host="127.0.0.1", port=args.port, open=True))
    if not args.cmd:
        return cmd_serve(argparse.Namespace(host="127.0.0.1", port=args.port, open=True))

    if args.cmd == "mcp-bridge":
        return mcp_bridge()

    if args.cmd == "selftest":
        return selftest()

    if args.cmd == "clients":
        st = clients_status()
        print(f"共 {st['count']} 个客户端：已安装 {st['installed']}，已接入 {st['registered']}\n")
        for c in st["clients"]:
            print(f"  {'+' if c['registered'] else ('-' if c['installed'] else ' '):1} "
                  f"{c['name']:18} {c['note']:12} {c['path']}")
        return 0

    if args.cmd == "install":
        try:
            res = install_all() if args.target == "all" else install_client(args.target)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print("\n下一步：重启对应客户端")
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"接入失败：{exc}", file=sys.stderr)
            return 1

    if args.cmd == "batch":
        targets = []
        p = Path(args.file)
        if p.exists() and p.is_file():
            targets = [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines()
                       if ln.strip() and not ln.strip().startswith("#")]
        else:
            targets = [args.file]
        if not targets:
            print("没有目标", file=sys.stderr)
            return 1
        for t in targets:
            try:
                res = analyze_target(t, [c for c in args.checks.split(",") if c], args.strings)
                ok = sum(1 for s in res["steps"] if s["ok"])
                print(f"[OK] {t}  {ok}/{len(res['steps'])} 步  报告：{res['report']}")
            except Exception as exc:  # noqa: BLE001
                print(f"[FAIL] {t}  {exc}")
        return 0

    if args.cmd == "register-workbuddy":
        try:
            res = register_workbuddy()
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print("\n下一步：重启 WorkBuddy，新对话里说「用 wk-复刻 打开 <路径>」")
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"写入失败：{exc}", file=sys.stderr)
            return 1

    if args.cmd == "doctor":
        ok = ENGINE_EXE.exists()
        print(f"引擎      : {'OK' if ok else '缺失'}  {ENGINE_EXE}")
        print(f"Python    : {sys.version.split()[0]}")
        print(f"工作目录  : {ROOT}")
        if ok:
            try:
                out = subprocess.run([str(ENGINE_EXE), "capabilities", "--format", "json"],
                                     capture_output=True, text=True, encoding="utf-8", timeout=120)
                cap = json.loads(out.stdout)
                print(f"引擎版本  : {cap.get('version')}")
                print(f"模式      : {cap.get('analysis_mode')}")
            except Exception as exc:  # noqa: BLE001
                print(f"引擎自检失败: {exc}")
        return 0

    if args.cmd == "serve":
        return cmd_serve(args)

    ENGINE.start()

    if args.cmd == "study":
        res = run_study(args.path, args.strings)
        print(res["markdown"])
        print(f"\n报告已保存：{res['report']}")
        ENGINE.stop()
        return 0

    if args.cmd == "build":
        res = run_build(args.target, args.request, args.stack)
        print(json.dumps({k: res[k] for k in ("project", "brief", "prompt_file")}, ensure_ascii=False, indent=2))
        ENGINE.stop()
        return 0

    if args.cmd == "call":
        text, _ = ENGINE.call_tool(args.tool, json.loads(args.arguments))
        print(text)
        ENGINE.stop()
        return 0

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
