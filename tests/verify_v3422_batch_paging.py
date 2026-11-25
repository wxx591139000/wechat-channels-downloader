"""批量拉取「翻页不动 / 翻一半停 / 1 分钟才翻」回归（v3.4.22）。

═══ 客户实测（2026-11-25 22:36）═══
「点批量拉取后以前视频号自动翻页，目前版本我发现没自动翻页」
→ 等 1 分钟「开始翻页了」→「翻页又停止了」

═══ 真因（日志实证，不是猜）═══
包内日志 `dist/v3.4.21/.../logs/sphdl.log`：

  22:36:58  ⚡ 批量拉取已停止（本次新增 0 条）
  22:36:58  ❌ 未捕获异常(线程 Thread-12 (_loop)):
            File "sphdl\\gui.py", line 4732, in _loop
            AttributeError: 'NoneType' object has no attribute 'is_set'

以及心跳全程 `页面注入 0 次` / `批量 无` —— 微信 4.2 原生渲染下
**页面内 JS 翻页器根本没运行**，滚轮兜底是唯一推进手段。三个缺陷叠加：

  ① 崩：`_stop_batch_wheel_fallback()` 把 `self._bw_stop` 置 None，
     循环每轮读 `self._bw_stop.is_set()` → AttributeError → 线程死。
     线程一死翻页永久停止，界面却还是「停止批量」。
  ② 慢：第一屏要求「连续 12 秒没有新捕获」。批量一开整屏几十条入库，
     捕获一直在涨 → 计时被反复刷新 → 拖到 1 分钟才滚。
  ③ 误判到底：`addon.scroll_height` 只由页面内 JS 上报，4.2 下恒为 0 →
     `pos_after != pos_before` 永假 → 8 轮（约 40 秒）就「判定已拉到底」。

本文件按 A/B/C 三组分别锁住，另加 D 组「不许静默死」。
"""
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


from sphdl import autopage                                     # noqa: E402
from sphdl.gui import App                                       # noqa: E402


# ─────────────────── 测试替身 ───────────────────
class _Q:
    def __init__(self):
        self.items = []

    def put(self, x):
        self.items.append(x)


class _FakeAddon:
    def __init__(self):
        self.batch_mode = True
        self.capture_count = 0
        self.scroll_height = 0
        self.batch_count = 0
        self.batch_done_at = 0


class _Stub:
    """只提供 _start_batch_wheel_fallback 用到的属性/方法。"""

    _bw_warmup = 0.05
    _bw_tick = 0.05
    _bw_settle = 0.01
    _bw_idle_js = 3
    _bw_idle_nojs = 15

    def __init__(self):
        self.addon = _FakeAddon()
        self.logs = []
        self.ui_q = _Q()
        self.scrolls = []
        self.net_ok = True
        self._bw_stop = None
        self._bw_thread = None

    def push_log(self, level, msg):
        self.logs.append((level, msg))

    def _net_ok(self, timeout: float = 2.0):
        return self.net_ok

    def has(self, needle):
        return any(needle in m for _, m in self.logs)


def _install_fakes(scroll_raises=False):
    autopage.find_video_window = lambda: (1234, (0, 0, 800, 600))

    def _wheel(hwnd, delta, x, y):
        if scroll_raises:
            raise RuntimeError("模拟 post_wheel 失败")
        _install_fakes.calls.append((hwnd, delta))
    _install_fakes.calls = []
    autopage.post_wheel = _wheel


def _start(stub):
    App._start_batch_wheel_fallback(stub)
    return stub._bw_thread


def _wait(cond, timeout=3.0, step=0.01):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return bool(cond())


print("=" * 74)
print("A. 第一屏要快（修「等 1 分钟才翻」）")
print("=" * 74)

_install_fakes()
st = _Stub()
_start(st)
# 捕获一直在涨 —— 旧实现会因此把计时反复刷新，永远等不够 12 秒
_stop_feeder = threading.Event()


def _feed():
    while not _stop_feeder.is_set():
        st.addon.capture_count += 3
        time.sleep(0.01)


_feeder = threading.Thread(target=_feed, daemon=True)
_feeder.start()
t0 = time.time()
got_first = _wait(lambda: len(_install_fakes.calls) >= 1, timeout=2.0)
first_cost = time.time() - t0
check("A1 捕获持续增长时，第一屏仍在 1 秒内滚出（warmup=0.05）",
      got_first and first_cost < 1.0, f"{first_cost:.2f}s")
_stop_feeder.set()
App._stop_batch_wheel_fallback(st)
time.sleep(0.15)

_install_fakes()
st = _Stub()
_start(st)
_stop_feeder.clear()
_feeder = threading.Thread(target=_feed, daemon=True)
_feeder.start()
time.sleep(0.6)
n_scrolls = len(_install_fakes.calls)
_stop_feeder.set()
App._stop_batch_wheel_fallback(st)
time.sleep(0.15)
check("A2 捕获增长不拖慢节拍（0.6 秒内至少滚 4 次）", n_scrolls >= 4,
      f"{n_scrolls} 次")

print()
print("=" * 74)
print("B. 不许中途崩（修 AttributeError: NoneType.is_set）")
print("=" * 74)

