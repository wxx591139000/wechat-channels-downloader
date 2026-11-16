"""PAC / WPAD 抢占系统代理 —— 客户"零流量"的隐藏根因（v3.4.10）

═══ 客户日志（2026-11-16，v3.4.7，桌面·新建文本文档.txt）═══
6 次启动嗅探，跨越 08:43–08:58 共 15 分钟，每次都出现：

    ⚠️ 已运行 60 秒，但**没有任何流量经过代理**
    （页面注入 0 次 / 流活动 无 / 捕获 0 个）。

而同一份日志里：
    [OK] 系统代理已设为 127.0.0.1:8899
    ℹ CA 状态: installed｜证书文件: 已生成
    [OK] 代理已监听 127.0.0.1:8899

即：注册表写成功、mitmproxy 起来了、证书也装了，**却一个字节都没进来**。
客户那边的表现是视频号报「暂无法观看此视频，可尝试切换网络或检查是否配置代理」。

═══ 根因（Windows 代理优先级）═══
    PAC(AutoConfigURL) / 自动发现(AutoDetect)  >  ProxyServer
旧实现只写 ProxyEnable + ProxyServer，**没有处理 PAC / WPAD**。
机器上只要残留一个 PAC（Clash 的 PAC 模式、公司笔记本的组策略脚本、
旧 VPN 留下的自动配置），系统就完全无视我们写的端口 ——
应用按 PAC 去走，我们的代理一个字节都收不到。表现和"微信没走代理"一模一样。

**而且这也解释了「视频号打不开」**：PAC 指向的代理多半已经失效（旧 VPN 卸载了），
所以客户既抓不到、也播不了；停止嗅探后恢复了用户自己的代理，一切又正常。

═══ 本套测试（不碰真实注册表：注入假 winreg）═══
P1  setup 会摘掉 PAC 并关掉 WPAD
P2  pac_note() 能说清动了什么（日志给客户看）
P3  cleanup 把 PAC / WPAD 原样还回去（不还 = 客户公司网直接断）
P4  快照文件里带 pac / autodetect（崩溃后也能恢复）
P5  restore_proxy 能把 PAC / WPAD 还原
P6  read_proxy_state 暴露 pac / autodetect
P7  自检函数：端口没人听时返回 (False, 原因)，不抛异常
P8  GUI 接线：日志里报 PAC 动作、后台跑自检、零流量告警带自检结论
P9  _check_system_proxy 用实际端口判断，且把 PAC/WPAD 视为"不对"
"""
import json
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

R = []


def check(name, cond, detail=""):
    R.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


# ---------------- 假注册表 ----------------
class FakeKey:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeWinreg(types.ModuleType):
    HKEY_CURRENT_USER = 0x80000001
    KEY_READ = 0x20019
    KEY_ALL_ACCESS = 0xF003F
    REG_DWORD = 4
    REG_SZ = 1

    def __init__(self, store):
        super().__init__("winreg")
        self.store = dict(store)

    def OpenKey(self, root, path, reserved=0, access=0):
        return FakeKey(self.store)

    def OpenKeyEx(self, root, path, reserved=0, access=0):
        return FakeKey(self.store)

    def CloseKey(self, key):
        pass

    def QueryValueEx(self, key, name):
        if name not in key.store:
            raise OSError(2, "not found")
        v = key.store[name]
        return v, (self.REG_DWORD if isinstance(v, int) else self.REG_SZ)

    def SetValueEx(self, key, name, reserved, typ, value):
        key.store[name] = value

    def DeleteValue(self, key, name):
        if name not in key.store:
            raise OSError(2, "not found")
        del key.store[name]


_REAL_PLATFORM_SYSTEM = None


def use_fake_registry(store):
    """把 winreg 换成假的。

    ★ 必须同时把 platform.system() 打桩：CPython 的 platform 模块
      会调 winreg.OpenKeyEx 读 HKLM 版本号，假 winreg 会把它弄崩。
      （第一次写这套测试就踩了：platform.system() 抛 AttributeError。）
    """
    global _REAL_PLATFORM_SYSTEM
    import platform
    import winreg  # noqa: F401  确保真实模块已加载
    if _REAL_PLATFORM_SYSTEM is None:
        _REAL_PLATFORM_SYSTEM = platform.system
        platform.system = lambda: "windows"
    fake = FakeWinreg(store)
    sys.modules["winreg"] = fake
    return fake


def restore_real_winreg():
    global _REAL_PLATFORM_SYSTEM
    import platform
    sys.modules.pop("winreg", None)
    import winreg  # noqa: F401  重新按标准路径导入真实模块
    sys.modules["winreg"] = winreg
    if _REAL_PLATFORM_SYSTEM is not None:
        platform.system = _REAL_PLATFORM_SYSTEM
        _REAL_PLATFORM_SYSTEM = None


from sphdl import proxy_manager as P                   # noqa: E402

BASE_STORE = {
    "ProxyEnable": 1,
    "ProxyServer": "127.0.0.1:7897",
    "ProxyOverride": "localhost;127.*;<local>",
    "AutoConfigURL": "http://pac.corp.example/proxy.pac",
    "AutoDetect": 1,
}

print("=" * 74)
print("P1-P2 接管时摘掉 PAC / WPAD")
print("=" * 74)
fake = use_fake_registry(BASE_STORE)
td = Path(tempfile.mkdtemp(prefix="pac_"))
pm = P.ProxyManager("127.0.0.1", 8899)
ok = pm.setup(backup_path=td / "proxy_backup.json")
st = fake.store
print(f"  setup={ok}")
print(f"  接管后: ProxyServer={st.get('ProxyServer')}  "
      f"AutoConfigURL={st.get('AutoConfigURL')}  AutoDetect={st.get('AutoDetect')}")
