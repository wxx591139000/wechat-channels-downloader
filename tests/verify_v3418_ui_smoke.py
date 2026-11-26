#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""界面冒烟：真建 Tk 窗口，验证「抓不到视频？」弹窗与「用户使用说明」窗口。

为什么要有这个测试：
  文案守卫只读**源码文本**，证明不了运行时不会炸。这两块界面是纯代码手搓
  的 Tk（不是 .ui 文件），一旦拼错变量名/引用了不存在的属性，只有客户点到
  那一刻才会报错 —— 而这恰好是客户「抓不到视频、正着急」的时候。

  ★ v3.4.24 起本测试还承担一条**产品承诺**：界面上不许再出现
    「🔧 微信 4.2 兼容」按钮（2026-11-25 用户实测：说明书写的按钮，
    界面上根本没有，也不需要）。所以这里不只测「弹窗不崩」，还测
    「说明窗口里确实没有这个按钮、也没有这套说法」。

  Toplevel 换成**建好即 withdraw** 的子类：
    ★ 绝不抢焦点、不弹到用户屏幕上（2026-11-24 曾因界面自动化抢焦点打断用户）。

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3418_ui_smoke.py
"""
import sys
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def collect_text(w) -> str:
    """把一棵控件树里所有可见文字薅出来（含 Text 内容）。"""
    out = []
    try:
        if isinstance(w, tk.Text):
            out.append(w.get("1.0", "end"))
        else:
            try:
                t = w.cget("text")
                if t:
                    out.append(str(t))
            except Exception:                        # noqa: BLE001
                pass
    except Exception:                                # noqa: BLE001
        pass
    try:
        for c in w.winfo_children():
            out.append(collect_text(c))
    except Exception:                                # noqa: BLE001
        pass
    return "\n".join(x for x in out if x)


def collect_buttons(w) -> list:
    """控件树里所有按钮的文字（tk.Button / ttk.Button 都算）。"""
    out = []
    try:
        cls = w.winfo_class()
        if cls in ("Button", "TButton"):
            try:
                out.append(str(w.cget("text")))
            except Exception:                        # noqa: BLE001
                pass
        for c in w.winfo_children():
            out.extend(collect_buttons(c))
    except Exception:                                # noqa: BLE001
        pass
    return out


class _Cfg:
    """说明窗口关掉时要写回 `guide_auto_shown`，给个最小可用的假配置。"""

    guide_auto_shown = True

    def save(self):
        return True


class Shim:
    """只提供这两个方法真正用到的东西（不建整个 App，避免 8899/系统代理被动）。"""

    def __init__(self, root):
        self.root = root
        self.logs = []
        self._capture_fail_win = None
        self._guide_win = None
        self.cfg = _Cfg()

    def push_log(self, kind, msg):
        self.logs.append((kind, msg))


def main():
    try:
        root = tk.Tk()
    except Exception as e:                           # noqa: BLE001
        print(f"跳过：当前环境没有可用的 Tk（{type(e).__name__}: {e}）")
        return 0
    root.withdraw()

    _real_top = tk.Toplevel

    class _HiddenTop(_real_top):
        """建好就隐藏：不抢焦点、不闪屏。"""

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.withdraw()

    from sphdl import gui as G

    shim = Shim(root)
    tk.Toplevel = _HiddenTop
    try:
        print("\n== A. 「抓不到视频？」弹窗 · kind=native（微信 4.2）==")
        G.App._warn_capture_failed(
            shim, "native", 5,
            {"wx_hosts": [("channels.weixin.qq.com", 5),
                          ("finder.video.qq.com", 3)]})
        w1 = shim._capture_fail_win
        check("A1 弹窗已创建", w1 is not None and w1.winfo_exists())
        t1 = collect_text(w1) if w1 else ""
        b1 = collect_buttons(w1) if w1 else []
        check("A2 标题点明是微信 4.2 换了显示方式",
              ("4.2" in t1) and ("换了视频号" in t1), "")
        # ★ v3.4.24（本轮核心）：那个按钮下线了 —— 不许再有。
        check("A3 不再给【一键兼容 4.2】按钮",
              not any("4.2" in b and "兼容" in b for b in b1), str(b1))
        check("A3b 正文也不再提这个按钮",
              "一键兼容" not in t1 and "微信 4.2 兼容" not in t1, "")
        # ★ v3.4.21：文案改成用户向 —— 弹窗里不该再出现字段名/文件名。
        check("A4 不写实现细节（无 handleFinder / engineConfig / sphdl-bak）",
              not any(w in t1 for w in ("handleFinder", "engineConfig",
                                        "sphdl-bak")), "")
        check("A5 明说不用改微信任何设置", "不用改微信" in t1 or "不需要你改微信" in t1)
        check("A6 提醒必须退出微信重登", "退出微信" in t1)
        check("A7 给了可执行的下一步（重开嗅探 + 复制日志）",
              "启动嗅探" in t1 and "复制日志" in t1)
        check("A8 界面上没有字面星号（`**` 必须渲染成真粗体）",
              "**" not in t1, t1[:60].replace("\n", "|"))
        check("A9 日志里写了诊断行", any("kind=native" in m for _, m in shim.logs),
              str(shim.logs[:1]))
        if w1:
            w1.destroy()

        print("\n== B. 4.2 兼容对话框已从代码里下线 ==")
        for meth in ("_open_wx42_dialog", "_wx42_apply", "_wx42_revert"):
            check(f"B1 App 上不再有 {meth}", not hasattr(G.App, meth))
        check("B2 仍保留「退出微信」能力（弹窗按钮在用）",
              hasattr(G.App, "_wx42_try_kill_wechat"))

        print("\n== C. 「用户使用说明」窗口 ==")
        G.App._open_guide(shim)
        w2 = shim._guide_win
        check("C1 说明窗口已创建", w2 is not None and w2.winfo_exists())
        t2 = collect_text(w2) if w2 else ""
        b2 = collect_buttons(w2) if w2 else []
        check("C2 底栏没有「微信 4.2 兼容」按钮",
              not any("4.2" in b for b in b2), str(b2))
        check("C3 正文也不提这个按钮",
              "微信 4.2 兼容" not in t2, "")
        check("C4 仍写明新旧微信都支持、工具自动识别",
              "都支持" in t2 and "自动识别" in t2, "")
        check("C5 明说不用改微信设置", "不用改微信" in t2, "")
        check("C6 正文没有字面星号", "**" not in t2, "")
        if w2:
            w2.destroy()
    finally:
        tk.Toplevel = _real_top
        try:
            root.destroy()
        except Exception:                            # noqa: BLE001
            pass

    bad = [n for n, ok, _ in RESULTS if not ok]
    print("\n" + "=" * 60)
    print(f"共 {len(RESULTS)} 项，失败 {len(bad)} 项"
          + (f"：{bad}" if bad else "，全绿 ✅"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
