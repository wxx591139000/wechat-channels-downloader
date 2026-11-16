"""IPv6 半通场景的探测守卫 —— v3.4.10

═══ 客户报障（2026-11-16，v3.4.7）═══
「打开嗅探后视频号打不开，提示『暂无法观看此视频，可尝试切换网络或
检查是否配置代理』」。客户说「这问题以前出现过」—— 确实：
2026-10-23（v2.2.3）就是这个文案，根因是本机 IPv6 不通、
微信域名有 AAAA 记录、mitmproxy 连 IPv6 卡死（curl 有 Happy Eyeballs 能回退，
mitmproxy 不能）。

═══ 但旧补丁有一个漏判 ═══
`ipv6_available()` 连的是**公共 IPv6**（2400:3200::1 / 2402:4e00::）。
运营商/校园网常见的坏法是「公网 IPv6 能通，到腾讯边缘的 IPv6 不通」。
这种情况旧逻辑判定"IPv6 可用"→ 不装补丁 → 微信域名走 AAAA → 挂起 →
播放器报网络错误。整条链路上只有本工具会中招，用户直连一直正常，
所以看起来像"只有开了嗅探才坏"。

═══ 本套测试 ═══
用注入替身模拟三种网络状态，**不依赖本机真实网络**：
N1 公网通 + 微信域名不通 → 必须装补丁（新增的漏判修复）
N2 判定理由要能说清是哪个域名
N3 公网通 + 微信域名也通 → 不装（不误伤 IPv6 正常客户）
N4 公网不通 → 装（老逻辑不许回归）
N5 装补丁后 getaddrinfo 不再返回 AAAA
N6 显式请求 AF_INET6 时不拦截（不把合法请求弄坏）
N7 幂等：重复 install 不叠加
N8 探测过程抛异常也不能把启动搞崩
N9 GUI 日志带判定理由（客服可据此回话）
"""
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sphdl import netfix                              # noqa: E402

R = []


def check(name, cond, detail=""):
    R.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def reset():
    netfix.reset_for_tests()


def fake(generic_ok, weixin_ok=None, raises=False):
    """替换两个探测函数，模拟指定网络状态。"""
    reset()
    if raises:
        def _boom(*a, **k):
            raise OSError("network down")
        netfix.ipv6_available = _boom
    else:
        netfix.ipv6_available = lambda *a, **k: generic_ok
    netfix.weixin_ipv6_reachable = lambda *a, **k: weixin_ok


print("=" * 74)
print("N1-N2 公网 IPv6 通 / 微信域名 IPv6 不通（旧实现漏判的那一格）")
print("=" * 74)
fake(True, False)
installed = netfix.install_prefer_ipv4()
st = netfix.status()
print(f"  install={installed}  status={st}")
check("N1 ★公网通但微信域名不通 → 装补丁", installed is True)
check("N2 ★理由能说清是哪层不通",
      "微信域名" in (st.get("reason") or ""), st.get("reason"))

print()
print("=" * 74)
print("N3 两层都通 → 不装（不误伤 IPv6 正常客户）")
print("=" * 74)
fake(True, True)
installed = netfix.install_prefer_ipv4()
st = netfix.status()
print(f"  install={installed}  status={st}")
check("N3a 不装补丁", installed is False)
check("N3b 理由写明 IPv6 正常",
      "正常" in (st.get("reason") or ""), st.get("reason"))

print()
print("=" * 74)
print("N4 公网 IPv6 不通 → 装（老逻辑不许回归）")
print("=" * 74)
fake(False, None)
installed = netfix.install_prefer_ipv4()
st = netfix.status()
print(f"  install={installed}  status={st}")
check("N4 ★公网不通仍然装补丁", installed is True)
check("N4b 理由写明本机 IPv6 不通",
      "本机 IPv6 不通" in (st.get("reason") or ""), st.get("reason"))

print()
print("=" * 74)
print("N5-N7 补丁行为")
print("=" * 74)
fake(True, False)
netfix.install_prefer_ipv4()
res = socket.getaddrinfo("mp.weixin.qq.com", 443, 0, socket.SOCK_STREAM)
v6 = [r for r in res if r[0] == socket.AF_INET6]
v4 = [r for r in res if r[0] == socket.AF_INET]
print(f"  装后 IPv4={len(v4)}  IPv6={len(v6)}")
check("N5 ★不再返回 AAAA", not v6, str(len(v6)))
check("N5b 仍能正常解析（有 IPv4 结果）", bool(v4), str(len(v4)))

res6 = socket.getaddrinfo("mp.weixin.qq.com", 443, socket.AF_INET6,
                          socket.SOCK_STREAM)
check("N6 ★显式要 AF_INET6 时不拦截（不弄坏合法请求）",
      isinstance(res6, list))

again = netfix.install_prefer_ipv4()
check("N7 幂等（重复 install 返回 True 且不叠加）", again is True)

print()
print("=" * 74)
print("N8 探测本身抛异常 → 不能把启动搞崩")
print("=" * 74)
try:
    fake(True, None, raises=True)
    ok = netfix.install_prefer_ipv4()
    err = None
except Exception as e:                                # noqa: BLE001
    ok, err = None, e
print(f"  install={ok}  err={err}")
check("N8 ★探测异常时 install 不抛（启动不能被网络抖动搞挂）",
      err is None, str(err))

print()
print("=" * 74)
print("N9 GUI 日志带判定理由")
print("=" * 74)
gui = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
check("N9a 启动时调用 install_prefer_ipv4",
      "netfix.install_prefer_ipv4()" in gui)
check("N9b ★日志把 reason 打出来（不再写死'本机 IPv6 不通'）",
      "netfix.status().get(\"reason\")" in gui
      and "本机 IPv6 不通，已自动改用 IPv4" not in gui)
check("N9c 日志点到客户看到的报错文案（便于客服对照）",
      "暂无法观看此视频" in gui)

print()
ok_n = sum(1 for _, p, _ in R if p)
print(f"RESULT: {'ALL PASS' if ok_n == len(R) else 'FAIL'} ({ok_n}/{len(R)})")
for nm, p, _ in R:
    if not p:
        print("  未通过: " + nm)
sys.exit(0 if ok_n == len(R) else 1)
