"""
Windows 系统代理管理（自动设置/清理 mitmproxy 代理）
改编自参考实现 ThinkerWen/wechat-downloader 的 proxy_manager.py
"""
import platform
import time
from pathlib import Path


# ───────────────────────── 自污染判据（v3.4.18） ─────────────────────────
#
# ★★★ 2026-11-24 真机踩到：本机系统代理被留在 127.0.0.1:8899（己方地址），
#     而 8899 没有任何监听 → 浏览器/所有走系统代理的程序全部断网。
#
#   为什么「恢复网络代理」按钮也救不回来：快照文件会被**自己污染**。
#   典型序列（本机就是）：
#     ① 第一次接管：快照存对（原代理 127.0.0.1:7897）
#     ② 进程被强杀 / 崩溃：注册表留在 127.0.0.1:8899，快照还是 7897
#     ③ 用户再点「启动嗅探」：save_proxy_backup() **无条件覆盖**，
#        把"当前状态"（也就是 8899 自己）写成新快照
#     ④ 之后任何 restore 都把 8899 写回去 —— 越点越断网，且查不出原因
#
#   两条防线：
#     1) 保存时：当前 server 就是己方地址 + 已有快照 → **不覆盖**（保住真的原件）
#     2) 恢复时：快照里存的是己方地址 → 视为无效快照，**兜底关闭代理**，
#        并明确告诉用户"你原来的代理（Clash/VPN）请自己重开"
_SELF_HOSTS = ("127.0.0.1", "localhost", "::1")


def _parse_hostport(server) -> tuple:
    """把 ProxyServer 值拆成 (host, port)。兼容 "http=...;https=..." 复合形式。"""
    if not server:
        return "", 0
    s = str(server).strip()
    if "=" in s:                       # 复合写法：取最后一段 http/https
        cand = ""
        for part in s.split(";"):
            if not part.strip():
                continue
            v = part.split("=", 1)[-1].strip()
            if v.lower().startswith("http"):
                cand = v.split("://", 1)[-1]
        s = cand or s.split(";")[0].split("=", 1)[-1].strip()
    s = s.split("://", 1)[-1]
    if s.startswith("["):              # [::1]:8899
        host, _, port = s.partition("]")
        host = host.lstrip("[")
        port = port.lstrip(":")
    elif ":" in s:
        host, _, port = s.rpartition(":")
    else:
        host, port = s, ""
    try:
        return host.strip().lower(), int(port or 0)
    except ValueError:
        return host.strip().lower(), 0


def is_self_addr(server, port: int = 8899) -> bool:
    """这个代理地址是不是**我们自己**（127.0.0.1:<本工具端口>）。"""
    host, p = _parse_hostport(server)
    return host in _SELF_HOSTS and p == int(port)


def snapshot_is_poisoned(st, port: int = 8899) -> bool:
    """快照里存的是不是己方地址（= 已被自己污染，不能拿来恢复）。"""
    if not isinstance(st, dict):
        return False
    return bool(st.get("poisoned")) or is_self_addr(st.get("server"), port)


def stale_self_proxy(port: int = 8899) -> bool:
    """系统代理是否被留在「本工具地址」上，而那个端口没人监听。

    这正是 2026-11-24 本机断网的那个状态：`ProxyEnable=1 /
    ProxyServer=127.0.0.1:8899`，8899 无监听 → 所有走系统代理的程序全挂。
    启动时查一次，命中就在日志里提示「点【恢复网络代理】」，别让用户
    自己去找「为什么突然上不了网」。
    """
    if platform.system().lower() != "windows":
        return False
    st = read_proxy_state()
    if not st.get("enabled") or not is_self_addr(st.get("server"), port):
        return False
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.6):
            return False        # 端口有人监听（可能是本工具在跑），不算残留
    except OSError:
        return True


