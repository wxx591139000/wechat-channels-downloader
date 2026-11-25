# -*- coding: utf-8 -*-
"""v3.4.21 守卫：用户文档只说「做什么/看到什么」，且新旧微信都要讲到。

为什么单独一条：v3.4.18~20 期间，用户文档里堆了 `handleFinder`、
`engineConfig.json`、`liteapp`、「一个 HTML 都抓不到」这类实现细节与
绝对化断言 —— 客户看不懂，而且一旦技术路线变了（4.2 有了 LiteApp 注入），
这些句子立刻变成错话。同时「旧版微信到底支不支持」文档里一个字没有。

覆盖：
  A. status() 三态（unsupported / web / liteapp）与「旧版不误改」
  B. 用户文档不许出现实现细节词与过期断言
  C. 界面说明与手册口径一致（都讲版本支持、都指向同一个按钮）
  D. 文档里"点「X」"的按钮必须真实存在于代码
  E. 三态下对话框给的按钮必须匹配（旧版不能出现 4.2 专属操作）
"""
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vdocs_"))
os.environ["SPHDL_LOG_DIR"] = str(_TMP / "logs")

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"{'[PASS]' if ok else '[FAIL]'} {name}" + (f"  | {detail}" if detail else ""))


GUIDE = None
MANUAL = (ROOT / "usage_instructions_v20.txt").read_text(encoding="utf-8")
SRC_ALL = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                    for p in sorted((ROOT / "sphdl").glob("*.py")))

# ─────────────────────────── A. 三态 ───────────────────────────
print("\n== A. status() 三态：旧版 / 4.2-网页 / 4.2-小程序 ==")

from sphdl import wx42fix as W                                    # noqa: E402

_real = W.status()
check("A1 本机 mode 是三种之一",
      _real.get("mode") in ("unsupported", "web", "liteapp"),
      str(_real.get("mode")))


def _fake_status(files):
    """在假 APPDATA 下造 engineConfig.json，返回 status()。"""
    base = Path(tempfile.mkdtemp(prefix="wxcfg_"))
    d = base / "Tencent" / "xwechat" / "radium" / "users" / "h1" / \
        "xworker" / "liteapp" / "local" / "packages" / "p1" / \
        "engineConfig" / "15" / "dist"
    d.mkdir(parents=True)
    for name, body in files.items():
        (d / name).write_text(body, encoding="utf-8")
    old = os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA")
    os.environ["APPDATA"] = str(base)
    os.environ["LOCALAPPDATA"] = str(base)
    try:
        return W.status()
    finally:
        if old[0] is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = old[0]
        if old[1] is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = old[1]


# 旧版微信：根本没有 xwechat 目录
_base_empty = Path(tempfile.mkdtemp(prefix="oldwx_"))
_old = os.environ.get("APPDATA")
os.environ["APPDATA"] = str(_base_empty)
os.environ["LOCALAPPDATA"] = str(_base_empty)
try:
    st_old = W.status()
finally:
    if _old is None:
        os.environ.pop("APPDATA", None)
    else:
        os.environ["APPDATA"] = _old

check("A2 无 xwechat 目录（旧版微信）→ unsupported",
      st_old["mode"] == "unsupported", st_old["mode"])
check("A3 旧版上不误判为需要改",
      st_old["applies"] is False and st_old["needed"] is False,
      f"applies={st_old['applies']} needed={st_old['needed']}")
check("A4 旧版上明说「直接支持/不需要」",
      ("直接支持" in st_old["note"]) and ("不需要" in st_old["note"]),
      st_old["note"][:40])
check("A5 旧版上 summary_line 为空（启动日志不打扰）",
      W.summary_line() in ("", None), repr(W.summary_line())[:40])

st_true = _fake_status({"engineConfig.json":
                        '{"featureSwitch": {"handleFinder": true}}'})
check("A6 handleFinder=true → liteapp",
      st_true["mode"] == "liteapp", st_true["mode"])

st_false = _fake_status({"engineConfig.json":
                         '{"featureSwitch": {"handleFinder": false}}'})
