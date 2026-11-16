"""IPv4 优先 / IPv6 不通时自动跳过（netfix）。

═══ 为什么需要这个（2026-10-23 真实故障）═══

客户报障：v2.2.3 启动嗅探后打开视频号，微信提示
「暂无法观看此视频，可尝试切换网络或检查是否配置了代理。」

诊断过程：
  · 系统代理 127.0.0.1:8899 正常，mitmproxy 在跑
  · 微信容器 WeChatAppEx.exe 确实连上了代理
  · 但代理里**一条微信域名的 flow 都没有**
  · 同一代理访问 open.workbuddy.cn（**只有 IPv4**）→ 200，0.26s
  · 同一代理访问 mp.weixin.qq.com（**有 IPv4 + IPv6**）→ 超时
  · 本机 IPv6 连通性：全部 TimeoutError
  · 直连 mp.weixin.qq.com → 200，0.5s（curl 有 Happy Eyeballs 会回退 IPv4）

→ **根因：本机 IPv6 不通，但域名有 AAAA 记录，mitmproxy 连 IPv6 就卡死。**
  微信所有域名（channels/finder/mp.weixin）都有 AAAA，所以全军覆没。
  curl/浏览器能自动回退，mitmproxy 不能 → 只有它出问题。

═══ 做法 ═══

启动时探测 IPv6 是否可用（连公共 IPv6 DNS 的 443）：
  · 可用 → 不动（保持双栈，未来 IPv6 正常时不影响）
  · 不可用 → 给 socket.getaddrinfo 装一层过滤，丢掉 AF_INET6 结果

★ 这个补丁是**进程内**的，不影响系统设置，不改注册表，
  只作用于本工具（含内嵌的 mitmproxy、requests 下载、公众号解析）。
"""

import socket
import ssl
import time

_ORIG_GETADDRINFO = None
_INSTALLED = False
_IPV6_OK = None
_REASON = ""

# 用于探测的公共 IPv6（阿里 / 腾讯 DNS 的 IPv6 地址）
_PROBE_V6 = ("2400:3200::1", "2402:4e00::")

# ★ v3.4.10：**微信侧 IPv6** 单独探测。
#   背景（2026-11-16 客户报障，v3.4.7）：「打开嗅探后视频号打不开，提示
#   『暂无法观看此视频，可尝试切换网络或检查是否配置代理』」——
#   与 2026-10-23 那次（v2.2.3）是同一句话、同一个机理（mitmproxy 连 IPv6 卡死）。
#   但旧探测只连**公共 IPv6**（2400:3200::1），它通了就不装补丁；
#   而运营商/校园网常见的半通状态是：公网 IPv6 能通、到腾讯的边缘 IPv6 不通。
#   于是补丁不装 → 微信域名 AAAA 被优先使用 → 连接挂起 → 播放器报网络错误。
#   所以必须对**真实域名**再探一次，任一不通就强制 IPv4。
_WEIXIN_PROBE_HOSTS = (
    "channels.weixin.qq.com",      # 视频号页面/接口
    "mp.weixin.qq.com",           # 公众号页面/心跳
    "finder.video.qq.com",        # 视频号视频 CDN
)

_MARKER = "netfix"

# 最近一次 IPv6 探测失败的域名（写进 GUI 日志，方便客服判断）
_LAST_V6_FAIL = ""


def ipv6_available(timeout: float = 1.5) -> bool:
    """探测本机 IPv6 是否真的能出网（有地址 ≠ 能连）。"""
    global _IPV6_OK
    if _IPV6_OK is not None:
        return _IPV6_OK
    for ip in _PROBE_V6:
        s = None
        try:
            s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            s.settimeout(timeout)
            t0 = time.time()
            s.connect((ip, 443))
            _IPV6_OK = True
            return True
        except Exception:
            continue
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    _IPV6_OK = False
    return False


def weixin_ipv6_reachable(timeout: float = 0.8):
    """微信域名逐个做 **IPv6 直连**探测。

    返回：
      True  —— 探到的微信域名 IPv6 都能连上
      False —— 至少一个域名 IPv6 连不上（半通状态，必须强制 IPv4）
      None  —— 这些域名压根没有 AAAA 记录（无从判断，按"可用"处理）

    ★ 为什么不能只用 ipv6_available()：它连的是公共 IPv6 DNS，
      和"到腾讯边缘的 IPv6 通不通"是两件事。客户最常见的坏法是
      公网 IPv6 通、微信域名 IPv6 不通 —— 旧实现会因此漏装补丁。
    """
    global _LAST_V6_FAIL
    orig = _ORIG_GETADDRINFO or socket.getaddrinfo
    verdict = None
    _LAST_V6_FAIL = ""
    for host in _WEIXIN_PROBE_HOSTS:
        try:
            infos = [r for r in orig(host, 443, 0, socket.SOCK_STREAM)
                     if r[0] == socket.AF_INET6]
        except Exception:
            continue                      # 解析失败：这一条不参与判断
        if not infos:
            continue                      # 没有 AAAA：不参与判断
        addr = infos[0][4][0]
        s = None
        try:
            s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect((addr, 443))
            ok = True
        except Exception:
            ok = False
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        if not ok:
            _LAST_V6_FAIL = f"{host} 的 IPv6 地址连不上"
            return False
        verdict = True
    return verdict


