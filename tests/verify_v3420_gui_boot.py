# -*- coding: utf-8 -*-
"""v3.4.20 守卫：界面必须真能建起来（专治 `py_compile` 查不出的 NameError）。

事故：v3.4.19 把 `tk.Label(` 批量换成 `Lbl(` 时，`ttk.Label(` 的后缀恰好
命中，于是 27 处变成 `tLbl(`。`py_compile` 只做语法检查，**看不见未定义
名字**，打包也照常成功 —— 客户双击 exe 直接 NameError 闪退。

两层守卫：
  A 静态：AST 扫「被调用、但整个模块从未定义/导入」的裸名字（能抓 tLbl 这一类）
  B 动态：真建一个 App（隐藏窗口、临时 records.json），把 _build_ui 整条跑完

用法：python tests/verify_v3420_gui_boot.py
"""
import ast
import builtins
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vboot_"))
os.environ["SPHDL_LOG_DIR"] = str(_TMP / "logs")

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"{'[PASS]' if ok else '[FAIL]'} {name}" + (f"  | {detail}" if detail else ""))


# ---------------------------------------------------------------- A. 静态
def undefined_calls(src, filename="<src>"):
    """返回「被当成函数调用、但整个模块从未绑定过」的裸名字列表。

    判据很保守（宁可漏报，不可乱报）：
      · 只查 `f(...)` 形式（ast.Name），不查 `a.f(...)` / `a[0](...)`
      · 绑定来源取全集：模块级赋值、import、class/def、for/with/except 的 as、
        函数参数、以及**任何位置**的 Store（含函数内 import 与局部变量）
      · 再排除 builtins 与 `__name__` 这类魔法名
    """
    tree = ast.parse(src, filename=filename)
    bound = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__package__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                bound.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                bound.add(a.asname or a.name)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.Global):
            bound.update(node.names)

    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id not in bound:
                bad.append((node.lineno, node.func.id))
    return sorted(set(bad))


print("\n== A. 静态：调用了但从未定义的名字 ==")
# A0 先证明这把尺子本身有效（用本次事故的原样写法喂给它）
_demo = 'def f():\n    tLbl(1, text="x")\n'
check("A0 尺子自检：能抓出 tLbl 这类未定义调用",
      "tLbl" in [n for _, n in undefined_calls(_demo)])

GUI_SRC = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
_gui_bad = undefined_calls(GUI_SRC, "gui.py")
check("A1 gui.py 没有「调用但未定义」的名字", not _gui_bad,
      str(_gui_bad[:6]))

_all_bad = {}
for _py in sorted((ROOT / "sphdl").glob("*.py")):
    _b = undefined_calls(_py.read_text(encoding="utf-8"), _py.name)
    if _b:
        _all_bad[_py.name] = _b
check("A2 全包 sphdl/*.py 都没有未定义调用", not _all_bad,
      str({k: v[:3] for k, v in list(_all_bad.items())[:3]}))

# 事故原样锁死：ttk 控件名不许被截断成 tLbl/tFrame/tButton…
import re as _re
_trunc = sorted(set(_re.findall(r"(?<![.\w])(t[A-Z]\w*)\(", GUI_SRC)))
check("A3 gui.py 不存在被截断的 ttk 控件名（tLbl/tFrame/…）", not _trunc,
      str(_trunc[:6]))
check("A4 ttk.Label 仍在用（不是被整体删掉）",
      GUI_SRC.count("ttk.Label(") >= 20, str(GUI_SRC.count("ttk.Label(")))

# ---------------------------------------------------------------- B. 动态
print("\n== B. 动态：隐藏窗口真建一次界面 ==")
import tkinter as tk                                    # noqa: E402


class _HiddenTk(tk.Tk):
    """建好立刻 withdraw：不闪屏、不抢焦点（客户正在别的窗口打字）。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.withdraw()


from sphdl import gui as G                              # noqa: E402

G.RECORDS_FILE = _TMP / "records.json"
G.tk.Tk = _HiddenTk

def _deep_text(w, out=None, depth=0):
    """递归收集窗口里的 Text 内容（必须定义在使用之前）。"""
    if out is None:
        out = []
    if depth > 6:
        return out
    try:
        if w.winfo_class() == "Text":
            out.append(w.get("1.0", "end"))
    except Exception:                                   # noqa: BLE001
        pass
    try:
        for c in w.winfo_children():
            _deep_text(c, out, depth + 1)
    except Exception:                                   # noqa: BLE001
        pass
    return out


app = None
try:
    _t0 = time.time()
    app = G.App()
    _cost = time.time() - _t0
    check("B1 App() 能完整构建（_build_ui 跑通）", True, f"{_cost:.2f}s")
except Exception as e:                                  # noqa: BLE001
    import traceback
    traceback.print_exc()
    check("B1 App() 能完整构建（_build_ui 跑通）", False,
          f"{type(e).__name__}: {e}")

if app is not None:
    check("B2 root 是 Tk 且已隐藏", app.root.winfo_class() == "Tk"
          and not app.root.winfo_ismapped(), app.root.winfo_class())
    check("B3 状态栏建出来了", getattr(app, "status_bar", None) is not None
          and app.status_bar.winfo_class() == "TLabel")

    _lbl = [0]

    def _walk(w):
        for c in w.winfo_children():
            if c.winfo_class() in ("TLabel", "Label"):
                _lbl[0] += 1
            _walk(c)

    _walk(app.root)
    check("B4 界面上有标签控件（不是空壳）", _lbl[0] >= 10, f"{_lbl[0]} 个")

    check("B5 标题带版本号", "sphdl v" in app.root.title(), app.root.title())

    # 说明窗口是纯手工拼的 Tk，最容易在改名/改文案时打断 —— 真建一次
    try:
        app._open_guide()
        _win = [w for w in app.root.winfo_children()
                if w.winfo_class() == "Toplevel"]
        check("B6 【用户使用说明】窗口能建出来", bool(_win), f"{len(_win)} 个")
        _txt = []
        for w in _win:
            for c in w.winfo_children():
                _txt.extend(_deep_text(c))
        check("B7 说明书里没有字面星号（** 已被渲染/剥离）",
              all("**" not in t for t in _txt), str(_txt)[:60])
        for w in _win:
            w.destroy()
    except Exception as e:                              # noqa: BLE001
        import traceback
        traceback.print_exc()
        check("B6 【用户使用说明】窗口能建出来", False,
              f"{type(e).__name__}: {e}")


if app is not None:
    try:
        app.root.destroy()
    except Exception:                                   # noqa: BLE001
        pass

# ---------------------------------------------------------------- 汇总
print()
_bad = [n for n, ok, _ in RESULTS if not ok]
print(f"共 {len(RESULTS)} 项，失败 {len(_bad)} 项"
      + ("" if not _bad else "：" + " / ".join(_bad)))
sys.exit(0 if not _bad else 1)