check("A7 handleFinder=false → web",
      st_false["mode"] == "web", st_false["mode"])

# ─────────────────── B. 用户文档不许有实现细节 ───────────────────
print("\n== B. 用户文档只写「做什么/看到什么」 ==")

from sphdl.gui import GUIDE_TEXT                                 # noqa: E402
GUIDE = GUIDE_TEXT

TECH = ["liteapp", "LiteApp", "handleFinder", "engineConfig", "sphdl-bak",
        "decode_key", "webpack", "res.wx.qq.com", "channels.weixin.qq.com",
        "内部通道", "接口上报", "HTML"]

for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    hit = [w for w in TECH if w.lower() in text.lower()]
    check(f"B1 {label} 不含实现细节词", not hit, str(hit))

ABS = ["一个 HTML 都抓不到", "不再走网络", "不再从网络下载", "完全不联网"]
for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    hit = [w for w in ABS if w in text]
    check(f"B2 {label} 不含绝对化断言", not hit, str(hit))

# 手册标题行是 `多平台视频下载器 v3.4.20 · 用户使用说明`，发版时由脚本写版本号
_body = "\n".join(MANUAL.splitlines()[2:])
# ★ 手册标题行在**仓库内**也必须跟 __version__ 一致。
#   打包时 release.py 会重写一次，所以用户拿到的不会错；
#   但仓库这份长期停在 v3.4.7（落后 14 个版本），谁读都误解 —— 这才是真过期。
_curver = re.search(r'__version__\s*=\s*"([\d.]+)"',
                    (ROOT / "sphdl/__init__.py").read_text(encoding="utf-8")).group(1)
_m = re.search(r"^多平台视频下载器\s+v(\d+\.\d+\.\d+)", MANUAL, re.M)
check("B3a 手册标题行版本号与 __version__ 一致",
      bool(_m) and _m.group(1) == _curver,
      f"标题={_m.group(1) if _m else None} / 代码={_curver}")

check("B3 手册正文不含内部版本号",
      not re.search(r"v\d+\.\d+\.\d+", _body),
      str(re.findall(r"v\d+\.\d+\.\d+", _body)[:3]))
check("B4 界面说明不含任何版本号",
      not re.search(r"v\d+\.\d+\.\d+", GUIDE),
      str(re.findall(r"v\d+\.\d+\.\d+", GUIDE)[:3]))

# 「回退/降级微信」不许当解法（"降档"是授权档位，不是微信版本）
BAD_SOLUTION = re.compile(r"(回退|降级)[^。\n]{0,10}(微信|4\.1)")
for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    hits = [m.group(0) for m in BAD_SOLUTION.finditer(text)]
    check(f"B5 {label} 不把「回退微信」当解法", not hits, str(hits))

# ──────────────────── C. 界面与手册口径一致 ────────────────────
print("\n== C. 两处口径必须一致（客户可能只看过其中一处） ==")

for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    check(f"C1 {label} 说明新旧版都支持、工具自动识别",
          ("都支持" in text) and ("自动识别" in text), "")
    check(f"C2 {label} 指向【🔧 微信 4.2 兼容】",
          "微信 4.2 兼容" in text, "")
    check(f"C3 {label} 提到改前备份/可还原",
          ("备份" in text) and ("还原" in text), "")

# ★ 用户明确要求：不要让人先判断"我是哪版微信"，工具自己认
BAD_PICK = re.compile(r"(你是|如果你是|请选择|选择你|先确认你).{0,10}(4\.2|版本|新版|旧版)")
for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    hits = [m.group(0) for m in BAD_PICK.finditer(text)]
    check(f"C6 {label} 不把「判断版本」推给用户", not hits, str(hits))

check("C4 手册仍保留三步上手（SOP）",
      "【三步上手（SOP）】" in MANUAL, "")
check("C5 手册仍以「出问题了怎么办」收尾",
      "出问题了怎么办" in MANUAL, "")

# ───────────── D. 文档里的按钮必须真的存在 ─────────────
print("\n== D. 「点「X」」里的 X 必须在代码里 ==")