class ProxyManager:
    def __init__(self, host="127.0.0.1", port=8899):
        self.host = host
        self.port = port
        self.system = platform.system()
        self._was_enabled = None
        self._was_server = None   # 原 ProxyServer 值（用于精确恢复）
        # ★ v3.4.10：PAC / WPAD 原值。系统代理优先级是
        #   PAC > 自动发现 > ProxyServer，只写 ProxyServer 会被它们完全盖掉
        #   （客户 11-16 报障就是"设了代理但零流量"）。
        self._was_pac = None
        self._was_autodetect = None
        self._touched = False     # 是否真正改过注册表

    def setup(self, backup_path=None) -> bool:
        if self.system.lower() == "windows":
            # 接管前先把当前代理状态落盘（持久快照）：
            # 进程崩溃/被强杀后 atexit 不会执行，GUI「恢复网络代理」按钮
            # 靠这个文件仍能恢复到接管前的状态（2026-08-25 朋友电脑断网事故）。
            if backup_path is not None:
                try:
                    save_proxy_backup(backup_path)
                except Exception:
                    pass
            return self._setup_windows()
        print(f"[提示] 请手动设置系统代理: {self.host}:{self.port}")
        return False

    def _setup_windows(self) -> bool:
        try:
            import winreg
            import ctypes

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
                0, winreg.KEY_ALL_ACCESS)
            try:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                self._was_enabled = bool(enabled)
            except OSError:
                self._was_enabled = False
            try:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                self._was_server = server
            except OSError:
                self._was_server = None

            # ★ v3.4.18：接管前读到的若是**我们自己**（上次崩溃残留），
            #   说明真正的原代理已经无从得知 —— 不把它记成"原状"，
            #   否则 cleanup / 应急恢复会把断网状态当成用户原来的设置写回去。
            if is_self_addr(self._was_server, self.port):
                self._was_server = None
                self._was_enabled = False

            # ★★★ v3.4.10：必须先摘掉 PAC（AutoConfigURL）和 WPAD 自动发现。
            #
            #   客户报障（2026-11-16，v3.4.7）：启动嗅探后视频号报
            #   「暂无法观看此视频，可尝试切换网络或检查是否配置代理」，
            #   日志显示 **6 次嗅探、14 分钟、代理里零流量**。
            #
            #   根因：Windows 的代理优先级是
            #       PAC(AutoConfigURL) / 自动发现(AutoDetect)  >  ProxyServer
            #   只写 ProxyEnable + ProxyServer，若机器上残留 PAC（Clash 的
            #   "PAC 模式"、公司笔记本的组策略脚本、旧 VPN 留下的自动配置），
            #   系统就**完全忽略**我们写的 127.0.0.1:8899 →
            #   应用所有请求按 PAC 去走，我们的代理一个字节都收不到。
            #   表现得就跟"微信没走代理"一样，但其实是系统根本没采纳我们的设置。
            #
            #   处理：读出来 → **备份** → 临时删除（AutoDetect 置 0）→
            #   停止嗅探时原样还回去（cleanup / restore_proxy 都做了）。
            try:
                pac, _ = winreg.QueryValueEx(key, "AutoConfigURL")
                self._was_pac = pac
            except OSError:
                self._was_pac = None
            if self._was_pac:
                try:
                    winreg.DeleteValue(key, "AutoConfigURL")
                except OSError:
                    pass
            try:
                auto, _ = winreg.QueryValueEx(key, "AutoDetect")
                self._was_autodetect = int(auto)
            except OSError:
                self._was_autodetect = None
            if self._was_autodetect:
                try:
                    winreg.SetValueEx(key, "AutoDetect", 0, winreg.REG_DWORD, 0)
                except OSError:
                    pass

            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, f"{self.host}:{self.port}")
            self._touched = True
            winreg.CloseKey(key)

            try:
                ctypes.windll.Wininet.InternetSetOptionW(0, 39, 0, 0)  # SETTINGS_CHANGED
                ctypes.windll.Wininet.InternetSetOptionW(0, 37, 0, 0)  # REFRESH
            except Exception:
                pass
            return True
        except Exception as e:
            print(f"[错误] 设置系统代理失败: {e}")
            return False

    def pac_note(self) -> str:
        """本次接管为"绕开 PAC/自动发现"做了什么（给日志用，空串=没动）。"""
        bits = []
        if getattr(self, "_was_pac", None):
            bits.append(f"PAC 脚本 {self._was_pac}")
        if getattr(self, "_was_autodetect", None):
            bits.append("自动发现(WPAD)")
        return "、".join(bits)

    def cleanup(self) -> bool:
        if self.system.lower() != "windows":
            return True
        try:
            import winreg
            import ctypes
            if not self._touched:
                return True
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
                0, winreg.KEY_ALL_ACCESS)
            # 精确恢复到运行前的状态（原来开着用户自己的代理 → 原样还给用户）
            #
            # ★ v3.4.18：如果"运行前"读到的就是**我们自己**（上一次崩溃没还原，
            #   注册表里留着 127.0.0.1:8899），绝不能原样写回 —— 那等于把
            #   「代理指向没人监听的端口」这个故障当成用户原状固化。改为关闭代理。
            _self = is_self_addr(self._was_server, self.port)
            if self._was_enabled and not _self:
                winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            else:
                winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
            if self._was_server is not None and not _self:
                winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, self._was_server)
            if _self:
                # 顺手把残留的己方地址清掉：代理虽已关闭（不生效），
                # 但 Windows 设置里还显示 127.0.0.1:8899，用户会以为是我们给他设的
                try:
                    winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, "")
                except OSError:
                    pass
            # ★ v3.4.10：把期间摘掉的 PAC / 自动发现还回去 ——
            #   不还的话，用户原来靠 PAC 上网（公司网/Clash PAC 模式）
            #   在停止嗅探后就会"能上微信但打不开网页"，比抓不到视频更严重。
            try:
                if getattr(self, "_was_pac", None):
                    winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ,
                                      self._was_pac)
            except OSError:
                pass
            try:
                if getattr(self, "_was_autodetect", None):
                    winreg.SetValueEx(key, "AutoDetect", 0, winreg.REG_DWORD,
                                      int(self._was_autodetect))
            except OSError:
                pass
            winreg.CloseKey(key)
            try:
                ctypes.windll.Wininet.InternetSetOptionW(0, 39, 0, 0)  # SETTINGS_CHANGED
                ctypes.windll.Wininet.InternetSetOptionW(0, 37, 0, 0)  # REFRESH
            except Exception:
                pass
            self._touched = False
            return True
        except Exception as e:
            print(f"[警告] 清理系统代理失败，请手动检查: {e}")
            return False