# ★ v3.4.11：微信域名 IPv6「能用但慢」的判定阈值。
#   TCP 能连上 ≠ 能用 —— 客户 2026-11-16 的机器就是 TCP 握手成功（所以
#   v3.4.10 的探活判"IPv6 正常"、不装补丁），但完整请求要 11294ms。
NET_SLOW_MS = 2500
# 探测单族单域名的预算（握手 + 首字节）
_PROBE_TIMEOUT = 2.5


def _probe_family(host: str, family: int, timeout: float = _PROBE_TIMEOUT):
    """对指定地址族做「TCP 连接 + TLS 握手 + HTTP 首字节」全链路探测。

    返回 (ok, ms, err)。ms 是**全链路**耗时，不是连接耗时 —— 这正是
    v3.4.10 那版漏掉的东西：只测 connect，测不出劣化。

    ★ 证书不校验：只量时间，不判真伪（校验会引入 CA 干扰，反而测不准）。
    """
    orig = _ORIG_GETADDRINFO or socket.getaddrinfo
    try:
        infos = orig(host, 443, family, socket.SOCK_STREAM)
    except Exception as e:                            # noqa: BLE001
        return False, 0, f"解析失败 {type(e).__name__}"
    if not infos:
        return False, 0, "无该族地址"
    addr = infos[0][4][0]
    t0 = time.time()
    s = None
    ss = None
    try:
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((addr, 443))
        ctx = ssl._create_unverified_context()
        ss = ctx.wrap_socket(s, server_hostname=host)
        ss.settimeout(timeout)
        ss.sendall(f"HEAD / HTTP/1.1\r\nHost: {host}\r\n"
                   f"Connection: close\r\n\r\n".encode())
        ss.recv(1)                                    # 首字节到手才算"能用"
        return True, int((time.time() - t0) * 1000), ""
    except Exception as e:                            # noqa: BLE001
        return False, int((time.time() - t0) * 1000), type(e).__name__
    finally:
        for _x in (ss, s):
            if _x is not None:
                try:
                    _x.close()
                except Exception:                     # noqa: BLE001
                    pass


def judge_v6(v6_ok: bool, v6_ms: int, v4_ok: bool, v4_ms: int) -> str:
    """纯函数：由「v6/v4 各自通不通、多快」判定 IPv6 该不该被弃用（v3.4.11）。

    返回 "ok" / "fail" / "slow" / "unknown"：
      · fail   —— v6 不通而 v4 通（典型半通）
      · slow   —— v6 通，但 >NET_SLOW_MS 或比 v4 慢 3 倍且差 800ms 以上
      · ok     —— v6 与 v4 相当
      · unknown—— v4 也不通 / 都没测出 → 不据此改行为（避免瞎折腾）

    ★ 为什么需要 slow 这一档：TCP 探活会把「握手成功但传输极慢」误判为正常，
      而视频号是持续拉流，慢就等于打不开。
    """
    if not v4_ok:
        return "unknown"                              # 参考系都没有，不判
    if not v6_ok:
        return "fail"
    if v6_ms > NET_SLOW_MS:
        return "slow"
    if v6_ms > max(v4_ms * 3, v4_ms + 800) and v6_ms > 1200:
        return "slow"
    return "ok"