ACT = re.compile(r"(?:点|点击|勾上|勾选|按|选)「([^」\n]{2,20})」")
# 不是本软件的按钮：Windows 系统对话框 / 微信自带
WHITELIST = {"更多信息", "仍要运行", "文件传输助手", "登录抖音",
             "微信 + 浏览器 + 本工具", "② 解析链接", "更多"}

def _core(w: str) -> str:
    """去掉 emoji / 箭头 / 圈号 / 空格，只留中文与字母数字。

    文档里写「📂 打开下载目录」「↩ 恢复网络代理」，而代码里的 text= 未必带
    这些图标前缀 —— 直接比字面会假红，比"纯文字核"才是稳的。
    """
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", w.replace("**", ""))


_WL = {_core(x) for x in WHITELIST}
_SRC_CORE = _core(SRC_ALL)
for label, text in (("界面说明", GUIDE), ("用户手册", MANUAL)):
    words = sorted(set(ACT.findall(text)))
    miss = []
    for w in words:
        c = _core(w)
        if len(c) < 2:          # 「更多」这类过短词不判
            continue
        if c in _WL or c in _SRC_CORE:
            continue
        miss.append(w)
    check(f"D1 {label} 提到的按钮都真实存在", not miss, str(miss[:5]))

# ─────────── E. 三态下对话框给的按钮必须匹配 ───────────
print("\n== E. 对话框按钮随状态变化（旧版不给 4.2 专属操作） ==")

import tkinter as tk                                             # noqa: E402


class _HiddenTk(tk.Tk):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.withdraw()


from sphdl import gui as G                                       # noqa: E402

G.RECORDS_FILE = _TMP / "records.json"
G.tk.Tk = _HiddenTk
App = G.App()


def _buttons(win):
    out = []

    def walk(w):
        for c in w.winfo_children():
            if c.winfo_class() == "Button":
                try:
                    out.append(c.cget("text"))
                except Exception:                            # noqa: BLE001
                    pass
            walk(c)

    walk(win)
    return out


def _open_with(stub):
    """用假 status 打开对话框，返回窗口里的按钮文案。"""
    try:
        if getattr(App, "_wx42_win", None) is not None:
            App._wx42_win.destroy()
    except Exception:                                        # noqa: BLE001
        pass
    App._wx42_win = None
    orig = W.status
    W.status = lambda: stub
    try:
        App._open_wx42_dialog()
        win = getattr(App, "_wx42_win", None)
        texts = _buttons(win) if win is not None else []
        if win is not None:
            win.destroy()
        App._wx42_win = None
        return texts
    finally:
        W.status = orig


_applied = {"texts": None}
try:
    App._open_wx42_dialog()          # 先真开一次，确认能建出来
    check("E0 本机状态下对话框能建出来",
          getattr(App, "_wx42_win", None) is not None, "")
    try:
        App._wx42_win.destroy()
    except Exception:                                        # noqa: BLE001
        pass
    App._wx42_win = None
except Exception as e:                                       # noqa: BLE001
    import traceback
    traceback.print_exc()
    check("E0 本机状态下对话框能建出来", False, f"{type(e).__name__}: {e}")

_t_unsup = _open_with({"applies": False, "needed": False, "liteapp": False,
                       "mode": "unsupported", "configs": [],
                       "note": "旧版微信，不需要处理"})
check("E1 旧版：不给「关闭小程序渲染」",
      not any("关闭小程序渲染" in t for t in _t_unsup), str(_t_unsup))
check("E2 旧版：不给「还原为微信默认」",
      not any("还原为微信默认" in t for t in _t_unsup), str(_t_unsup))
check("E3 旧版：仍能关闭窗口",
      any(t.strip() == "关闭" for t in _t_unsup), str(_t_unsup))

_t_lite = _open_with({"applies": True, "needed": True, "liteapp": True,
                      "mode": "liteapp",
                      "configs": [{"path": "x", "flag": True,
                                   "backup": "", "mtime": 0}],
                      "note": "liteapp"})
