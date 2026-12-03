#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清缓存「永远不触发」的缺陷守卫（v3.4.25，2026-12-03 真机）。

**现场**

客户 v3.4.24 播放视频，日志里：

    10:30:40 🩹 未取到标题：该页面没有可注入的 HTML（微信 4.2 原生渲染），改按播放流捕获
    10:30:40 🎬 捕获到视频（裸流兜底）: (无描述) | oid=— md5=— 赞=0
    10:32:10 ⚠️ 视频在播放，但连续 90 秒没有收到视频号页面的钩子数据

而代理里 **channels.weixin.qq.com 的 HTML 请求 0 次**，`页面注入 0 次`。
现场一条命令即可复现判定：

    wxwebcache.scan() → [{bytes: 64.5MB, age_h: 0.0, stale: False}]

**根因**

`stale` 用「缓存目录里最新文件的 mtime」判「是否陈旧」。但 Chromium **命中
缓存时会回写索引/元数据** —— 一个天天被读的 64MB 缓存，age 永远是 0，
永远不 stale，v3.4.13 起的自动清理**一次都没真正跑起来过**。
于是页面永远从磁盘读、永远不给代理机会注入钩子，只能裸流兜底
（没有标题、没有 decode_key）。

**修法**

保留 mtime 判据（能捞到「彻底没用过的老缓存」），另加**症状兜底**：
连续 90 秒「有播放 + 无钩子」→ `_purge_wx_cache_async(force=True)`，
无视 stale 直接清一次（有 .bak 备份、可回滚），每轮嗅探最多一次。

**跑法**：python tests/verify_v3425_cache_force_purge.py
"""
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sphdl import wxwebcache as W                                  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"  {'[PASS]' if cond else '[FAIL]'} {name}" + (f"  {detail}" if detail else ""))


def make_profile(root: Path, mb: int = 6) -> Path:
    """造一个「刚被写过、体积够大」的 webview profile（复现死结）。"""
    prof = root / "webview_test"
    (prof / "Cache").mkdir(parents=True)
    (prof / "Code Cache").mkdir(parents=True)
    (prof / "Local Storage").mkdir(parents=True)          # 登录态，绝不能动
    chunk = b"x" * (1024 * 1024)
    for i in range(mb):
        (prof / "Cache" / f"data_{i}").write_bytes(chunk[: 256 * 1024])
        (prof / "Code Cache" / f"js_{i}").write_bytes(chunk[: 256 * 1024])
    # 全部刷成「刚刚写过」—— 模拟 Chromium 每次命中都刷新 mtime
    now = time.time()
    for f in prof.rglob("*"):
        if f.is_file():
            os.utime(f, (now, now))
    (prof / "Local Storage" / "login.db").write_text("keep-me", encoding="utf-8")
    return prof


def main():
    tmp = Path(tempfile.mkdtemp(prefix="sphdl_cache_"))
    try:
        prof = make_profile(tmp, mb=12)   # 12 个 256KB ≈ 6MB，过 5MB 门槛
        print("\nA 复现死结：天天被读的缓存永远不 stale")
        items = W.scan(root=tmp)
        it = items[0] if items else {}
        mb = it.get("bytes", 0) / 1048576
        check("A1 缓存体积过门槛（≥5MB）", mb >= 5, f"{mb:.1f}MB")
        check("A2 age≈0（刚被写过）", it.get("age_h", -1) == 0.0, str(it.get("age_h")))
        check("A3 ★ stale=False —— 这就是死结：自动清理永远不会触发",
              it.get("stale") is False, str(it.get("stale")))

        print("\nB 默认清理：跳过它（旧行为，证明缺陷真实存在）")
        res = W.purge(items, kill=False)
        check("B1 purge(stale) 什么都不做", res["purged"] == [], str(res["purged"]))
        check("B2 缓存目录原样还在", (prof / "Cache").is_dir())

        print("\nC force 清理：无视 stale，直接清")
        res = W.purge(items, kill=False, force=True)
        check("C1 真的清掉了", res["purged"] == ["webview_test"], str(res["purged"]))
        check("C2 Cache 已改名 .bak-（可回滚）",
              not (prof / "Cache").is_dir()
              and any(p.name.startswith("Cache.bak-") for p in prof.iterdir()))
        check("C3 Code Cache 也清了",
              not (prof / "Code Cache").is_dir()
              and any(p.name.startswith("Code Cache.bak-") for p in prof.iterdir()))
        check("C4 ★ 登录态目录没被碰（Local Storage 仍在且有内容）",
              (prof / "Local Storage" / "login.db").read_text(encoding="utf-8") == "keep-me")
        check("C5 kill=False 时不杀微信进程", res["killed"] == 0, str(res["killed"]))
        check("C6 清理后可回滚：备份目录里有原文件",
              any((p / "data_0").exists() for p in prof.iterdir()
                  if p.name.startswith("Cache.bak-")))

        print("\nD 源码：GUI 接上了「症状兜底」")
        gs = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
        # 切片到「下一个同级 def」为止（不能按 _diagnose_no_traffic 切 —— 它定义在
        # 看门狗之前，切出来会是空串，D1/D2 会假红）。
        _part = gs.split("def _hook_watchdog", 1)[-1]
        _wd = re.split(r"\n    def ", _part, maxsplit=1)[0]
        check("D1 90 秒无钩子时按症状强制清缓存",
              "_purge_wx_cache_async(force=True)" in _wd)
        check("D2 用 _cache_force_purged 做一次性闸门（不反复动文件）",
              "_cache_force_purged" in _wd and "getattr(self, \"_cache_force_purged\"" in _wd)
        check("D3 每轮嗅探重置闸门（下一轮还能救）",
              gs.count("_cache_force_purged = False") >= 1)
        check("D4 清理方法接受 force 且把 force 透给 purge",
              "def _purge_wx_cache_async(self, force: bool = False)" in gs
              and "wxwebcache.purge(stale, kill=True, force=force)" in gs)
        check("D5 force 文案告诉客户重新打开视频号",
              "重新点开" in gs and "「视频号」" in gs)
        check("D6 force 模式不再用 stale 过滤",
              "stale = items if force else" in gs)

        print("\nE 安全边界没被放宽")
        ws = (ROOT / "sphdl" / "wxwebcache.py").read_text(encoding="utf-8")
        check("E1 仍然只清 Cache / Code Cache 两个目录",
              re.search(r'CACHE_DIRS\s*=\s*\("Cache",\s*"Code Cache"\)', ws) is not None)
        check("E2 仍然只重命名、不删除（shutil.rmtree 只用于裁旧备份）",
              "src.rename(dst)" in ws)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    bad = [r for r in results if not r[1]]
    print(f"\nRESULT: {'ALL PASS' if not bad else 'FAIL'} "
          f"({len(results) - len(bad)}/{len(results)})")
    for n, _, d in bad:
        print(f"  ✗ {n}  {d}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
