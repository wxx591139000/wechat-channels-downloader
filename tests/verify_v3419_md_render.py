#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.19 守卫：界面上不许再出现字面星号（markdown 粗体标记）。

背景（P87 同一轮发现的）：
  文案里到处写 `**重点**`，但 Tk 的 Label / Text / 消息框都不认 markdown，
  用户看到的就是「· **微信没有重启**（最常见）」。这不是文案问题，是
  渲染问题 —— 所以修的是**输出口**，不是逐条改文案：

    · tk.Label   → 全包 68 处统一走 Lbl()，自动去标记
    · 消息框      → 统一走 mb（_MsgBox），发出去前去掉
    · 日志区/日志文件 → push_log / _on_log 收口
    · 说明窗口    → 例外：用 Text + 字体 tag 做成**真粗体**（insert_md）

  本测试既验纯函数，也**真建隐藏窗口**验证渲染（不抢焦点、不闪屏），
  并守住「别再有人绕过封装、手写 replace("**") 或裸 tk.Label」。

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3419_md_render.py
"""
import re
import sys
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sphdl import gui as G                                  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def src(fname="gui.py"):
    return (ROOT / "sphdl" / fname).read_text(encoding="utf-8")


def main():
    print("== A. no_md 纯函数 ==")
    check("A1 成对标记被去掉", G.no_md("· **微信没重启**（最常见）") == "· 微信没重启（最常见）",
          G.no_md("· **微信没重启**（最常见）"))
    check("A2 无标记原样返回", G.no_md("普通一句话") == "普通一句话")
    check("A3 非字符串原样返回（None 不炸）", G.no_md(None) is None)
    check("A4 整数原样返回", G.no_md(3) == 3)
    check("A5 奇数个标记也清掉", "**" not in G.no_md("a **b"))
    check("A6 多段一起清", G.no_md("**a** 正常 **b**") == "a 正常 b")

    print("\n== B. Lbl：真建 Label 看 cget ==")
    root = tk.Tk()
    root.withdraw()                      # ★ 绝不弹到用户屏幕上
    try:
        lb = G.Lbl(root, text="请**完全退出微信**再试")
        check("B1 标签文字里没有字面星号", "**" not in lb.cget("text"),
              lb.cget("text"))
        check("B2 文字内容没被吃掉", lb.cget("text") == "请完全退出微信再试",
              lb.cget("text"))
        lb2 = G.Lbl(root, text="无标记")
        check("B3 无标记文本原样", lb2.cget("text") == "无标记")
        var = tk.StringVar(value="x")
        lb3 = G.Lbl(root, textvariable=var, fg="#333333")
        check("B4 textvariable 仍可用（不误伤）", lb3.cget("textvariable") != "",
              str(lb3.cget("textvariable")))
        check("B5 自带参数照传（fg）", str(lb3.cget("fg")) in ("#333333", "#333333 "),
              str(lb3.cget("fg")))

        print("\n== C. mb：消息框发出去前就去标记 ==")
        caught = {}
        orig = G.messagebox.showinfo

        def fake(title="", message="", **kw):
            caught["title"], caught["message"], caught["kw"] = title, message, kw
            return "ok"

        G.messagebox.showinfo = fake
        try:
            G.mb.showinfo("标题", "要**完全退出**微信", parent=None)
        finally:
            G.messagebox.showinfo = orig
        check("C1 正文里没有星号", "**" not in caught.get("message", "?"),
              caught.get("message", ""))
        check("C2 正文内容完整", caught.get("message") == "要完全退出微信",
              caught.get("message", ""))
        check("C3 位置参数照样透传（title）", caught.get("title") == "标题",
              str(caught.get("title")))
        check("C4 非文本参数原样（parent=None）", caught.get("kw", {}).get("parent") is None)

        print("\n== D. insert_md：说明窗口是真粗体，不是星号 ==")
        txt = tk.Text(root)
        ok = G.insert_md(txt, "开始 **重点** 结束")
        got = txt.get("1.0", "end-1c")
        check("D1 渲染结果里没有字面星号", "**" not in got, got)
        check("D2 文字一个不少", got == "开始 重点 结束", got)
        check("D3 用的是字体 tag（真粗体）", ok and bool(txt.tag_ranges("md_b")),
              str(txt.tag_ranges("md_b")))
        rng = txt.tag_ranges("md_b")
        check("D4 tag 只覆盖「重点」两字",
              len(rng) == 2 and txt.get(rng[0], rng[1]) == "重点",
              txt.get(rng[0], rng[1]) if len(rng) == 2 else str(rng))
        check("D5 字体对象挂在 widget 上（防 GC 后 tag 失效）",
              hasattr(txt, "_md_bold_font"))
        try:
            fam = txt._md_bold_font.actual("family")
            wt = txt._md_bold_font.actual("weight")
        except Exception:                            # noqa: BLE001
            fam, wt = "?", "?"
        check("D6 字体确实是 bold 字重", wt == "bold", f"{fam} / {wt}")

        print("\n== E. 源码守卫：不许有人绕过封装 ==")
        gs = src()
        # ★ v3.4.20：原来按字面 `gs.count("tk.Label(") == 1` 断，而
        #   `ttk.Label(` 天生包含 `tk.Label(` 这一段 —— 只要有人正常用了
        #   ttk.Label，这条就假红（P89 修完 tLbl 之后立刻撞上，27 处）。
        #   改用词边界：要求 `tk.Label(` 前面不是 `t` 等标识符字符。
        _bare_tk_label = len(re.findall(r"(?<![A-Za-z0-9_.])tk\.Label\(", gs))
        check("E1 裸 tk.Label( 只剩包装器里那 1 处",
              _bare_tk_label == 1, str(_bare_tk_label))
        check("E2 裸 messagebox. 调用已清零（只留包装器内 getattr）",
              gs.count("messagebox.") == 0, str(gs.count("messagebox.")))
        check("E3 手写 replace(\"**\") 只留 no_md 那一处",
              gs.count('.replace("**"') == 1, str(gs.count('.replace("**"')))
        check("E4 说明窗口走 insert_md", "insert_md(txt, GUIDE_TEXT)" in gs)
        check("E5 日志收口走 no_md", gs.count("no_md(msg)") >= 2,
              str(gs.count("no_md(msg)")))

        print("\n== F. GUIDE_TEXT 的粗体必须成对（否则粗体范围会跨行跑偏）==")
        bad = [i for i, l in enumerate(G.GUIDE_TEXT.splitlines(), 1)
               if l.count("**") % 2]
        check("F1 每行 `**` 数量为偶数", not bad, str(bad[:5]))
        check("F2 确实还有粗体在用（说明窗口不是纯文本退化了）",
              G.GUIDE_TEXT.count("**") >= 2, str(G.GUIDE_TEXT.count("**")))
        check("F3 开头仍是「三步上手（SOP）」", "三步上手（SOP）" in G.GUIDE_TEXT)
    finally:
        try:
            root.destroy()
        except Exception:                            # noqa: BLE001
            pass

    print("\n" + "=" * 60)
    bad = [n for n, ok, _ in RESULTS if not ok]
    print(f"共 {len(RESULTS)} 项，失败 {len(bad)} 项"
          + ("" if bad else "，全绿 ✅") + ("" if not bad else f"：{bad}"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
