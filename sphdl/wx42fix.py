"""微信 4.2「视频号走 liteapp 本地渲染」开关（v3.4.18）。

═══════════════════════════════════════════════════════════════════
为什么需要这个模块（2026-11-24 真机取证，微信 4.2.0.13）
═══════════════════════════════════════════════════════════════════

微信 4.2 起，视频号被改成 **liteapp（半屏小程序容器）本地渲染**：
界面 zip 包从 mmwxalite.wxqcloud.qq.com 下发、解压到本地后由容器渲染，
`channels.weixin.qq.com` 只剩接口调用与 report-perf 上报，**不再返回
页面 HTML**。于是本工具赖以工作的那一步（改写 HTML、注入 bridge 钩子）
连挂载点都不存在了 —— 表现就是「视频能播、视频流也在走代理，
但页面注入 0 次、捕获 0 个」。

微信自己留了一个总开关在 liteapp 引擎配置里：

    %APPDATA%\\Tencent\\xwechat\\radium\\users\\<hash>\\xworker\\
        liteapp\\local\\packages\\<pkg>\\engineConfig\\<ver>\\dist\\engineConfig.json

    { "featureSwitch": { "handleFinder": true,  ← 视频号交给 liteapp 渲染
                         "handleFinderLive": false } }

把 `handleFinder` 改成 `false`，视频号**回落成网页渲染**（`/web/pages/feed`、
`/web/pages/home`），本工具原有的注入链路立即恢复：钩子注入 → 捕获
object_desc（含 decode_key）→ 下载 → Isaac64 解密 → 可播放 MP4。

═══════════════════════════════════════════════════════════════════
实测证据（同一台机器，4.2.0.13，改前/改后）
═══════════════════════════════════════════════════════════════════

  改前：channels.weixin.qq.com 的 HTML 请求 0 次，只有 finder.video.qq.com
        的 stodownload 分片；下载回来 offset 131072 处仍是密文，解不了。
  改后：GET /web/pages/feed?...   200 text/html → 🌉 bridge 钩子已注入 #1
        🎬 捕获到视频（bridge钩子）: #美国医疗 … | 下载并解密完成
        GET /web/pages/home?...     200 text/html → 🌉 bridge 钩子已注入 #2
        连续 29 个文件全部 ffprobe 通过（h264+aac，1080x1920）。

═══════════════════════════════════════════════════════════════════
安全约定（改动别人的配置文件，必须守）
═══════════════════════════════════════════════════════════════════

· 只改 `featureSwitch.handleFinder` 这一个布尔值，其余字节原样保留
  （按字节读写，不做 json 重新序列化 —— 避免把微信的格式/顺序翻掉）。
· 改之前先备份成 `engineConfig.json.sphdl-bak`；已有备份就不覆盖
  （保留「最初的原件」，回滚永远回到用户原状，而不是回到上一次改写）。
· 回滚 = 用备份覆盖回去，再把备份删掉。
· 微信正在运行也能改（该文件只在启动时读），但**改完必须重启微信**
  才生效 —— 调用方要提示。
· 找不到文件 / 没有该字段 → 明确回报「不适用」，绝不猜、不乱写。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

BACKUP_SUFFIX = ".sphdl-bak"
_KEY_RE = re.compile(rb'"handleFinder"\s*:\s*(true|false)')

# 兜底递归扫描的预算（精确 glob 命中时完全用不到）：见 find_configs()
_SCAN_BUDGET_S = 2.0
_SCAN_MAX_DEPTH = 8


# ───────────────────────────── 定位 ─────────────────────────────

def wechat_data_roots() -> list[Path]:
    """微信 4.x 数据根目录候选（xwechat）。

    4.x 的数据根在 `%APPDATA%\\Tencent\\xwechat`（老 3.x 是
    `Documents\\WeChat Files`，那条路没有这个开关，不处理）。
    """
    out: list[Path] = []
    for env in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        p = Path(base) / "Tencent" / "xwechat"
        if p.is_dir() and p not in out:
            out.append(p)
    return out


def find_configs() -> list[Path]:
    """找出所有 engineConfig.json，最近的排前面。

    先用精确路径模式（快），找不到再退一步做有界递归（微信改过目录结构
    时不至于完全失效）。只收含 `featureSwitch` 的文件。
    """
    roots = wechat_data_roots()
    cands: list[Path] = []
    for root in roots:
        pats = (
            "radium/users/*/xworker/liteapp/local/packages/*/engineConfig/*/dist/engineConfig.json",
            "radium/users/*/xworker/liteapp/*/packages/*/engineConfig/*/dist/engineConfig.json",
            "radium/users/*/xworker/liteapp/local/packages/*/*/engineConfig.json",
        )
        for pat in pats:
            try:
                cands.extend(p for p in root.glob(pat) if p.is_file())
            except OSError:
                continue
    if not cands:
        # ★ 兜底递归必须有时限：`**` 会真去遍历整棵 xwechat（老用户能到几十万
        #   个文件），而这段代码跑在 Tk 主线程里（点按钮时调用），扫几秒就是
        #   界面假死。这里改成 os.walk + 时间预算 + 深度预算，三个都封顶。
        deadline = time.monotonic() + _SCAN_BUDGET_S
        for root in roots:
            try:
                for dirpath, dirnames, filenames in os.walk(root):
                    if time.monotonic() > deadline or len(cands) > 60:
                        break
                    _depth = dirpath[len(str(root)):].count(os.sep)
                    if _depth >= _SCAN_MAX_DEPTH:
                        dirnames[:] = []          # 不再往下走
                        continue
                    if "engineConfig.json" in filenames:
                        cands.append(Path(dirpath) / "engineConfig.json")
                        if len(cands) > 60:
                            break
            except OSError:
                continue

    seen: set[str] = set()
    uniq: list[Path] = []
    for p in cands:
        k = str(p).lower()
        if k in seen:
            continue
        seen.add(k)
        uniq.append(p)

    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    uniq.sort(key=_mtime, reverse=True)
    return uniq


def read_flag(path: Path) -> bool | None:
    """读出 handleFinder；文件坏 / 没这个字段 → None。"""
    try:
        data = json.loads(path.read_bytes().decode("utf-8", "replace"))
    except Exception:                                # noqa: BLE001
        return None
    fs = data.get("featureSwitch")
    if not isinstance(fs, dict) or "handleFinder" not in fs:
        return None
    return bool(fs.get("handleFinder"))


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + BACKUP_SUFFIX)


# ───────────────────────────── 状态 ─────────────────────────────

def status() -> dict:
    """给 GUI / CLI 用的总览。

    返回::

        {"applies": True,            # 这台机器上存在该开关（微信 4.x）
         "needed": True,             # 需要改（有文件是 true）
         "liteapp": True,            # 当前是 liteapp 渲染（就会抓不到）
         "mode": "liteapp",          # 三态：unsupported / web / liteapp
         "configs": [ {path, flag, backup, mtime} ... ],
         "note": "..."}              # 给人看的一句话

    `mode` 是给界面用的（v3.4.21）：一个字段说清「这台机器处在哪种情况」，
    免得界面对 `applies` / `liteapp` 两个布尔自行组合出错误结论。

    | mode | 含义 | 要不要改配置 |
    |---|---|---|
    | `unsupported` | 找不到 4.x 开关：旧版微信（3.x/4.0/4.1）或微信装在别处；视频号走网页渲染 | **不用**，原生链路直接抓 |
    | `web` | 4.2 但已是网页渲染（handleFinder=false） | 已就绪 |
    | `liteapp` | 4.2 且小程序渲染（handleFinder=true） | 需要（先试自动注入，不行再关开关） |
    """
    configs = find_configs()
    items = []
    for p in configs:
        flag = read_flag(p)
        if flag is None:              # 没有该字段的配置与我们无关
            continue
        bak = backup_path(p)
        items.append({
            "path": str(p),
            "flag": flag,
            "backup": str(bak) if bak.is_file() else "",
            "mtime": _safe_mtime(p),
        })
    applies = bool(items)
    liteapp = any(it["flag"] for it in items)
    if not applies:
        mode = "unsupported"
        note = ("没找到微信 4.x 的视频号渲染开关："
                "这台机器不是 4.2（旧版微信视频号走网页渲染，本工具直接支持，"
                "不需要任何处理），或微信装在别处。")
    elif liteapp:
        mode = "liteapp"
        note = (f"视频号当前由 liteapp 本地渲染（{len(items)} 处配置 "
                f"handleFinder=true）—— 页面不走网络，抓不到解码钥匙。")
    else:
        mode = "web"
        note = ("视频号已是网页渲染（handleFinder=false）—— "
                "重启微信后重新打开视频号即可正常抓取。")
    return {
        "applies": applies,
        "needed": liteapp,
        "liteapp": liteapp,
        "mode": mode,
        "configs": items,
        "note": note,
    }


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


# ───────────────────────────── 改写 ─────────────────────────────

def _write_flag(path: Path, value: bool, *, backup: bool = True) -> dict:
    """按字节把 handleFinder 改成 value，其他内容一个字节都不动。

    返回 {"ok": bool, "changed": bool, "backup": str, "error": str}
    """
    out = {"ok": False, "changed": False, "backup": "", "error": ""}
    try:
        raw = path.read_bytes()
    except OSError as e:
        out["error"] = f"读不到文件：{e}"
        return out

    m = _KEY_RE.search(raw)
    if not m:
        out["error"] = "文件里没有 featureSwitch.handleFinder 字段（微信版本不同？）"
        return out

    cur = (m.group(1) == b"true")
    if cur == value:
        out.update(ok=True, changed=False)
        if backup_path(path).is_file():
            out["backup"] = str(backup_path(path))
        return out

    if backup:
        bak = backup_path(path)
        if not bak.is_file():               # 已有备份就保留最初的原件
            try:
                shutil.copy2(path, bak)
            except OSError as e:
                out["error"] = f"备份失败，已放弃改写：{e}"
                return out
        out["backup"] = str(bak)

    token = b"true" if value else b"false"
    new_raw = raw[:m.start(1)] + token + raw[m.end(1):]
    try:
        path.write_bytes(new_raw)           # 就地写，保持原文件属性
    except OSError as e:
        out["error"] = f"写不进去（微信正在占用？先完全退出微信再试）：{e}"
        return out

    out.update(ok=True, changed=True)
    return out


def apply_fix() -> dict:
    """把所有 handleFinder=true 的配置改成 false（带备份）。

    返回 {"changed": [...], "already": [...], "errors": [...], "backups": [...]}
    """
    res = {"changed": [], "already": [], "errors": [], "backups": []}
    st = status()
    if not st["applies"]:
        res["errors"].append(st["note"])
        return res
    for it in st["configs"]:
        p = Path(it["path"])
        r = _write_flag(p, False)
        if not r["ok"]:
            res["errors"].append(f"{p}: {r['error']}")
            continue
        if r["backup"]:
            res["backups"].append(r["backup"])
        (res["changed"] if r["changed"] else res["already"]).append(str(p))
    return res


def revert_fix() -> dict:
    """用备份把配置还原回用户原状，并删掉备份。"""
    res = {"reverted": [], "skipped": [], "errors": []}
    st = status()
    if not st["applies"]:
        res["errors"].append(st["note"])
        return res
    for it in st["configs"]:
        p = Path(it["path"])
        bak = backup_path(p)
        if not bak.is_file():
            res["skipped"].append(str(p))
            continue
        try:
            shutil.copy2(bak, p)
        except OSError as e:
            res["errors"].append(f"{p}: 还原失败（微信正在占用？）：{e}")
            continue
        try:
            bak.unlink()
        except OSError:
            pass
        res["reverted"].append(str(p))
    return res


# ───────────────────────────── 进程 ─────────────────────────────

def wechat_running() -> bool:
    """微信是否在运行（用于提示「改完要重启微信」）。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for name in ("Weixin.exe", "WeChat.exe"):
        try:
            # ★ 不能用 text=True：中文 Windows 的 tasklist 输出是 GBK，
            #   按 UTF-8 解码会在读线程里抛 UnicodeDecodeError（静默变 False）。
            r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}"],
                              capture_output=True, timeout=8,
                              creationflags=flags)
            out = (r.stdout or b"").decode("gbk", "replace").lower()
            if name.lower() in out:
                return True
        except Exception:                            # noqa: BLE001
            continue
    return False


