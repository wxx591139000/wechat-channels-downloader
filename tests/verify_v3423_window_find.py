# -*- coding: utf-8 -*-
"""v3.4.23 守卫：视频号窗口查找必须同时认「旧版顶层 Chromium」和
「微信 4.2 的 Qt 壳 + 子窗口 Chromium」。

═══ 为什么要这条守卫 ═══

v3.4.22 客户反馈「批量拉取还是没有自动翻页」。日志显示翻页线程活着
（每 4 秒一拍、节拍正确），但每一拍都在这一步返回空：

    ⚠ 没找到视频号窗口，翻页暂停 —— 请打开「微信 → 视频号」窗口并显示列表

实测客户机器上的窗口结构：

    hwnd=2167592  weixin.exe  Qt51514QWindowIcon  "微信"  157x25  ← 最小化
      └─ Chrome_WidgetWin_0  "微信"  878x604   ← 真正的内容在这里

而旧判据是 `if "Chrome_WidgetWin" not in cls: return True` —— 只查**顶层**。
微信 4.2 把 Chromium 放进了子窗口，顶层是 Qt 壳，于是 4.2 下恒为 None。

如果只把类名改成「含 Qt 也算」，又会踩第二个坑：最小化窗口的
GetWindowRect 返回的是任务栏按钮坐标（157x25），拿它算滚动中心会把
滚轮投到任务栏上。所以必须显式排除最小化。

本守卫用假窗口树覆盖上述分支，不需要真实微信在跑。

运行：python tests/verify_v3423_window_find.py
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_fails = []


def check(name, ok, detail=""):
    print(("  PASS  " if ok else "  FAIL  ") + name + (f"   {detail}" if detail and not ok else ""))
    if not ok:
        _fails.append(name)


# ─────────────────────── 假 win32gui / win32process ───────────────────────
WS_VISIBLE = 0x10000000
WS_MINIMIZE = 0x20000000
WS_CHILD = 0x40000000


class FakeGui:
    def __init__(self):
        self.wins = {}
        self.tops = []
        self.kids = {}
        self.parent = {}
        self.fg = 0
        self.log = []

    def add_top(self, hwnd, cls, title, rect, pid, visible=True, style=WS_VISIBLE):
        self.wins[hwnd] = dict(cls=cls, title=title, rect=rect, pid=pid,
                               visible=visible, style=style)
        self.tops.append(hwnd)
        return hwnd

    def add_child(self, shell, hwnd, cls, title, rect, pid,
                  visible=True, style=WS_CHILD | WS_VISIBLE):
        self.wins[hwnd] = dict(cls=cls, title=title, rect=rect, pid=pid,
                               visible=visible, style=style)
        self.kids.setdefault(shell, []).append(hwnd)
        self.parent[hwnd] = shell
        return hwnd

    # ---- win32gui 接口 ----
    def IsWindowVisible(self, h):
        return self.wins[h]["visible"]

    def GetClassName(self, h):
        return self.wins[h]["cls"]

    def GetWindowText(self, h):
        return self.wins[h]["title"]

    def GetWindowRect(self, h):
        return self.wins[h]["rect"]

    def GetWindowLong(self, h, idx):
        return self.wins[h]["style"]

    def EnumWindows(self, cb, extra):
        for h in list(self.tops):
            cb(h, extra)
        return True

    def EnumChildWindows(self, h, cb, extra):
        for k in self.kids.get(h, []):
            cb(k, extra)
        return True

    def GetParent(self, h):
        return self.parent.get(h, 0)

    def GetForegroundWindow(self):
        return self.fg


PIDNAME = {1001: "weixin.exe", 1002: "wechatappex.exe", 9999: "chrome.exe"}


def _install_fakes():
    """把假模块塞进 sys.modules，并 patch _proc_name。"""
    import importlib
    from sphdl import autopage

    gui = FakeGui()
    proc = types.SimpleNamespace(
        GetWindowThreadProcessId=lambda h: (0, gui.wins[h]["pid"])
    )
    sys.modules["win32gui"] = gui
    sys.modules["win32process"] = proc
    autopage._proc_name = lambda pid: PIDNAME.get(pid, "")
    importlib.reload(autopage) if False else None    # 保持引用即可
    return autopage, gui


def _reset(autopage):
    autopage._last_pick[0] = 0
    autopage._last_scan_warn[0] = 0.0


print("=" * 74)
print("A. 微信 4.2：Qt 壳 + 子窗口 Chromium")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)

# 实测客户机器结构（878x604 内容区）
g.add_top(100, "Qt51514QWindowIcon", "微信", (0, 0, 878, 604), 1001)
g.add_child(100, 101, "Chrome_WidgetWin_0", "微信", (0, 0, 878, 604), 1001)
g.add_child(100, 102, "Intermediate D3D Window", "", (0, 0, 878, 604), 1001)
g.add_child(100, 103, "Qt51514QWindowIcon", "Weixin", (0, 0, 1, 1), 1001)

hwnd, rect = autopage.find_video_window()
check("A1 能找到窗口（旧版判据在这里返回 None）", hwnd is not None, f"hwnd={hwnd}")
check("A2 返回的是内容子窗口，不是 Qt 壳", hwnd == 101, f"hwnd={hwnd}")
check("A3 返回内容区矩形（878x604）", rect == (0, 0, 878, 604), str(rect))
check("A4 不会误选 D3D 窗口 / 1x1 小窗",
      hwnd not in (102, 103), f"hwnd={hwnd}")

print()
print("=" * 74)
print("B. 旧版微信（3.x / 4.0 / 4.1）：顶层即 Chromium")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(200, "Chrome_WidgetWin_1", "微信视频号", (100, 100, 1000, 700), 1002)

hwnd, rect = autopage.find_video_window()
check("B1 旧版仍能命中（不因支持 4.2 而破坏旧版）", hwnd == 200, f"hwnd={hwnd}")
check("B2 旧版返回顶层矩形", rect == (100, 100, 1000, 700), str(rect))

print()
print("=" * 74)
print("C. 微信 4.2 最小化：必须排除（rect 是任务栏按钮的 157x25）")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(300, "Qt51514QWindowIcon", "微信", (0, 0, 157, 25), 1001,
          style=WS_VISIBLE | WS_MINIMIZE)
g.add_child(300, 301, "Chrome_WidgetWin_0", "微信", (0, 0, 878, 604), 1001)

hwnd, rect = autopage.find_video_window()
check("C1 最小化窗口被排除（即使子窗口尺寸正常）", hwnd is None, f"hwnd={hwnd}")
check("C2 返回 (None, None) 而不是半截矩形", (hwnd, rect) == (None, None), str((hwnd, rect)))

# 诊断日志必须点明"最小化"，否则客户看不懂为什么找不到
autopage.logger.warn = lambda m, *a, **k: g.log.append(str(m))
autopage._last_scan_warn[0] = 0.0
autopage.find_video_window()
diag = " ".join(g.log)
check("C3 诊断日志点明窗口是最小化状态", "最小化" in diag, diag[:80])
check("C4 诊断日志带真实类名", "Qt51514QWindowIcon" in diag, diag[:80])

print()
print("=" * 74)
print("D. 4.2 主窗口与视频号窗口并存")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)
# 主窗口 878x604
g.add_top(400, "Qt51514QWindowIcon", "微信", (0, 0, 878, 604), 1001)
g.add_child(400, 401, "Chrome_WidgetWin_0", "微信", (0, 0, 878, 604), 1001)
# 视频号窗口更大，但标题同样是「微信」
g.add_top(500, "Qt51514QWindowIcon", "微信", (0, 0, 1200, 900), 1001)
g.add_child(500, 501, "Chrome_WidgetWin_0", "微信", (0, 0, 1200, 900), 1001)

hwnd, rect = autopage.find_video_window()
check("D1 两个同名窗口时按面积选大的（视频号通常更大）",
      hwnd == 501, f"hwnd={hwnd}")

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(400, "Qt51514QWindowIcon", "微信", (0, 0, 1600, 1200), 1001)
g.add_child(400, 401, "Chrome_WidgetWin_0", "微信", (0, 0, 1600, 1200), 1001)
g.add_top(500, "Qt51514QWindowIcon", "微信视频号", (0, 0, 800, 600), 1001)
g.add_child(500, 501, "Chrome_WidgetWin_0", "微信视频号", (0, 0, 800, 600), 1001)

hwnd, rect = autopage.find_video_window()
check("D2 标题含「视频号」的优先（优于面积更大的聊天窗口）",
      hwnd == 501, f"hwnd={hwnd}")

print()
print("=" * 74)
print("E. 前台加权只在「前台也是微信」时生效")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(400, "Qt51514QWindowIcon", "微信", (0, 0, 1600, 1200), 1001)
g.add_child(400, 401, "Chrome_WidgetWin_0", "微信", (0, 0, 1600, 1200), 1001)
g.add_top(500, "Qt51514QWindowIcon", "微信", (0, 0, 900, 700), 1001)
g.add_child(500, 501, "Chrome_WidgetWin_0", "微信", (0, 0, 900, 700), 1001)

g.fg = 501           # 用户正在看视频号窗口
hwnd, _ = autopage.find_video_window()
check("E1 微信窗口在前台 → 选前台那个（即使面积小）", hwnd == 501, f"hwnd={hwnd}")

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(400, "Qt51514QWindowIcon", "微信", (0, 0, 1600, 1200), 1001)
g.add_child(400, 401, "Chrome_WidgetWin_0", "微信", (0, 0, 1600, 1200), 1001)
g.add_top(500, "Qt51514QWindowIcon", "微信", (0, 0, 900, 700), 1001)
g.add_child(500, 501, "Chrome_WidgetWin_0", "微信", (0, 0, 900, 700), 1001)

# 前台是别的程序（用户点了「批量拉取」，焦点在我们的界面）
g.add_top(900, "Chrome_WidgetWin_1", "多平台视频下载器", (0, 0, 1000, 800), 9999)
g.fg = 900
hwnd, _ = autopage.find_video_window()
check("E2 前台非微信时不乱加权，回到面积判据", hwnd == 401, f"hwnd={hwnd}")

print()
print("=" * 74)
print("F. 不该命中的情况")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)
check("F1 一个微信窗口都没有 → None", autopage.find_video_window() == (None, None))

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(600, "Qt51514QWindowIcon", "微信", (0, 0, 300, 200), 1001)
g.add_child(600, 601, "Chrome_WidgetWin_0", "微信", (0, 0, 300, 200), 1001)
check("F2 内容区小于 500x400 → None（排除浮层/小窗）",
      autopage.find_video_window() == (None, None))

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(700, "Qt51514QWindowIcon", "微信", (0, 0, 1200, 900), 9999)
g.add_child(700, 701, "Chrome_WidgetWin_0", "微信", (0, 0, 1200, 900), 9999)
check("F3 非微信进程（chrome.exe）→ None", autopage.find_video_window() == (None, None))

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(800, "Qt51514QWindowIcon", "微信", (0, 0, 1200, 900), 1001, visible=False)
g.add_child(800, 801, "Chrome_WidgetWin_0", "微信", (0, 0, 1200, 900), 1001)
check("F4 不可见窗口 → None", autopage.find_video_window() == (None, None))

print()
print("=" * 74)
print("G. 稳定性")
print("=" * 74)

autopage, g = _install_fakes()
_reset(autopage)
g.add_top(100, "Qt51514QWindowIcon", "微信", (0, 0, 878, 604), 1001)
g.add_child(100, 101, "Chrome_WidgetWin_0", "微信", (0, 0, 878, 604), 1001)
results = [autopage.find_video_window() for _ in range(5)]
check("G1 连续调用结果稳定（不会因内部状态漂移）",
      all(r == (101, (0, 0, 878, 604)) for r in results), str(set(results)))

# 缺 win32gui 的环境（非 Windows / 打包裁剪）不能崩
_orig = sys.modules.pop("win32gui")
try:
    autopage.find_video_window()
    check("G2 缺 win32gui 时不抛异常", True)
except Exception as e:                                    # noqa: BLE001
    check("G2 缺 win32gui 时不抛异常", False, f"{type(e).__name__}: {e}")
finally:
    sys.modules["win32gui"] = _orig

print()
print("=" * 74)
if _fails:
    print(f"RESULT: 失败 {len(_fails)} 项 -> {_fails}")
    sys.exit(1)
print("RESULT: 全部通过")