# ---------------- 持久快照 / 应急恢复 ----------------

_PROXY_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _broadcast_proxy_change():
    """通知系统代理设置已变更（让浏览器/微信立即生效）。"""
    try:
        import ctypes
        ctypes.windll.Wininet.InternetSetOptionW(0, 39, 0, 0)  # SETTINGS_CHANGED
        ctypes.windll.Wininet.InternetSetOptionW(0, 37, 0, 0)  # REFRESH
    except Exception:
        pass


def read_proxy_state() -> dict:
    """读取当前系统代理状态（只读，不修改）。
    返回 {"enabled": 0/1, "server": "host:port" 或 None}"""
    state = {"enabled": 0, "server": None, "pac": None, "autodetect": None}
    if platform.system().lower() != "windows":
        return state
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PROXY_REG_PATH, 0, winreg.KEY_READ)
        try:
            state["enabled"] = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
        except OSError:
            pass
        try:
            state["server"] = winreg.QueryValueEx(key, "ProxyServer")[0]
        except OSError:
            pass
        # ★ v3.4.10：PAC / 自动发现也要进快照，否则崩溃后用快照恢复，
        #   用户原来的 PAC 就永久丢了（公司网会直接打不开网页）。
        try:
            state["pac"] = winreg.QueryValueEx(key, "AutoConfigURL")[0]
        except OSError:
            pass
        try:
            state["autodetect"] = int(winreg.QueryValueEx(key, "AutoDetect")[0])
        except OSError:
            pass
        winreg.CloseKey(key)
    except Exception:
        pass
    return state


