#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.18 界面冒烟：两个自绘对话框能不能真的建出来、字对不对。

为什么要单独一个测试：
  文案守卫（verify_v3418 的 D 段）只读**源码文本**，证明不了运行时不会炸。
  这两块界面是纯代码手搓的 Tk（不是 .ui 文件），一旦函数里拼错变量名 /
  引用了不存在的属性，只有客户点到那一刻才会报错 —— 而这恰好是客户
  「抓不到视频、正着急」的时候。

  所以这里用**最小 shim** 直接调 App 的两个方法：
    · _warn_capture_failed("native", …)  → 「抓不到视频？」弹窗（4.2 分支）
    · _open_wx42_dialog()                → 「微信 4.2 兼容」窗口
  并把 tk.Toplevel 换成**建好即 withdraw** 的子类：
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


class Shim:
    """只提供这两个方法真正用到的东西（不建整个 App，避免 8899/系统代理被动）。"""

    def __init__(self, root):
        self.root = root
        self.logs = []
        self._capture_fail_win = None
        self._wx42_win = None

    def push_log(self, kind, msg):
        self.logs.append((kind, msg))

    def _wx42_apply(self, parent=None, ask_restart=True):      # 占位
        return True

    def _wx42_revert(self, parent=None):                       # 占位
        return True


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
        check("A2 标题写明是 4.2 小程序渲染", "小程序渲染" in t1)
        check("A3 给出【一键兼容 4.2】按钮", "一键兼容 4.2" in t1)
        check("A4 说明了改哪个字段", "handleFinder" in t1)
        check("A5 说明会自动备份", "sphdl-bak" in t1)
        check("A6 提醒必须退出微信重登", "退出微信" in t1)
        check("A7 还原按钮名与实际按钮一致（还原为微信默认）",
              "还原为微信默认" in t1 and "还原 4.2 兼容设置" not in t1)
        check("A8 日志里写了诊断行", any("kind=native" in m for _, m in shim.logs),
              str(shim.logs[:1]))
        if w1:
            w1.destroy()

        print("\n== B. 「微信 4.2 兼容」窗口 ==")
        G.App._open_wx42_dialog(shim)
        w2 = shim._wx42_win
        check("B1 窗口已创建", w2 is not None and w2.winfo_exists())
        t2 = collect_text(w2) if w2 else ""
        check("B2 有「关闭小程序渲染」主按钮", "关闭小程序渲染" in t2)
        check("B3 有「还原为微信默认」按钮", "还原为微信默认" in t2)
        check("B4 当前状态有明确结论（网页渲染 / liteapp 渲染）",
              ("网页渲染" in t2) or ("liteapp" in t2), "")
        check("B5 告知升级后会重新下发、本工具会复查",
              "重新下发" in t2 and "复查" in t2)
        check("B6 备份后缀写在界面上", ".sphdl-bak" in t2)
        if w2:
            w2.destroy()

        print("\n== C. 重复打开不叠加窗口 ==")
        G.App._open_wx42_dialog(shim)
        first = shim._wx42_win
        G.App._open_wx42_dialog(shim)
        check("C1 第二次点击复用同一个窗口",
              shim._wx42_win is first and first.winfo_exists())
        first.destroy()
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
