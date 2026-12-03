"""微信 4.x 视频号页面缓存清理（v3.4.13）。

★ 为什么需要这个模块（2026-11-23 实测结论，不是推测）

微信 4.2 的视频号窗口是内置的 Chromium（radium）webview，页面 HTML/JS 会被写进

    %APPDATA%\\Tencent\\xwechat\\radium\\web\\profiles\\webview_<hash>\\Cache

**页面一旦缓存，重开窗口、甚至重启微信都会直接从磁盘取，不发任何网络请求。**
代理侧因此看不到任何 `channels.weixin.qq.com` 请求 → bridge 钩子没有任何地方可注入 →
表现就是客户日志里那句「有播放 / 有视频流 / 但页面注入 0 次、捕获 0 个」。

实测证据（2026-11-23，微信 4.2.0.13）：
  · `Cache/Cache_Data` 155.7MB / 223 个文件，**最后写入 10-30 15:16**；
    而 11-23 21:53 视频号确实在播（finder_videoCache_* 同步更新、History 也更新）
  · 代理日志里 `channels.weixin.qq.com` **0 次**、`res.wx.qq.com` **0 次**
  · 同一 URL 直连带 ETag 得 304，经本工具代理得 200 + 注入成功（见 tests/verify_v3412_bridge_cache.py）
  → 结论：请求根本没发出来（不是发了被 304 挡住）。v3.4.12 的剥条件头只能救
    「还在发条件请求」的机器，救不了「完全不发请求」的机器。

★ 为什么清理一次就够（根治而非缓解）

  清掉缓存 → 微信下次加载页面必须走网络 → v3.4.12 起我们在响应上写了
  `Cache-Control: no-store` 且删掉 `ETag`/`Last-Modified` → webview **不再缓存这一页** →
  以后每次打开都走网络、每次都能注入。即「清一次 + no-store」= 永久修复。

★ 安全边界（重要）

  · 只重命名 `Cache` 与 `Code Cache` 两个目录（改成 `.bak-<时间戳>`，**可回滚、不删数据**）
  · **绝不碰** `Local Storage` / `IndexedDB` / `Network` / `Service Worker` ——
    那些存着登录态与页面状态，动了会让客户重新扫码
  · 微信占用文件时重命名会失败 → 先 `taskkill /IM WeChatAppEx.exe /F`
    （只杀渲染进程，不杀主进程 Weixin.exe，聊天记录与登录态不受影响），
    失败则静默跳过，下次启动再试
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

# 只清这两个（HTML/JS 缓存），其余目录一律不碰
CACHE_DIRS = ("Cache", "Code Cache")

# 判定「有旧缓存」的门槛：缓存体积够大且很久没写入
STALE_MIN_BYTES = 5 * 1024 * 1024
STALE_MIN_AGE_SEC = 6 * 3600

# 保留几份备份（超过就删最旧的），避免客户磁盘被 .bak 越堆越大
KEEP_BAK = 1


def _appdata() -> Path:
    la = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA") or ""
    return Path(la) if la else Path.home() / "AppData" / "Roaming"


def profiles_root() -> Path:
    """微信 4.x 的 webview profile 根目录（不存在则返回一个不存在的路径）。"""
    return _appdata() / "Tencent" / "xwechat" / "radium" / "web" / "profiles"


def find_profiles(root=None) -> list:
    """所有 webview profile 目录（webview_<hash>）。root 仅供测试注入。"""
    root = Path(root) if root is not None else profiles_root()
    try:
        if not root.is_dir():
            return []
        return sorted(p for p in root.iterdir()
                      if p.is_dir() and p.name.startswith("webview"))
    except Exception:                                    # noqa: BLE001
        return []


def _dir_stats(d: Path) -> tuple:
    """(总字节, 最新文件 mtime)。目录不存在返回 (0, 0)。"""
    total, newest = 0, 0.0
    try:
        for f in d.rglob("*"):
            if not f.is_file():
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            total += st.st_size
            if st.st_mtime > newest:
                newest = st.st_mtime
    except Exception:                                    # noqa: BLE001
        pass
    return total, newest


def scan(root=None) -> list:
    """扫描各 profile 的缓存状态（root 仅供测试注入）。

    返回 [{profile, path, bytes, newest, age_h, stale}]，供日志/UI 使用。
    """
    out = []
    now = time.time()
    for p in find_profiles(root):
        total, newest = 0, 0.0
        for name in CACHE_DIRS:
            b, m = _dir_stats(p / name)
            total += b
            newest = max(newest, m)
        age = (now - newest) if newest else 0.0
        # ★ v3.4.25（2026-12-03 真机）：**只看 mtime 判不出「缓存正在被使用」**。
        #   Chromium 命中缓存时会回写索引/元数据，于是 Cache 目录的 mtime
        #   每个会话都在刷新 —— 一个 64MB、天天被读的缓存，age 永远是 0，
        #   永远不 stale，清理永远不触发，页面永远走缓存，钩子永远挂不上。
        #   实测：2026-12-03 客户机器 age=0.0 / stale=False，而当天日志里
        #   channels.weixin.qq.com 的 HTML 请求 0 次、只有裸流兜底。
        #   所以这里保留 mtime 判据（能捞到"彻底没用过"的老缓存），
        #   另外由调用方按**症状**兜底：连续 90 秒有播放却没钩子 → force=True。
        stale = (total >= STALE_MIN_BYTES
                 and (newest == 0.0 or age >= STALE_MIN_AGE_SEC))
        out.append({
            "profile": p.name,
            "path": str(p),
            "bytes": total,
            "newest": newest,
            "age_h": round(age / 3600, 1) if newest else -1,
            "stale": stale,
        })
    return out


def _kill_renderer() -> int:
    """杀掉视频号渲染进程（释放文件占用）。返回杀掉的进程数（尽力而为）。"""
    killed = 0
    for exe in ("WeChatAppEx.exe",):
        try:
            r = subprocess.run(["taskkill", "/IM", exe, "/F"],
                               capture_output=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0:
                killed += 1
        except Exception:                                # noqa: BLE001
            pass
    if killed:
        time.sleep(1.5)          # 给 Windows 释放文件句柄的时间
    return killed


def _prune_bak(profile: Path):
    """同类缓存只保留最新 KEEP_BAK 份 .bak，避免越堆越大。

    ★ 必须**按目录类型分组**再裁剪：Cache 与 Code Cache 的名字不同，
      混在一起按名排序时 "Cache.bak-*" 永远排在 "Code Cache.bak-*" 前面，
      只留 1 份就会把 Cache 的备份删掉（v3.4.13 自测 B4 抓到的）。
    """
    try:
        groups = {}
        for p in profile.iterdir():
            if p.is_dir() and ".bak-" in p.name:
                groups.setdefault(p.name.split(".bak-")[0], []).append(p)
        for _kind, paths in groups.items():
            paths.sort(key=lambda p: p.name)
            for old in (paths[:-KEEP_BAK] if len(paths) > KEEP_BAK else []):
                shutil.rmtree(old, ignore_errors=True)
    except Exception:                                    # noqa: BLE001
        pass


def purge(profiles=None, kill: bool = True, force: bool = False) -> dict:
    """把指定（默认=所有 stale 的）profile 的 Cache 目录改名备份。

    force=True 时**无视 stale 判定**，把传进来的全清 —— 给「页面一直读缓存、
    一个请求都不发」那种死结用（见 scan() 的注释）。

    返回 {"purged": [profile...], "failed": [(profile, reason)...],
          "killed": n, "freed_mb": x}
    """
    targets = [p for p in (profiles if profiles is not None else scan())
               if force or (p.get("stale") if isinstance(p, dict) else True)]
    res = {"purged": [], "failed": [], "killed": 0, "freed_mb": 0.0}
    if not targets:
        return res

    if kill:
        res["killed"] = _kill_renderer()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    for item in targets:
        prof = Path(item["path"]) if isinstance(item, dict) else Path(item)
        moved_any = False
        for name in CACHE_DIRS:
            src = prof / name
            if not src.is_dir():
                continue
            dst = prof / f"{name}.bak-{stamp}"
            try:
                if dst.exists():
                    shutil.rmtree(dst, ignore_errors=True)
                src.rename(dst)
                moved_any = True
            except Exception as e:                       # noqa: BLE001
                res["failed"].append((f"{prof.name}/{name}",
                                      f"{type(e).__name__}: {e}"))
        if moved_any:
            res["purged"].append(prof.name)
            res["freed_mb"] = round(
                res["freed_mb"] + (item.get("bytes", 0) / 1048576
                                   if isinstance(item, dict) else 0), 1)
            _prune_bak(prof)
    return res


def auto_purge_if_stale() -> dict:
    """启动嗅探时调用：只在检测到「旧缓存」时清理，否则什么都不做。

    返回 res（含 scanned 数量），供 GUI 打日志。
    """
    try:
        items = scan()
    except Exception as e:                               # noqa: BLE001
        return {"purged": [], "failed": [("scan", str(e))], "killed": 0,
                "freed_mb": 0.0, "scanned": 0}
    stale = [it for it in items if it["stale"]]
    res = purge(stale) if stale else {"purged": [], "failed": [],
                                      "killed": 0, "freed_mb": 0.0}
    res["scanned"] = len(items)
    res["stale"] = len(stale)
    return res
