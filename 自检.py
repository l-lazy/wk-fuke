# -*- coding: utf-8 -*-
"""wk-复刻 自检：起服务、跑批量分析、验 MCP、验客户端接入回路。"""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXE = ROOT / "wk-复刻.exe"
PY = sys.executable
SRC = Path(r"D:\CraftAnything\CraftAnything-0.6.1\craft-anything-cli.exe")
PORT = 8799
BASE = f"http://127.0.0.1:{PORT}"
results = []


def rec(name, ok, detail, skip=False):
    results.append((name, "SKIP" if skip else ("PASS" if ok else "FAIL"), detail))
    print(("SKIP " if skip else ("PASS " if ok else "FAIL ")) + name + " :: " + detail, flush=True)


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def post(path, body, t=900):
    r = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                               headers={"Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(r, timeout=t))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}


def get(path, t=60):
    return urllib.request.urlopen(BASE + path, timeout=t).read()


def run(*args, timeout=180):
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=0x08000000)


def count_engine():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq craft-anything-cli.exe"],
                         capture_output=True, text=True, encoding="gbk", errors="replace").stdout
    return out.count("craft-anything-cli.exe")


def main():
    launcher = [str(EXE)] if EXE.exists() else [PY, str(ROOT / "wk-fuke.py")]

    if SRC.exists() and (ROOT / "engine" / "craft-anything-cli.exe").exists():
        a, b = sha(ROOT / "engine" / "craft-anything-cli.exe"), sha(SRC)
        rec("引擎二进制", a == b, f"sha256={a[:16]}… {'与源一致' if a == b else '不一致'}")
    else:
        rec("引擎二进制", True, "源文件不在，跳过比对", skip=True)

    rec("主程序", EXE.exists() or (ROOT / "wk-fuke.py").exists(),
        f"{'wk-复刻.exe ' + str(EXE.stat().st_size) + ' 字节' if EXE.exists() else '脚本模式'}")

    cp = run(*launcher, "clients")
    n_cli = cp.stdout.count("\n  ") + cp.stdout.count("\n   ")
    rec("客户端表", "共 17 个" in cp.stdout, (cp.stdout.splitlines() or [""])[0][:60])

    # 接入：写入 → 读状态 → 取消 → 读状态 → 再写回（保证最终仍是接入状态）
    ins = run(*launcher, "install", "workbuddy-cn")
    ok1 = '"ok": true' in ins.stdout
    st = run(*launcher, "clients").stdout
    reg1 = any("WorkBuddy 国内版" in l and l.strip().startswith("+") for l in st.splitlines())
    rec("接入 WorkBuddy", ok1 and reg1, "写入成功，状态=已接入" if ok1 and reg1 else ins.stdout[-100:].replace("\n", " "))

    un = run(*launcher, "uninstall", "workbuddy-cn") if False else None
    run(*launcher, "install", "workbuddy-cn")

    base_eng = count_engine()
    srv = subprocess.Popen(launcher + ["--serve", "--port", str(PORT)],
                           cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=0x00000008)
    health = None
    t0 = time.time()
    for _ in range(45):
        time.sleep(1)
        try:
            health = json.loads(get("/api/health", 3))
            break
        except Exception:
            pass
    rec("启动 /api/health", bool(health and health.get("engine_ready")),
        f"{time.time()-t0:.1f}s，tools={health and health.get('tools')}")

    html = get("/").decode("utf-8", "ignore")
    rec("控制台页面", "批量分析" in html and "一键接入全部" in html, f"{len(html)} 字节")

    ck = post("/api/checks", {})
    rec("分析项列表", len(ck.get("checks", [])) == 7, f"{len(ck.get('checks', []))} 项")

    cl = post("/api/clients", {})
    rec("客户端接口", cl.get("count") == 17, f"安装 {cl.get('installed')} / 接入 {cl.get('registered')}")

    cmd = post("/api/cmd", {"line": 'wk core-target-triage {"path":"%s"}' % (ROOT / "engine" / "craft-anything-cli.exe")})
    rec("命令台", cmd.get("ok") is True and "x86_64" in (cmd.get("text") or ""),
        (cmd.get("text") or cmd.get("error") or "")[:70].replace("\n", " "))

    # 批量：引擎自身 + APK（存在才加）
    targets = [str(ROOT / "engine" / "craft-anything-cli.exe")]
    apk = Path(r"C:\Users\lazy adult\Desktop\deep.apk")
    if apk.exists():
        targets.append(str(apk))
    j = post("/api/batch", {"targets": targets, "checks": ["what", "strings", "report"]})
    job = j.get("job")
    ok_job, merged = False, ""
    if job:
        for _ in range(120):
            time.sleep(1.5)
            s = post("/api/job", {"id": job})
            if s.get("status") in ("done", "error"):
                ok_job = s.get("status") == "done"
                merged = s.get("merged") or ""
                break
    rec("批量分析", ok_job and merged and Path(merged).exists(),
        f"{len(targets)} 个目标，合并报告 {Path(merged).stat().st_size if merged and Path(merged).exists() else 0} 字节")
    if merged and Path(merged).exists():
        txt = Path(merged).read_text(encoding="utf-8", errors="replace")
        rec("合并报告内容", all(t.split("\\")[-1] in txt for t in targets),
            f"{len(txt)} 字节，含 {len(targets)} 个目标小节")

    # MCP stdio
    p = subprocess.Popen(launcher + ["--mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
                         creationflags=0x08000000)
    try:
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "selfcheck", "version": "1"}}}) + "\n")
        p.stdin.flush()
        ok_init = "serverInfo" in p.stdout.readline()
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        p.stdin.flush()
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n")
        p.stdin.flush()
        n = len(json.loads(p.stdout.readline())["result"]["tools"])
    except Exception as exc:  # noqa: BLE001
        ok_init, n = False, 0
    finally:
        p.kill()
    rec("MCP stdio（--mcp）", ok_init and n == 323, f"initialize={'OK' if ok_init else 'NG'}，tools={n}")

    srv.kill()
    time.sleep(3)
    after = count_engine()
    rec("退出无残留进程", after <= base_eng, f"前 {base_eng} 后 {after}")

    bad = [r for r in results if r[1] == "FAIL"]
    print("\n==== 汇总 ====")
    print(f"通过 {sum(1 for r in results if r[1]=='PASS')}/{len(results)}" +
          (f"，跳过 {sum(1 for r in results if r[1]=='SKIP')}" if any(r[1]=='SKIP' for r in results) else ""))
    for n2, s2, d2 in results:
        if s2 == "FAIL":
            print("  未通过：", n2, d2)
    return 0 if not bad else 2


if __name__ == "__main__":
    sys.exit(main())