check("E4 4.2 小程序渲染：给「关闭小程序渲染」",
      any("关闭小程序渲染" in t for t in _t_lite), str(_t_lite))
check("E5 没有备份时不给「还原」",
      not any("还原为微信默认" in t for t in _t_lite), str(_t_lite))

_t_web_bak = _open_with({"applies": True, "needed": False, "liteapp": False,
                         "mode": "web",
                         "configs": [{"path": "x", "flag": False,
                                      "backup": "x.sphdl-bak", "mtime": 0}],
                         "note": "web"})
check("E6 网页渲染且有备份：给「还原为微信默认」",
      any("还原为微信默认" in t for t in _t_web_bak), str(_t_web_bak))
check("E7 网页渲染：不再给「关闭小程序渲染」",
      not any("关闭小程序渲染" in t for t in _t_web_bak), str(_t_web_bak))

try:
    App.root.destroy()
except Exception:                                            # noqa: BLE001
    pass

# ═══════════════ F. CA 证书 SOP（docx 源 + 随包 PDF） ═══════════════
print()
print("=" * 74)
print("F. CA 证书 SOP 不写过期信息")
print("=" * 74)

# 这份 SOP 是**随包发出去**的客户文档（release.py 拷 docs/CA证书手动安装SOP.pdf
# 到解压目录顶层）。它写于产品还叫「微信视频号下载器」的年代，长期没人看：
#   · 页眉页脚仍是旧产品名（v3.4.13 已改名「多平台视频下载器」）
#   · 表格里教客户「升级到 v2.2.18 或以上」—— 当前已 3.4.21，
#     客户看到只会以为自己装错了版本
# 源是 .docx，PDF 由它导出；所以守 docx 就等于守住 PDF 的内容。
_SOP_DOCX = ROOT / "docs" / "CA证书手动安装SOP.docx"
_SOP_PDF = ROOT / "docs" / "CA证书手动安装SOP.pdf"

check("F1 SOP 源文件（docx）存在", _SOP_DOCX.exists())
if _SOP_DOCX.exists():
    try:
        from docx import Document
        _d = Document(str(_SOP_DOCX))
        _parts = [p.text for p in _d.paragraphs]
        for _tb in _d.tables:
            for _row in _tb.rows:
                for _c in _row.cells:
                    _parts.append(_c.text)
        _sop = "\n".join(_parts)
        check("F2 SOP 不含旧产品名「微信视频号下载器」",
              "微信视频号下载器" not in _sop, "")
        _oldv = re.findall(r"v2\.\d+\.\d+", _sop)
        check("F3 SOP 不含 v2.x 版本号（不引导客户「升级到旧版」）",
              not _oldv, str(_oldv[:3]))
        _bad_words = [w for w in ("回退微信", "降级微信", "唯一可行")
                      if w in _sop]
        check("F4 SOP 不含已被证伪的说法", not _bad_words, str(_bad_words))
        check("F5 SOP 用现产品名「多平台视频下载器」",
              "多平台视频下载器" in _sop, "")
    except ImportError:
        check("F2-F5 无 python-docx，跳过", True, "跳过")

    # 改了 docx 忘导出 PDF —— 客户手里就是旧内容
    if _SOP_PDF.exists():
        check("F6 随包 PDF 不比 docx 源旧（改完记得重新导出）",
              _SOP_PDF.stat().st_mtime >= _SOP_DOCX.stat().st_mtime - 2,
              f"pdf={_SOP_PDF.stat().st_mtime:.0f} docx={_SOP_DOCX.stat().st_mtime:.0f}")
    else:
        check("F6 随包 PDF 存在", False, str(_SOP_PDF))

# ─────────────────────────── 汇总 ───────────────────────────
print()
_bad = [n for n, ok, _ in RESULTS if not ok]
print(f"共 {len(RESULTS)} 项，失败 {len(_bad)} 项"
      + ("" if not _bad else "：" + " / ".join(_bad)))
sys.exit(0 if not _bad else 1)
