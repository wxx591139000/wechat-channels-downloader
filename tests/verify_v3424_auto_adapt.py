# -*- coding: utf-8 -*-
"""v3.4.24 守卫：新旧微信都在**后台**自动适配，界面上不出现任何版本按钮。

为什么要这条：
  2026-11-25 用户两次实测反馈 ——
    ① 「界面没有【🔧 微信 4.2 兼容】」（说明书却拿它当唯一出路）
    ② 「新版、旧版微信应该在后台自动适配」
  这两句其实是同一个问题的两面：**把内部适配过程暴露给客户**。
  按钮藏在说明窗口底栏，客户从没见过；日志里又一直说「liteapp 渲染仍开着」，
  客户以为必须先做点什么。

  所以本守卫锁三件事：
    A. 界面上没有任何「微信 4.2 兼容」按钮 / 对话框（源码 + 真建窗口）
    B. 用户可见文案（界面说明 / 用户手册 / 弹窗 / 日志）不提这个按钮，
       也不出现 liteapp / handleFinder / object_desc 这类内部词
    C. 适配成功/失败的信号只进**文件日志**，不弹到界面日志 —— 即「后台自动」

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3424_auto_adapt.py
"""
import re
import sys
import tempfile
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vadapt_"))
os.environ["SPHDL_LOG_DIR"] = str(_TMP / "logs")

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"{'[PASS]' if ok else '[FAIL]'} {name}" + (f"  | {detail}" if detail else ""))


GUI = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
ADDON = (ROOT / "sphdl" / "addon.py").read_text(encoding="utf-8")
PIPE = (ROOT / "sphdl" / "pipeline.py").read_text(encoding="utf-8")
LITE = (ROOT / "sphdl" / "liteapp.py").read_text(encoding="utf-8")
MANUAL = (ROOT / "usage_instructions_v20.txt").read_text(encoding="utf-8")

from sphdl.gui import GUIDE_TEXT                                  # noqa: E402

GUIDE = GUIDE_TEXT


def _code_lines(src):
    """去掉整行注释与文档字符串行，只留会跑到用户眼前的代码。"""
    out = []
    for ln in src.splitlines():
        s = ln.strip()
        if s.startswith("#"):
            continue
        out.append(ln)
    return out


# ───────────────── A. 界面上没有这个按钮 ─────────────────
print("\n== A. 界面上没有任何「微信 4.2 兼容」按钮/对话框 ==")

check("A1 源码里没有 btn_wx42 控件", "btn_wx42" not in GUI)
check("A2 源码里没有 _open_wx42_dialog",
      "def _open_wx42_dialog" not in GUI)
check("A3 源码里没有 _wx42_apply / _wx42_revert",
      "def _wx42_apply" not in GUI and "def _wx42_revert" not in GUI)
check("A4 「退出微信」能力保留（抓不到弹窗还在用）",
      "def _wx42_try_kill_wechat" in GUI)

# 真建一次界面，数按钮 —— 文档说「界面没有」，就得真的没有
import tkinter as tk                                              # noqa: E402

_real_tk = tk.Tk


class _Hidden(tk.Tk):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.withdraw()


def _buttons(w):
    out = []
    try:
        if w.winfo_class() in ("Button", "TButton"):
            try:
                out.append(str(w.cget("text")))
            except Exception:                                     # noqa: BLE001
                pass
        for c in w.winfo_children():
            out.extend(_buttons(c))
    except Exception:                                             # noqa: BLE001
        pass
    return out


from sphdl import gui as G                                        # noqa: E402

_real_toplevel = tk.Toplevel
G.RECORDS_FILE = _TMP / "records.json"


class _HiddenTop(_real_toplevel):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.withdraw()


try:
    G.tk.Tk = _Hidden
    tk.Toplevel = _HiddenTop
    App = G.App()
    try:
        _b = _buttons(App.root)
        check("A5 主界面没有 4.2 兼容按钮",
              not any("4.2" in x and "兼容" in x for x in _b), str(_b)[:150])
    finally:
        try:
            App.root.destroy()
        except Exception:                                         # noqa: BLE001
            pass
except Exception as e:                                            # noqa: BLE001
    import traceback
    traceback.print_exc()
    check("A5 主界面没有 4.2 兼容按钮", False, f"{type(e).__name__}: {e}")
finally:
    G.tk.Tk = _real_tk
    tk.Toplevel = _real_toplevel

# ───────────── B. 用户可见文案不暴露内部概念 ─────────────
print("\n== B. 用户可见文案：不提按钮、不出现内部词 ==")

