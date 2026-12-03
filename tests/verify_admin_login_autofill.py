#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发码后台登录页：手机浏览器能自动填充 + 「记住设备」（2026-12-03）。

**为什么要有这个测试**

用户反馈：「在安卓手机访问发码平台，登录时不用每次输入密码，手机浏览器
明明已经保存了密码，但现在每次登录发码平台还让我手动输入。」

根因不是浏览器，是登录表单本身（`sphdl_admin.py` 的 `_login_form`）：
  ① 只有一个口令栏、**没有账号栏** —— Chrome/Edge/三星浏览器的密码库按
     「账号 + 口令」成对保存，没账号栏的表单存下来是「无用户名」条目，
     回访时匹配不上，于是不填；
  ② 口令栏带 `autofocus` —— 一进页面就抢焦点弹键盘，自动填充气泡被顶掉；
  ③ 没有 autocomplete 提示，浏览器只能猜。
附加：会话只存进程内存 + 12 小时过期，服务一重启就全员掉线。

**跑法**：python tests/verify_admin_login_autofill.py
起一个**临时实例**（口令文件 / 会话文件都指到临时目录），不碰生产数据。
"""
import http.cookiejar
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRV = ROOT / "server" / "sphdl_admin.py"
PY = sys.executable

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"  {'[PASS]' if cond else '[FAIL]'} {name}" + (f"  {detail}" if detail else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def opener(jar=None):
    hs = [NoRedirect()]
    if jar is not None:
        hs.append(urllib.request.HTTPCookieProcessor(jar))
    return urllib.request.build_opener(*hs)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="sphdl_login_"))
    token_file = tmp / "admin_token"
    sess_file = tmp / "sessions.json"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ,
               SPHDL_ADMIN_PORT=str(port),
               SPHDL_ADMIN_BIND="127.0.0.1",
               SPHDL_ADMIN_TOKEN_FILE=str(token_file),
               SPHDL_ADMIN_SESS_FILE=str(sess_file))
    proc = None

    def start():
        nonlocal proc
        proc = subprocess.Popen([PY, str(SRV)], cwd=str(ROOT / "server"), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            try:
                with urllib.request.urlopen(base + "/health", timeout=0.5) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        raise SystemExit("adm 服务没起来")

    def stop():
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(6)
            except Exception:
                proc.kill()

    def get(path, jar=None):
        try:
            r = opener(jar).open(base + path, timeout=8)
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)

    def post(path, data, jar=None):
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(base + path, data=body, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            r = opener(jar).open(req, timeout=8)
            return r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)

    try:
        start()
        token = token_file.read_text(encoding="utf-8").strip()

        # ── A 表单结构：浏览器认不认它是登录表单，全看这几条 ──
        print("\nA 登录页是标准登录表单")
        st, htm, _ = get("/login")
        check("A1 GET /login 200", st == 200, f"HTTP {st}")
        check("A2 有账号栏 autocomplete=username（缺了就别想自动填充）",
              'autocomplete="username"' in htm)
        check("A3 口令栏 autocomplete=current-password",
              'autocomplete="current-password"' in htm)
        check("A4 没有 autofocus（否则键盘一进来就顶掉填充气泡）",
              "autofocus" not in htm)
        check("A5 账号栏默认留空（旧密码库存的是无用户名条目，预填会匹配不上）",
              'value=""' in htm, "")
        check("A6 口令栏 name 仍是 pw（旧版本保存的密码库/旧测试都靠它）",
              'name="pw"' in htm)
        check("A7 表单 id=loginform + autocomplete=on",
              'id="loginform"' in htm and 'autocomplete="on"' in htm)
        check("A8 显式 type=submit（别只靠 button 默认值）",
              'type="submit"' in htm)
        check("A9 有「记住这台设备」且默认勾选",
              'name="remember"' in htm and re.search(r'name="remember"[^>]*checked', htm) is not None)

        # ── B 勾记住 → 30 天 Cookie ──
        print("\nB 勾「记住」→ 30 天")
        jar = http.cookiejar.CookieJar()
        st, _, hd = post("/login", {"u": "", "pw": token, "remember": "1"}, jar)
        ck = hd.get("Set-Cookie", "")
        m = re.search(r"Max-Age=(\d+)", ck)
        check("B1 口令对口令 → 303", st == 303, f"HTTP {st}")
        check("B2 Cookie Max-Age = 30 天",
              bool(m) and int(m.group(1)) == 30 * 24 * 3600, ck)
        check("B3 Cookie HttpOnly + SameSite=Lax",
              "HttpOnly" in ck and "SameSite=Lax" in ck, ck)
        _saved = {}
        try:
            _saved = json.loads(sess_file.read_text(encoding="utf-8"))
        except Exception:
            pass
        check("B4 会话已落盘（重启不掉线的前提）",
              sess_file.exists() and len(_saved) >= 1, f"条数={len(_saved)}")
        # 权限位只在 POSIX 上有意义：Windows 的 os.chmod 只能切只读位，
        # 660/600 都表现成 666，这里若也判 0600 会是一条永远红的假断言。
        if os.name == "posix":
            check("B4b 会话文件权限 0600（sid 是免密凭据）",
                  oct(stat.S_IMODE(sess_file.stat().st_mode)) == "0o600",
                  oct(stat.S_IMODE(sess_file.stat().st_mode)))
        else:
            print("  [SKIP] B4b 文件权限（Windows 无 POSIX 权限位，改在 Linux 上验）")

        # ── C 不勾记住 → 12 小时（不能一律 30 天） ──
        print("\nC 不勾「记住」→ 12 小时")
        jar3 = http.cookiejar.CookieJar()
        st, _, hd = post("/login", {"pw": token}, jar3)
        ck3 = hd.get("Set-Cookie", "")
        m3 = re.search(r"Max-Age=(\d+)", ck3)
        check("C1 只提交 pw（老表单/脚本）也能登录 → 303", st == 303, f"HTTP {st}")
        check("C2 Max-Age = 12 小时",
              bool(m3) and int(m3.group(1)) == 12 * 3600, ck3)

        # ── D 带 Cookie 能进首页 ──
        print("\nD 会话可用")
        st, htm, _ = get("/", jar)
        check("D1 带 Cookie 进首页 200 且不是登录页",
              st == 200 and "请输入管理口令" not in htm, f"HTTP {st}")

        # ── E 重启服务不掉线（「每次都要重登」的另一半原因） ──
        print("\nE 服务重启后同一 Cookie 仍有效")
        stop()
        start()
        st, htm, _ = get("/", jar)
        check("E1 重启后仍能进首页（会话已落盘）",
              st == 200 and "请输入管理口令" not in htm, f"HTTP {st}")

        # ── F 登出立刻失效（否则 30 天里旧 sid 一直能用） ──
        print("\nF 登出即失效")
        # 先记下当前 sid —— 登出的应答会把 Cookie 清掉（Max-Age=0），
        # 事后再从 jar 里翻就翻不到了。
        _sid = ""
        for c in jar:
            if c.name == "sid":
                _sid = c.value
        st, _, _ = get("/logout", jar)
        check("F1 /logout 303", st == 303, f"HTTP {st}")
        st, htm, _ = get("/", jar)
        check("F2 登出后同一 Cookie 回到登录页", "请输入管理口令" in htm, f"HTTP {st}")
        left = json.loads(sess_file.read_text(encoding="utf-8")) if sess_file.exists() else {}
        check("F3 登出的那条 sid 已从服务端抹掉（不是只清了浏览器 Cookie）",
              bool(_sid) and _sid not in left, f"sid={'有' if _sid else '无'} 剩余={len(left)}")

        # ── G 口令错误：给提示 + 回填账号 + 不发会话 ──
        print("\nG 口令错误")
        jar2 = http.cookiejar.CookieJar()
        st, htm, _ = post("/login", {"u": "boss", "pw": "wrong-xyz", "remember": "1"}, jar2)
        check("G1 200 + 明确提示口令错误", st == 200 and "口令错误" in htm, f"HTTP {st}")
        check("G2 回填刚提交的账号（浏览器靠账号匹配，回填错了会一直填不上）",
              'value="boss"' in htm)
        st, htm, _ = get("/", jar2)
        check("G3 错误口令不发会话", "请输入管理口令" in htm, f"HTTP {st}")

        # ── H 安全边界：口令仍是唯一凭据，账号栏不参与校验 ──
        print("\nH 账号栏不参与校验（避免引入第二个密码）")
        jar4 = http.cookiejar.CookieJar()
        st, _, hd = post("/login", {"u": "随便写点什么", "pw": token}, jar4)
        check("H1 账号栏填任意值 + 正确口令 → 仍能登录", st == 303, f"HTTP {st}")
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)

    bad = [r for r in results if not r[1]]
    print(f"\nRESULT: {'ALL PASS' if not bad else 'FAIL'} "
          f"({len(results) - len(bad)}/{len(results)})")
    for n, _, d in bad:
        print(f"  ✗ {n}  {d}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