def diagnose_weixin_v6(hosts=None, timeout: float = _PROBE_TIMEOUT):
    """对微信域名做 v6/v4 全链路对比探测，返回 (verdict, detail)。

    verdict: "ok" / "fail" / "slow" / "no_aaaa" / "unknown"
    detail : 人话，直接进日志给客户看，例如
             「channels.weixin.qq.com：IPv6 11294ms / IPv4 320ms（慢 35 倍）」

    ★ 这条要跑 3 个域名 × 2 个族，最坏 ~15s —— 只能放后台线程，
      **不要**放进启动路径（会把"启动嗅探"拖成十几秒）。
    """
    global _LAST_V6_FAIL
    worst = ("ok", "")
    seen_aaaa = False
    for host in (hosts or _WEIXIN_PROBE_HOSTS):
        v6_ok, v6_ms, v6_err = _probe_family(host, socket.AF_INET6, timeout)
        if not v6_ok and v6_err == "无该族地址":
            continue                                  # 没 AAAA，不参与判断
        seen_aaaa = True
        v4_ok, v4_ms, v4_err = _probe_family(host, socket.AF_INET, timeout)
        v = judge_v6(v6_ok, v6_ms, v4_ok, v4_ms)
        if v == "fail":
            _LAST_V6_FAIL = f"{host} 的 IPv6 连不上"
            return "fail", (f"{host}：IPv6 不通（{v6_err or '超时'}），"
                            f"IPv4 {v4_ms}ms 正常")
        if v == "slow":
            ratio = f"，慢 {round(v6_ms / max(v4_ms, 1))} 倍" if v6_ms and v4_ms else ""
            _LAST_V6_FAIL = f"{host} 的 IPv6 极慢（{v6_ms}ms）"
            return "slow", (f"{host}：IPv6 {v6_ms}ms / IPv4 {v4_ms}ms{ratio}"
                            "（能连上但根本跑不动）")
        if worst[0] == "ok" and v6_ok:
            worst = ("ok", f"{host}：IPv6 {v6_ms}ms / IPv4 {v4_ms}ms")
    if not seen_aaaa:
        return "no_aaaa", "微信域名没有 IPv6 记录（无需处理）"
    return worst


def install_prefer_ipv4(force: bool = False, reason: str = "") -> bool:
    """IPv6 不通时，让 getaddrinfo 只返回 IPv4。

    返回 True = 已装补丁（或本来就有 IPv6，无需装）。

    force=True 时无条件跳过 IPv6（给用户手动兜底用）。

    ★ v3.4.10：判断分两层 ——
      ① 公共 IPv6 不通 → 装（老逻辑）
      ② 公共 IPv6 通、但**微信域名** IPv6 不通 → 也装（新逻辑，客户 11-16 报障）
      两层都通过才不装。原因写进 _REASON，GUI 直接打给客户看。
    """
    global _ORIG_GETADDRINFO, _INSTALLED, _REASON
    if _INSTALLED:
        return True
    if force:
        _REASON = reason or "手动强制 IPv4"
    else:
        # ★ v3.4.10：探测本身抛异常时**按"IPv6 不可信"处理**（装补丁）。
        #   理由：探测失败的方向不重要，代价不对称 ——
        #   误装 = 少走 IPv6，功能不受影响；漏装 = 视频号整片打不开。
        #   这里吞掉异常而不是往外抛，避免启动被一次网络抖动搞挂。
        try:
            generic_ok = ipv6_available()
        except Exception as e:                        # noqa: BLE001
            generic_ok = False
            _REASON = f"IPv6 探测异常（{type(e).__name__}）"
        if not generic_ok:
            if not _REASON:
                _REASON = "本机 IPv6 不通"
        else:
            try:
                v = weixin_ipv6_reachable()
            except Exception as e:                    # noqa: BLE001
                v = False
                _REASON = f"微信域名 IPv6 探测异常（{type(e).__name__}）"
            if v is False:
                if not _REASON:
                    _REASON = ("公网 IPv6 通但微信域名不通（"
                               f"{_LAST_V6_FAIL or '连接超时'}）")
            else:
                _REASON = ("IPv6 正常（含微信域名）" if v
                           else "微信域名无 IPv6 记录")
                return False

    _ORIG_GETADDRINFO = socket.getaddrinfo

    def _ipv4_only(host, port, family=0, type=0, proto=0, flags=0):
        # 调用方明确要 IPv6 时不拦截（否则会把合法请求弄坏）
        if family == socket.AF_INET6:
            return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
        res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
        out = [r for r in res if r[0] != socket.AF_INET6]
        # 只有 IPv6 记录的域名（极罕见）→ 原样返回，别把请求弄死
        return out or res

    _ipv4_only.__name__ = "getaddrinfo_ipv4_preferred"
    socket.getaddrinfo = _ipv4_only
    _INSTALLED = True
    return True


def status() -> dict:
    return {
        "ipv6_ok": _IPV6_OK,
        "patched": _INSTALLED,
        "reason": _REASON,
    }


def reset_for_tests():
    """仅供测试：还原补丁 + 清缓存。"""
    global _INSTALLED, _ORIG_GETADDRINFO, _IPV6_OK
    if _INSTALLED and _ORIG_GETADDRINFO is not None:
        socket.getaddrinfo = _ORIG_GETADDRINFO
    _INSTALLED = False
    _ORIG_GETADDRINFO = None
    _IPV6_OK = None
    global _REASON
    _REASON = ""
