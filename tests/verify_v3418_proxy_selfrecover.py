#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.18 守卫：系统代理「被自己污染」后还能不能救回来。

★★★ 真机事故（2026-11-24，本机）
  收工时发现系统代理是 `ProxyEnable=1 / ProxyServer=127.0.0.1:8899`，
  而 8899 **没有任何进程在监听** —— 等于整台机器走系统代理的程序全部断网
  （用户真实代理是 verge-mihomo 的 7897，被我们覆盖掉了）。

  更糟的是「恢复网络代理」按钮也救不回来，因为快照会被**自己污染**：

    ① 第一次接管 → 快照正确存下原件（127.0.0.1:7897）
    ② 进程被强杀/崩溃 → 注册表留在 127.0.0.1:8899，快照仍是 7897
    ③ 用户再点「启动嗅探」→ `save_proxy_backup()` **无条件覆盖**，
       把"当前状态"（就是 8899 自己）写成新快照
    ④ 此后任何 restore 都把 8899 写回去 —— 越点越断网，且查不出原因

  修法（本测试锁死）：
    · `save_proxy_backup`：当前已是己方地址 + 已有干净快照 → **不覆盖**；
      没有干净快照 → 写 `poisoned: true`，让恢复走「兜底关闭代理」
    · `restore_proxy` / `ProxyManager.cleanup` / `_setup_windows`：
      只要手里这个"原代理"是己方地址，一律**不写回**，改为关闭代理

★ 全程用**假 winreg**（注入 sys.modules），一个字节都不碰真实注册表。

跑法（在 sphdl/ 下）：
  ../.venv/Scripts/python.exe tests/verify_v3418_proxy_selfrecover.py