for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    check(f"B1 {label} 不提「微信 4.2 兼容」按钮", "微信 4.2 兼容" not in text)
    bad = [w for w in ("liteapp", "LiteApp", "handleFinder", "object_desc",
                       "webpack") if w.lower() in text.lower()]
    check(f"B2 {label} 不出现内部词", not bad, str(bad))
    check(f"B3 {label} 明说不用改微信任何设置", "不用改微信" in text)
    check(f"B4 {label} 明说新旧微信都支持、自动识别",
          "都支持" in text and "自动识别" in text)

# 日志文案（客户会截图发客服）也不该出现内部词。
# ★ 用 AST 只抓「真正会显示给用户的调用参数」—— 直接扫源码行会把
#   `if st.get("liteapp")` 这类代码判断和 docstring 一起算进来（假红）。
import ast                                                        # noqa: E402

_VISIBLE = {"error", "warn", "info", "ok", "showinfo", "showerror",
            "showwarning", "askyesno", "push_log"}
_SKIP = {"log_file"}       # 文件日志是客服排障用的，技术词可以留


def _visible_strings(path):
    """收集模块里所有会显示给用户的字面量（日志/弹窗/日志区）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []

    class V(ast.NodeVisitor):
        def visit_Call(self, node):
            fn = node.func
            name = ""
            if isinstance(fn, ast.Attribute):
                name = fn.attr
            elif isinstance(fn, ast.Name):
                name = fn.id
            if name in _VISIBLE and name not in _SKIP:
                parts = []
                for a in list(node.args) + [k.value for k in node.keywords]:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        parts.append(a.value)
                if parts:
                    out.append(("".join(parts), node.lineno))
            self.generic_visit(node)

    V().visit(tree)
    return out


for label, path in (("pipeline 错误日志", ROOT / "sphdl" / "pipeline.py"),
                    ("gui 日志/弹窗", ROOT / "sphdl" / "gui.py"),
                    ("addon 界面信号", ROOT / "sphdl" / "addon.py")):
    hits = []
    for txt, ln in _visible_strings(path):
        for w in ("liteapp", "handleFinder", "object_desc", "webpack"):
            if w.lower() in txt.lower():
                hits.append(f"L{ln}:{w}")
    check(f"B5 {label} 不含内部词", not hits, str(hits[:3]))

# ───────────── C. 适配信号只进文件日志（后台） ─────────────
print("\n== C. 适配成功/失败只落文件日志，不弹到界面 ==")

check("C1 启动检查的 4.2 状态走 logger.log_file",
      re.search(r'logger\.log_file\(\s*"debug"', GUI) is not None)
check("C2 启动检查不再用 push_log 播报 4.2",
      not re.search(r"push_log\([^)]{0,80}(liteapp|LiteApp|4\.2)", GUI, re.I))
check("C3 summary_line 只写文件日志",
      re.search(r'logger\.log_file\("debug", _line\)', GUI) is not None)
check("C4 addon 的「钩子已就绪」不再 logger.ok 弹到界面",
      "logger.ok(liteapp.summary_line())" not in ADDON)
check("C5 addon 改走 logger.log_file（留档可查）",
      "logger.log_file(\"ok\", liteapp.summary_line())" in ADDON)
check("C6 注入失败也不打 warn 吓人（不影响播放）",
      "logger.warn(f\"🛰️ LiteApp 钩子注入失败" not in ADDON)

# 「📋 复制日志」是客服唯一能看到这些信号的入口 —— 表头必须带一行状态
check("C7 复制日志表头带一行视频号渲染状态",
      "_wx42_state" in GUI and "微信视频号:" in GUI)

# ───────────── D. 后台能力仍在（只是不打扰） ─────────────
print("\n== D. 后台能力仍在：CLI 兜底 + 自动注入 ==")

from sphdl import wx42fix as W                                    # noqa: E402
from sphdl import liteapp as L                                    # noqa: E402

check("D1 wx42fix 读写/回滚能力仍在", all(
    hasattr(W, n) for n in ("status", "apply_fix", "revert_fix")))
check("D2 liteapp 自动注入仍在", all(
    hasattr(L, n) for n in ("append_loader", "summary_line")))
check("D3 主入口仍暴露 --wx42-* 给客服", all(
    f in (ROOT / "main.py").read_text(encoding="utf-8")
    for f in ("--wx42-status", "--wx42-fix", "--wx42-revert")))

# ─────────────────────────── 汇总 ───────────────────────────
print()
bad = [n for n, ok, _ in RESULTS if not ok]
print("=" * 66)
print(f"共 {len(RESULTS)} 项，失败 {len(bad)} 项"
      + ("" if not bad else "：" + " / ".join(bad)))
sys.exit(0 if not bad else 1)