check("P1a setup 成功", ok is True)
check("P1b ★ProxyServer 已指向 8899",
      st.get("ProxyServer") == "127.0.0.1:8899", str(st.get("ProxyServer")))
check("P1c ★PAC(AutoConfigURL) 已摘掉（否则系统无视上面的设置）",
      "AutoConfigURL" not in st, str(st.get("AutoConfigURL")))
check("P1d ★自动发现(AutoDetect) 已关",
      st.get("AutoDetect") == 0, str(st.get("AutoDetect")))
note = pm.pac_note()
print(f"  pac_note() = {note}")
check("P2 日志能说清关了 PAC 与 WPAD",
      "PAC" in note and "自动发现" in note, note)

print()
print("=" * 74)
print("P4 快照文件带 pac / autodetect")
print("=" * 74)
backup = json.loads((td / "proxy_backup.json").read_text(encoding="utf-8"))
print(f"  快照: {backup}")
check("P4a 快照含 pac", backup.get("pac") == "http://pac.corp.example/proxy.pac",
      str(backup.get("pac")))
check("P4b 快照含 autodetect", int(backup.get("autodetect") or 0) == 1,
      str(backup.get("autodetect")))
check("P4c 快照含原 server", backup.get("server") == "127.0.0.1:7897")

print()
print("=" * 74)
print("P3 cleanup 把 PAC / WPAD 原样还回去")
print("=" * 74)
ok = pm.cleanup()
st = fake.store
print(f"  cleanup={ok}")
print(f"  恢复后: ProxyEnable={st.get('ProxyEnable')} "
      f"ProxyServer={st.get('ProxyServer')} "
      f"AutoConfigURL={st.get('AutoConfigURL')} AutoDetect={st.get('AutoDetect')}")
check("P3a ★ProxyServer 还原成用户原来的", st.get("ProxyServer") == "127.0.0.1:7897")
check("P3b ★PAC 原样还回去（否则客户公司网直接断）",
      st.get("AutoConfigURL") == "http://pac.corp.example/proxy.pac",
      str(st.get("AutoConfigURL")))
check("P3c ★AutoDetect 原样还回去", st.get("AutoDetect") == 1,
      str(st.get("AutoDetect")))
check("P3d ProxyEnable 还原为开", st.get("ProxyEnable") == 1)

print()
print("=" * 74)
print("P5 应急恢复（崩溃后按快照还原）也能还原 PAC")
print("=" * 74)
# 模拟"接管后崩溃"：注册表处于接管态，只剩快照文件
fake = use_fake_registry({
    "ProxyEnable": 1,
    "ProxyServer": "127.0.0.1:8899",
})
ok, msg = P.restore_proxy(td / "proxy_backup.json")
st = fake.store
print(f"  restore={ok}  {msg}")
print(f"  恢复后: ProxyServer={st.get('ProxyServer')} "
      f"AutoConfigURL={st.get('AutoConfigURL')} AutoDetect={st.get('AutoDetect')}")
check("P5a 恢复了 ProxyServer", st.get("ProxyServer") == "127.0.0.1:7897")
check("P5b ★崩溃恢复也能还回 PAC",
      st.get("AutoConfigURL") == "http://pac.corp.example/proxy.pac",
      str(st.get("AutoConfigURL")))
check("P5c ★崩溃恢复也能还回 AutoDetect", st.get("AutoDetect") == 1)

print()
print("=" * 74)
print("P6 read_proxy_state 暴露 pac / autodetect")
print("=" * 74)
st = P.read_proxy_state()
print(f"  {st}")
check("P6a 有 pac 键", "pac" in st)
check("P6b 有 autodetect 键", "autodetect" in st)
check("P6c 读到 PAC 值", st.get("pac") == "http://pac.corp.example/proxy.pac")

restore_real_winreg()          # 之后一律用真实环境，不再碰假注册表

print()
print("=" * 74)
print("P7 代理自检：端口没人听 → (False, 原因)，不抛")
print("=" * 74)
try:
    ok, detail = P.proxy_selftest(59999, timeout=1.5)
    err = None
except Exception as e:                                # noqa: BLE001
    ok, detail, err = None, None, e
print(f"  ok={ok}  detail={detail}  err={err}")
check("P7a 不抛异常", err is None, str(err))
check("P7b 明确返回失败", ok is False)
check("P7c 带可读原因", isinstance(detail, str) and bool(detail), str(detail))

print()
print("=" * 74)
print("P8-P9 GUI 接线")
print("=" * 74)
gui = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
check("P8a 启动日志会报 PAC 动作", "pac_note()" in gui)
check("P8b 后台线程跑自检（不卡界面）",
      "target=self._selftest" in gui and "threading.Thread" in gui)
check("P8c 零流量告警带自检结论",
      "_proxy_selftest" in gui and "代理自检" in gui)
check("P9a ★系统代理判定用实际端口（不用配置默认值）",
      'getattr(self, \'port\', config.PROXY_PORT)' in gui)
check("P9b ★PAC 会被判为「代理不对」", '"PAC 脚本 {pac}（会覆盖代理设置）"' in gui)
check("P9c ★WPAD 会被判为「代理不对」", "WPAD" in gui)

print()
ok_n = sum(1 for _, p, _ in R if p)
print(f"RESULT: {'ALL PASS' if ok_n == len(R) else 'FAIL'} ({ok_n}/{len(R)})")
for nm, p, _ in R:
    if not p:
        print("  未通过: " + nm)
sys.exit(0 if ok_n == len(R) else 1)