def save_proxy_backup(path) -> dict:
    """把当前代理状态快照写入 JSON 文件（引擎接管代理前调用）。

    ★ v3.4.18：不再无条件覆盖。
      - 当前系统代理已经是**己方地址**（说明上一次接管没还原干净），
        而磁盘上已有快照 → **保留旧快照**（那才是用户的原件），直接返回它；
      - 没有旧快照、且当前就是己方地址 → 说明原件已经丢了，
        写一份带 `poisoned: true` 的快照，让 restore 走"兜底关闭代理"而不是
        把自己的 8899 写回去（那样等于把断网固化下来）。
    """
    import json
    import datetime

    st = read_proxy_state()
    _self_port = 8899
    try:                                   # 端口以配置为准（避免硬编码漂移）
        from .config import PROXY_PORT as _self_port
    except Exception:                      # noqa: BLE001
        pass

    _old = None
    try:
        _old = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:                      # noqa: BLE001
        _old = None

    if is_self_addr(st.get("server"), _self_port):
        if isinstance(_old, dict) and not snapshot_is_poisoned(_old, _self_port):
            return _old                    # 保住真正的原件，绝不覆盖
        st["poisoned"] = True
        st["note"] = ("保存时系统代理已是本工具地址，说明上一次接管未还原，"
                      "无法得知用户原代理；恢复时将直接关闭代理")

    st["saved_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    Path(path).write_text(json.dumps(st, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    return st


def restore_proxy(backup_path) -> tuple:
    """应急恢复网络代理（GUI「恢复网络代理」按钮）。

    - 有快照：恢复到接管前的状态（原来用 Clash 等 VPN → 恢复 VPN 端口；
      原来无代理 → 关闭代理）
    - 无快照（崩溃后/旧版本）：兜底直接关闭代理，并提示用户如用 VPN 自行重开
    返回 (ok, 说明文字)
    """
    import json

    if platform.system().lower() != "windows":
        return True, "非 Windows，无需恢复"
    backup = None
    try:
        backup = json.loads(Path(backup_path).read_text(encoding="utf-8"))
    except Exception:
        backup = None

    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PROXY_REG_PATH, 0,
                             winreg.KEY_ALL_ACCESS)
        _self_port = 8899
        try:
            from .config import PROXY_PORT as _self_port
        except Exception:                          # noqa: BLE001
            pass
        # ★ v3.4.18：快照里是"我们自己"就绝不能拿去恢复 —— 那会把
        #   「代理指向一个没人监听的端口」这个故障**固化**成用户的原状。
        _poisoned = backup is not None and snapshot_is_poisoned(backup, _self_port)
        if backup and "enabled" in backup and not _poisoned:
            enabled = int(backup.get("enabled", 0))
            server = backup.get("server")
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, enabled)
            if server:
                winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
            # ★ v3.4.10：PAC / 自动发现按快照还原
            try:
                pac = backup.get("pac")
                if pac:
                    winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, pac)
            except OSError:
                pass
            try:
                ad = backup.get("autodetect")
                if ad:
                    winreg.SetValueEx(key, "AutoDetect", 0, winreg.REG_DWORD, int(ad))
            except OSError:
                pass
            winreg.CloseKey(key)
            _broadcast_proxy_change()
            if enabled and server:
                return True, (f"已恢复到接管前状态：代理开启 {server}"
                              f"（{backup.get('saved_at', '未知时间')} 的快照）")
            return True, "已恢复到接管前状态：代理关闭"
        else:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
            if _poisoned:
                # 清掉残留的己方地址，别让用户以为是我们给他设了个代理
                try:
                    winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, "")
                except OSError:
                    pass
            winreg.CloseKey(key)
            _broadcast_proxy_change()
            if _poisoned:
                return True, ("快照里存的是本工具自己的代理地址（上一次接管没还原干净），"
                              "已兜底**关闭**系统代理 —— 关掉后网络立刻恢复。"
                              "若你平时用 Clash/VPN 走系统代理，请到该工具里重新开启")
            return True, ("无代理快照，已兜底关闭系统代理。"
                          "若你平时用 Clash/VPN 走系统代理，请到该工具里重新开启"
                          "（或设置→网络→代理→手动填写你的代理）")
    except Exception as e:
        return False, f"恢复失败: {e}（可手动：设置→网络→代理 关闭代理）"


def get_mitmproxy_certs():
    """返回 mitmproxy 证书 (pem, p12) 路径"""
    home = Path.home()
    d = home / ".mitmproxy"
    return d / "mitmproxy-ca-cert.pem", d / "mitmproxy-ca-cert.p12"


# ★ v3.4.11：自检"通过但慢"的分界。正常 100~600ms；
#   超过 3 秒说明链路已经坏到播放器必须放弃（客户实测 11294ms）。
SELFTEST_SLOW_MS = 3000


def proxy_selftest_ms(port: int, url: str = "https://mp.weixin.qq.com/",
                      timeout: float = 6.0) -> tuple:
    """同 proxy_selftest，但把耗时也返回：=(ok, 说明, 毫秒)=（v3.4.11）。

    ★ 为什么要毫秒：2026-11-16 客户日志里自检是
      「HTTP 200 / **11294ms**」—— **通过，但慢到离谱**。
      旧代码只判 ok，于是打了「代理本身没问题」，把客户送去重启微信；
      真相是代理到微信域名每条都要 11 秒，视频号播放器早就超时放弃了
      （提示「暂无法观看此视频，可尝试切换网络或检查是否配置代理」）。
      → 通过 ≠ 可用，必须把耗时摆到判断里。
    """
    try:
        import ssl
        import urllib.request

        ctx = ssl._create_unverified_context()
        proxy = f"http://127.0.0.1:{port}"
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        opener = urllib.request.build_opener(
            handler, urllib.request.HTTPSHandler(context=ctx))
        t0 = time.time()
        with opener.open(url, timeout=timeout) as r:
            code = r.status
        ms = int((time.time() - t0) * 1000)
        return True, f"HTTP {code} / {ms}ms", ms
    except Exception as e:                                # noqa: BLE001
        ms = 0
        return False, f"{type(e).__name__}: {e}", ms