"""
import json
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


# ───────────────────────── 假注册表 ─────────────────────────

class FakeReg:
    """最小可用的 HKCU\\...\\Internet Settings 假注册表。"""

    def __init__(self, values=None):
        self.store = dict(values or {})
        self.writes = []          # [(name, type, value)]
        self._old = sys.modules.get("winreg")

    # winreg 常量
    HKEY_CURRENT_USER = 0x80000001
    KEY_ALL_ACCESS = 0xF003F
    KEY_READ = 0x20019
    REG_DWORD = 4
    REG_SZ = 1

    def OpenKey(self, root, path, reserved=0, access=0):
        return Handle(self)

    def QueryValueEx(self, key, name):
        if name not in self.store:
            raise OSError(2, "not found")
        return self.store[name], 1

    def SetValueEx(self, key, name, reserved, typ, value):
        self.store[name] = value
        self.writes.append((name, typ, value))

    def DeleteValue(self, key, name):
        if name not in self.store:
            raise OSError(2, "not found")
        del self.store[name]

    def CloseKey(self, key):
        pass

    def install(self):
        # ★ 必须做「半透传」：platform.system() 内部也会 import winreg 并使用
        #   OpenKeyEx 等我们没实现的函数。只替换读写那几个函数，其余属性
        #   交给真实 winreg —— 否则连 platform 都跑不起来。
        real = self._old or __import__("winreg")

        class _Passthrough(types.ModuleType):
            def __getattr__(self, name):
                return getattr(real, name)

        mod = _Passthrough("winreg")
        for attr in ("HKEY_CURRENT_USER", "KEY_ALL_ACCESS", "KEY_READ",
                     "REG_DWORD", "REG_SZ"):
            setattr(mod, attr, getattr(self, attr))
        for fn in ("OpenKey", "QueryValueEx", "SetValueEx", "DeleteValue",
                   "CloseKey"):
            setattr(mod, fn, getattr(self, fn))
        sys.modules["winreg"] = mod
        return self

    def uninstall(self):
        if self._old is not None:
            sys.modules["winreg"] = self._old
        else:
            sys.modules.pop("winreg", None)


class Handle:
    def __init__(self, reg):
        self.reg = reg


def main():
    from sphdl import proxy_manager as P

    print("\n== A. 判据（纯函数，不碰注册表）==")
    check("A1 127.0.0.1:8899 是己方地址", P.is_self_addr("127.0.0.1:8899"))
    check("A2 localhost:8899 也算", P.is_self_addr("localhost:8899"))
    check("A3 复合写法也能认出来",
          P.is_self_addr("http=127.0.0.1:8899;https=127.0.0.1:8899"))
    check("A4 [::1]:8899 也算", P.is_self_addr("[::1]:8899"))
    check("A5 用户的 Clash 7897 不算", not P.is_self_addr("127.0.0.1:7897"))
    check("A6 只写 IP 没端口不算（那是残缺值，别乱判）",
          not P.is_self_addr("127.0.0.1"))
    check("A7 空/None 不算", not P.is_self_addr("") and not P.is_self_addr(None))
    check("A8 快照 poisoned 标记生效",
          P.snapshot_is_poisoned({"poisoned": True, "server": "1.2.3.4:1"}))
    check("A9 干净快照不判污染",
          not P.snapshot_is_poisoned({"server": "127.0.0.1:7897"}))

    print("\n== B. save_proxy_backup 不许把自己的地址写成'用户原状' ==")
    with tempfile.TemporaryDirectory() as td:
        bak = Path(td) / "proxy_backup.json"
        clean = {"enabled": 1, "server": "127.0.0.1:7897", "pac": None,
                 "autodetect": None, "saved_at": "2026-11-24 08:00:00"}
        bak.write_text(json.dumps(clean), encoding="utf-8")

        reg = FakeReg({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8899"}).install()
        try:
            P.save_proxy_backup(bak)
        finally:
            reg.uninstall()
        got = json.loads(bak.read_text(encoding="utf-8"))
        check("B1 已有干净快照 + 当前是己方地址 → 不覆盖旧快照",
              got.get("server") == "127.0.0.1:7897", str(got.get("server")))
        check("B2 保留的是有效快照（没被标 poisoned）",
              not got.get("poisoned"))

    with tempfile.TemporaryDirectory() as td:
        bak = Path(td) / "proxy_backup.json"
        reg = FakeReg({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8899"}).install()
        try:
            P.save_proxy_backup(bak)
        finally:
            reg.uninstall()
        got = json.loads(bak.read_text(encoding="utf-8"))
        check("B3 没有旧快照 + 当前是己方地址 → 标 poisoned",
              got.get("poisoned") is True, str(got))
        check("B4 poisoned 快照带说明文字", bool(got.get("note")))

    with tempfile.TemporaryDirectory() as td:
        bak = Path(td) / "proxy_backup.json"
        reg = FakeReg({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7897"}).install()
        try:
            P.save_proxy_backup(bak)
        finally:
            reg.uninstall()
        got = json.loads(bak.read_text(encoding="utf-8"))
        check("B5 正常情况照旧写入用户原代理",
              got.get("server") == "127.0.0.1:7897" and not got.get("poisoned"),
              str(got))

    print("\n== C. restore_proxy：污染快照必须走「兜底关闭」 ==")
    with tempfile.TemporaryDirectory() as td:
        bak = Path(td) / "proxy_backup.json"
        bak.write_text(json.dumps({"enabled": 1, "server": "127.0.0.1:7897",
                                   "saved_at": "2026-11-24 08:00:00"}),
                       encoding="utf-8")
        reg = FakeReg({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8899"}).install()
        try:
            ok, msg = P.restore_proxy(bak)
        finally:
            reg.uninstall()
        check("C1 干净快照 → 恢复用户代理 7897",
              ok and reg.store.get("ProxyServer") == "127.0.0.1:7897",
              str(reg.store.get("ProxyServer")))
        check("C2 干净快照 → ProxyEnable 保持开启",
              reg.store.get("ProxyEnable") == 1)

    for label, snap in (
            ("C3 快照 server 就是己方地址", {"enabled": 1,
                                             "server": "127.0.0.1:8899"}),
            ("C4 快照被标 poisoned", {"enabled": 1, "server": "127.0.0.1:8899",
                                      "poisoned": True})):
        with tempfile.TemporaryDirectory() as td:
            bak = Path(td) / "proxy_backup.json"
            bak.write_text(json.dumps(snap), encoding="utf-8")
            reg = FakeReg({"ProxyEnable": 1,
                           "ProxyServer": "127.0.0.1:8899"}).install()
            try:
                ok, msg = P.restore_proxy(bak)
            finally:
                reg.uninstall()
            check(f"{label} → 关闭代理（不是把 8899 写回去）",
                  ok and reg.store.get("ProxyEnable") == 0,
                  f"enable={reg.store.get('ProxyEnable')}")
            check(f"{label} → 提示用户自己去重开 VPN",
                  "Clash" in msg or "VPN" in msg, msg[:40])

    print("\n== D. 无快照时必须兜底关闭 ==")
    with tempfile.TemporaryDirectory() as td:
        bak = Path(td) / "proxy_backup.json"          # 不创建
        reg = FakeReg({"ProxyEnable": 1,
                       "ProxyServer": "127.0.0.1:8899"}).install()
        try:
            ok, msg = P.restore_proxy(bak)
        finally:
            reg.uninstall()
        check("D1 无快照 → 关闭代理", ok and reg.store.get("ProxyEnable") == 0)

    print("\n== E. ProxyManager.cleanup 不许把残留的 8899 当原状写回 ==")
    reg = FakeReg({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8899"}).install()
    try:
        pm = P.ProxyManager(port=8899)
        pm._touched = True
        pm._was_enabled = True
        pm._was_server = "127.0.0.1:8899"      # 上次崩溃的残留
        pm.cleanup()
        st = dict(reg.store)
    finally:
        reg.uninstall()
    check("E1 残留己方地址 → 关闭代理", st.get("ProxyEnable") == 0,
          f"enable={st.get('ProxyEnable')}")
    check("E2 没有把 8899 写回 ProxyServer",
          st.get("ProxyServer") != "127.0.0.1:8899", str(st.get("ProxyServer")))

    print("\n== F. _setup_windows 读到己方地址时不记成'用户原状' ==")
    reg = FakeReg({"ProxyEnable": 1, "ProxyServer": "127.0.0.1:8899"}).install()
    try:
        pm = P.ProxyManager(port=8899)
        pm._setup_windows()
        was_enabled, was_server = pm._was_enabled, pm._was_server
        st = dict(reg.store)
    finally:
        reg.uninstall()
    check("F1 记录的「原状」不是己方地址", was_server is None, str(was_server))
    check("F2 记录的原状状态为关闭", was_enabled is False, str(was_enabled))
    check("F3 接管后仍正常指向本工具", st.get("ProxyServer") == "127.0.0.1:8899")

    print("\n== G. 接线守卫（源码级：别把防线写在没人调用的地方）==")
    gui_src = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
    pm_src = (ROOT / "sphdl" / "proxy_manager.py").read_text(encoding="utf-8")
    check("G1 启动时会查「上次是不是没还原干净」",
          "stale_self_proxy" in gui_src)
    check("G2 提示里给了用户能点的按钮名（恢复网络代理）",
          "恢复网络代理" in gui_src)
    check("G3 接管时记原状前先判己方地址",
          pm_src.count("is_self_addr(") >= 3, str(pm_src.count("is_self_addr(")))
    check("G4 保存快照前会判污染（不再无条件覆盖）",
          "snapshot_is_poisoned(_old" in pm_src or "snapshot_is_poisoned(_old," in pm_src)
    check("G5 恢复代理时会判污染并兜底关闭",
          "_poisoned" in pm_src)

    bad = [n for n, ok, _ in RESULTS if not ok]
    print("\n" + "=" * 60)
    print(f"共 {len(RESULTS)} 项，失败 {len(bad)} 项"
          + (f"：{bad}" if bad else "，全绿 ✅"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
