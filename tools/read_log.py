#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定位并查看「真正在写的那份日志」（v3.4.15）。

为什么需要它：
  P81/P82 复盘时踩了两个坑 ——
    ① 仓库里的 `sphdl/logs/sphdl.log` 收的是**开发/测试**的日志；
       冻结包写在 **exe 旁**的 `logs/sphdl.log`，两者内容完全不同。
    ② 一度以为「运行中程序在报 finder.video.qq.com 连不上」，
       实际那几行是测试造的假故障（v3.4.15 已隔离）。

  这个脚本把所有候选日志列出来（按最近写入排序）、挑最新那份、标注它属于谁，
  再看尾部。客服/排障时先跑它，可以避免"读错文件"这类纯误会。

用法（在 sphdl/ 下）：
    python tools/read_log.py                 # 列表 + 最近 40 行
    python tools/read_log.py -n 200          # 最近 200 行
    python tools/read_log.py -g 抓不到        # 只看含关键词的行
    python tools/read_log.py --all           # 列出全部候选（不 tail）
    python tools/read_log.py --selftest      # 自检（候选发现逻辑）
"""
import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_NAME = "多平台视频下载器"


def candidates():
    """返回 [(path, 说明)] —— 覆盖开发目录、各冻结版本、用户数据目录。"""
    out = []
    dev = ROOT / "logs" / "sphdl.log"
    out.append((dev, "开发/测试（仓库目录）"))
    dist = ROOT / "dist"
    if dist.is_dir():
        for d in sorted(dist.glob(f"v*/{APP_NAME}/logs/sphdl.log")):
            ver = d.parts[-4]
            out.append((d, f"冻结包 {ver}（exe 旁）"))
    # 用户数据目录（客户机器上配置/日志可能落在 %APPDATA% 下）
    try:
        ap = Path.home() / "AppData" / "Local"
        for d in ap.glob(f"{APP_NAME}/logs/sphdl.log"):
            out.append((d, "用户数据目录"))
    except Exception:
        pass
    return out


def stat(p: Path):
    try:
        st = p.stat()
        return st.st_size, st.st_mtime
    except OSError:
        return None


def selftest():
    cs = candidates()
    assert cs, "至少应能列出开发目录候选"
    for p, _why in cs:
        assert isinstance(p, Path)
    print(f"自检通过：发现 {len(cs)} 个候选日志位置")
    for p, why in cs:
        st = stat(p)
        print(f"  {why:24s} {'存在' if st else '不存在'}  {p}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", "--lines", type=int, default=40)
    ap.add_argument("-g", "--grep", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()

    if a.selftest:
        return selftest()

    rows = []
    for p, why in candidates():
        st = stat(p)
        if st:
            rows.append((st[1], st[0], p, why))
    rows.sort(reverse=True)

    print("== 候选日志（按最近写入排序）==")
    for mt, size, p, why in rows:
        ts = time.strftime("%m-%d %H:%M:%S", time.localtime(mt))
        print(f"  {ts}  {size/1024:8.1f} KB  {why:24s} {p}")
    miss = [p for p, _ in candidates() if not stat(p)]
    for p in miss:
        print(f"  {'—':19s}  {'—':>11s}  （不存在）              {p}")

    if a.all or not rows:
        return 0

    mt, size, path, why = rows[0]
    age = time.time() - mt
    print(f"\n== 正在看：{path}（{why}）==")
    print(f"   最近写入：{time.strftime('%H:%M:%S', time.localtime(mt))}"
          f"（{age/60:.1f} 分钟前）")
    if age > 300:
        print("   ⚠ 超过 5 分钟没写入：程序可能没在跑，或它写的是另一个文件")
    try:
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:                                    # noqa: BLE001
        print(f"   读取失败：{type(e).__name__}: {e}")
        return 1
    lines = text
    if a.grep:
        lines = [ln for ln in lines if a.grep in ln]
        print(f"   匹配「{a.grep}」的行：{len(lines)} 条")
    for ln in lines[-a.lines:]:
        print("   " + ln)
    return 0


if __name__ == "__main__":
    sys.exit(main())