def selftest_verdict(ok: bool, ms: int) -> str:
    """把自检结果归成三档：=fast= / =slow= / =fail=（纯函数，便于单测）。

    ★ slow 的定义：能通但耗时 > SELFTEST_SLOW_MS。
      这条不是"稍微慢一点"，而是**播放器已经放弃**的量级 ——
      视频号首屏请求正常 100~600ms，客户实测 11294ms。
    """
    if not ok:
        return "fail"
    return "slow" if (ms or 0) > SELFTEST_SLOW_MS else "fast"


def proxy_selftest(port: int, url: str = "https://mp.weixin.qq.com/",
                   timeout: float = 6.0) -> tuple:
    """经**本机代理**真实发一次 HTTPS 请求，判断代理链路通不通（v3.4.10）。

    返回 (ok, 说明)。ok=True 表示"代理能转发 + 能解密微信域名"。
    需要耗时请用 =proxy_selftest_ms=。

    ★ 为什么需要它：客户日志里最常见的两句话是
      「没有任何流量经过代理」和「视频号提示检查代理配置」——
      光看这两句无法区分是
        ① 代理本身坏了（端口/防火墙/杀毒拦截），还是
        ② 代理是好的、但微信没走它（PAC/组策略/微信没重启）。
      自检用同一个端口、同一个域名请求一次：
        自检失败 → ①，直接告诉客户查杀毒/防火墙；
        自检成功 → ②，直接告诉客户是微信侧没走代理。
      客服不用再猜，客户也不用反复重启微信试探。

    证书校验故意关掉：走的是自己的 mitmproxy，证书就是本工具签的。
    """
    ok, detail, _ms = proxy_selftest_ms(port, url=url, timeout=timeout)
    return ok, detail


def check_proxy_alive(port: int, timeout: float = 3.0) -> bool:
    """通过代理访问 mitm.it 验证代理是否可用"""
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    try:
        r = requests.get(
            "http://mitm.it",
            proxies={"http": f"http://127.0.0.1:{port}", "https": f"http://127.0.0.1:{port}"},
            timeout=timeout, verify=False)
        return r.status_code == 200
    except Exception:
        return False


# ---------------- 引擎共同的流式策略（v3.4.1） ----------------

# ★★★ 为什么必须设（P67，2026-11-13 客户报障）：
#   mitmproxy 的 stream_large_bodies 默认 None = **每个响应都完整缓冲**，
#   收完整个 body 才吐第一个字节。实测同一 5MB Range 请求：
#       不流式 首字节 5.94s / 10.18s ；流式 0.54s ；直连 0.34s
#   视频号 mp4 几十 MB → 播放器等不到数据，直接「无法播放」。
#
#   阈值 1m：本项目要读的 JSON/HTML 全在 1MB 以内（照常可解析可注入），
#   视频流必定超过 → 走流式，播放器能边下边播。
STREAM_LARGE_BODIES = "1m"


def apply_stream_policy(master) -> str:
    """给 mitmproxy Master 打开「大响应流式转发」。

    ⚠️ 必须在 `master.addons.add(*addons.default_addons())` **之后**调用 ——
    `stream_large_bodies` 这个选项由 proxyserver addon 注册，提前设置会抛
    「No such option」。

    ★ 抽成公共函数的原因：GUI（SniffEngine）和 CLI（run_sniff）是两套
      独立的事件循环启动代码。v3.4.1 第一版只改了 GUI 一处，exe 实测
      `--no-auto-proxy` 仍走全缓冲（首字节 6.15s）—— 又是 P65 那种
      「同一件事有两份实现」的漏改。现在两边都调这里，测试里也有
      源码级断言卡住「两处都调」。
    """
    master.options.update(stream_large_bodies=STREAM_LARGE_BODIES)
    return f"大响应（>{STREAM_LARGE_BODIES}）已改为流式转发（避免播放卡死）"