_install_fakes()
st = _Stub()
th = _start(st)
time.sleep(0.2)
# 复现旧崩溃窗口：停止时把对外开关置 None，但线程还在跑
st._bw_stop = None
alive = th.is_alive()
time.sleep(0.3)
check("B1 对外开关被置 None 后线程仍存活（不崩）", th.is_alive() and alive,
      f"alive={th.is_alive()}")
check("B2 没有记录「线程异常退出」",
      not st.has("滚轮翻页线程异常退出"),
      str([m for lv, m in st.logs if lv == "err"][:2]))
st.addon.batch_mode = False
time.sleep(0.2)
check("B3 关掉批量后线程自行退出", _wait(lambda: not th.is_alive(), 2.0))

_install_fakes()
st = _Stub()
th = _start(st)
time.sleep(0.2)
App._stop_batch_wheel_fallback(st)          # 正常停止路径
check("B4 正常停止后线程退出且开关归零",
      _wait(lambda: not th.is_alive(), 2.0) and st._bw_stop is None,
      f"bw_stop={st._bw_stop}")

print()
print("=" * 74)
print("C. 无 JS 信号时不许 8 轮就宣布到底（修「翻着又停了」）")
print("=" * 74)

_install_fakes()
st = _Stub()
st.addon.scroll_height = 0          # 4.2 原生渲染：高度信号恒为 0
st.addon.capture_count = 100        # 捕获长期不动
t_start = time.time()
th = _start(st)
_wait(lambda: any(x[0] == "batch_autostop" for x in st.ui_q.items), 4.0)
autostop = [x for x in st.ui_q.items if x[0] == "batch_autostop"]
scrolls_before_stop = len(_install_fakes.calls)
flat_wait = time.time() - t_start
threshold = st._bw_idle_nojs * st._bw_tick        # 生产环境 = 15×4 = 60 秒
# ★ 判据是"连续多久没新增"（时间），不是固定轮数；但轮数必须明显多于
#   旧实现的 8 轮 —— 旧版就是 8 轮（约 40 秒）就宣布到底，客户手动一翻还有。
check("C1 无高度信号时，等满「60 秒无新增」那一档才停（不是旧的 8 轮）",
      flat_wait >= threshold * 0.9 and scrolls_before_stop > 8,
      f"等了 {flat_wait:.2f}s / 阈值 {threshold:.2f}s，滚 {scrolls_before_stop} 次")
check("C2 最终仍会自停（不会无限滚）", bool(autostop), str(autostop[:1]))
check("C3 停止文案不武断，给了「还有内容再点一次」的出路",
      st.has("再点一次"), "")
check("C4 明确说明当前是原生渲染、改用滚轮",
      st.has("原生渲染"), "")

print()
print("=" * 74)
print("D. 有高度信号时仍按高度判（不能改坏原有准确判据）")
print("=" * 74)

_install_fakes()
st = _Stub()
st.addon.scroll_height = 5000       # JS 在跑，高度有值
st.addon.capture_count = 100
th = _start(st)
# 每滚一次高度不变 → 应判到底
_wait(lambda: any(x[0] == "batch_autostop" for x in st.ui_q.items), 3.0)
got = [x for x in st.ui_q.items if x[0] == "batch_autostop"]
check("D1 高度不变 → 会判到底", bool(got), str(got[:1]))
check("D2 高度判定用的是「页面高度」，不是「没新增」",
      st.has("页面高度"), "")
check("D3 有信号时判定更快（停止前滚动次数 < 无信号时的阈值）",
      len(_install_fakes.calls) < st._bw_idle_nojs,
      f"{len(_install_fakes.calls)} 次")

print()
print("=" * 74)
print("E. 异常不许静默（旧实现的 except: continue 会把崩溃吞掉）")
print("=" * 74)

_install_fakes(scroll_raises=True)
st = _Stub()
th = _start(st)
_wait(lambda: st.has("滚轮翻页线程异常退出"), 2.0)
check("E1 post_wheel 抛错会记 err 日志", st.has("滚轮翻页线程异常退出"), "")
check("E2 日志里带异常类型，客服能直接定位",
      st.has("RuntimeError"), "")
check("E3 异常退出后开关归零，允许重新启动",
      _wait(lambda: st._bw_stop is None, 2.0), f"bw_stop={st._bw_stop}")

print()
print("=" * 74)
print("F. 能够重新启动（崩溃/停止后不能卡死在「停止批量」）")
print("=" * 74)

_install_fakes()
st = _Stub()
th1 = _start(st)
time.sleep(0.15)
App._stop_batch_wheel_fallback(st)
_wait(lambda: not th1.is_alive(), 2.0)
th2 = _start(st)
check("F1 停止后能再次启动新线程", th2 is not None and th2.is_alive(), "")
App._stop_batch_wheel_fallback(st)
time.sleep(0.1)

# ─────────────────────────── 汇总 ───────────────────────────
print()
_bad = [n for n, ok, _ in RESULTS if not ok]
print(f"共 {len(RESULTS)} 项，失败 {len(_bad)} 项"
      + ("" if not _bad else "：" + " / ".join(_bad)))
sys.exit(0 if not _bad else 1)