def summary_line() -> str:
    """一行状态摘要（启动时打进日志，避免客户一脸问号）。"""
    st = status()
    if not st["applies"]:
        return ""
    if st["liteapp"]:
        # ★ v3.4.24：界面上的「4.2 兼容」按钮已下线，这句话不能再指向它。
        return ("🩺 检测到微信 4.2 的「视频号 liteapp 渲染」仍开着（"
                f"{len(st['configs'])} 处配置 handleFinder=true）—— "
                "这种模式下视频号页面不走网络、取不到解码钥匙；"
                "本工具会自动挂 LiteApp 钩子绕过它，你不用改微信任何设置。")
    return ""


# ───────────────────────────── 自检 ─────────────────────────────

def selftest() -> list[tuple[str, bool, str]]:
    """离线自检：用临时目录伪造一份 engineConfig.json，验证
    读 / 改 / 备份 / 幂等 / 回滚 五件事，不碰真实微信数据。"""
    import tempfile

    out: list[tuple[str, bool, str]] = []
    sample = (
        '{\n'
        '  "featureSwitch": {\n'
        '    "handleFinder": true,\n'
        '    "handleFinderLive": false\n'
        '  },\n'
        '  "msgAppIdWhiteList": [{"appId": "wxalite851bf49c303e15d4a6141018f8696aea"}]\n'
        '}\n'
    )
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "engineConfig.json"
        p.write_bytes(sample.encode("utf-8"))

        out.append(("读 true", read_flag(p) is True, str(read_flag(p))))

        r = _write_flag(p, False)
        out.append(("改写成 false", r["ok"] and r["changed"], r["error"]))
        out.append(("改写后读回", read_flag(p) is False, str(read_flag(p))))
        out.append(("备份已生成",
                    bool(r["backup"]) and Path(r["backup"]).is_file(),
                    r["backup"]))
        expect = sample.replace('"handleFinder": true', '"handleFinder": false')
        out.append(("其余字节一个未动",
                    p.read_bytes() == expect.encode("utf-8"),
                    f"{len(p.read_bytes())}B"))
        out.append(("白名单字段保留",
                    "wxalite851bf49c303e15d4a6141018f8696aea"
                    in p.read_text(encoding="utf-8"), ""))

        r2 = _write_flag(p, False)
        out.append(("幂等（重复改不再动）",
                    r2["ok"] and not r2["changed"], ""))

        # 回滚
        shutil.copy2(Path(r["backup"]), p)
        out.append(("回滚恢复 true", read_flag(p) is True, ""))

        # 没有该字段的文件：必须明确拒绝，不能乱写
        p2 = Path(td) / "other.json"
        p2.write_bytes(b'{"featureSwitch": {"handleFinderLive": false}}')
        r3 = _write_flag(p2, False)
        out.append(("无该字段时拒绝改写",
                    (not r3["ok"]) and "没有" in r3["error"], r3["error"][:40]))
        out.append(("无该字段文件未被改动",
                    p2.read_bytes() == b'{"featureSwitch": {"handleFinderLive": false}}',
                    ""))

    # 真实机器上「不适用」也要能正常回答，不能抛异常
    try:
        st = status()
        out.append(("status() 可调用",
                    isinstance(st, dict) and "applies" in st,
                    st.get("note", "")[:40]))
        out.append(("summary_line() 可调用",
                    isinstance(summary_line(), str), ""))
    except Exception as e:                           # noqa: BLE001
        out.append(("status() 可调用", False, f"{type(e).__name__}: {e}"))

    return out


__all__ = [
    "BACKUP_SUFFIX",
    "wechat_data_roots",
    "find_configs",
    "read_flag",
    "backup_path",
    "status",
    "apply_fix",
    "revert_fix",
    "wechat_running",
    "summary_line",
    "selftest",
]
