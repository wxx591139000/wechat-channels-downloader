#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""使用说明「客户视角纯净度」验证。

背景（2026-11-14 客户要求）：使用说明.txt 是给**最终用户**看的，
开发历史（v2.0.9 起… / v2.0.18 已修复…）、内部实现（product 位、
tier、码型）、商务口径（"档位由发布方管控，界面不能自配"）
都不该出现在里面。

更糟的是旧 release.py 会**全文**把 vX.Y.Z 替换成当前版本，
于是「旧版（v2.0.17 及以前）有缺陷…v2.0.18 已修复」被打包成
「旧版（v3.4.7 及以前）有缺陷…v3.4.7 已修复」——自相矛盾句发到客户手里。

本脚本同时校验「文档所述 = 代码实际行为」，防止文档再次漂移。

跑法（在 sphdl/ 下）：python tests/verify_usage_clean.py
"""
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


USAGE = ROOT / "usage_instructions_v20.txt"
text = USAGE.read_text(encoding="utf-8")
lines = text.splitlines()
TITLE_IDX = next((i for i, l in enumerate(lines) if l.startswith("微信视频号下载器")), 0)
TITLE = lines[TITLE_IDX]
gui = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8", errors="replace")
cfg = (ROOT / "sphdl" / "config.py").read_text(encoding="utf-8", errors="replace")

import release  # noqa: E402

# ---------- 1. 无开发历史 / 内部内容 ----------
print("=" * 74)
print("U 纯净度（使用说明只写用户用得上的）")
print("=" * 74)
check("U1 标题行保留版本号占位", re.match(r"^微信视频号下载器 v\d+\.\d+\.\d+ · 使用说明$",
                                    TITLE) is not None, TITLE)
bad = release.lint_usage_doc(text)
check("U2 全文无非用户内容（lint 0 命中）", not bad,
      f"{len(bad)} 处" if bad else "")
if bad:
    for _ln, _why, _txt in bad[:8]:
        print(f"        L{_ln} [{_why}] {_txt[:64]}")

body = "\n".join(lines[:TITLE_IDX] + lines[TITLE_IDX + 1:])
check("U3 正文无任何具体版本号", re.search(r"v\d+\.\d+\.\d+", body) is None)
for term, why in [("新增", "版本演进"), ("已修复", "版本演进"), ("及以前", "版本演进"),
                  ("mitmproxy", "内部技术"), ("gzip", "内部技术"),
                  ("_lic_key", "内部标识"), ("PRODUCT_", "内部标识"),
                  ("码型", "内部术语"), ("单字节", "内部术语"),
                  ("界面不能自配", "内部口径"), ("发布方授权管控", "内部口径")]:
    check(f"U4 不含「{term}」（{why}）", term not in text)

# ---------- 2. 与代码实际行为一致 ----------
print("\n" + "=" * 74)
print("A 口径一致（文档写的 = 代码干的）")
print("=" * 74)
# 未授权：可捕获不能下载（gui._require_license_for_download）
check("A1 代码存在未授权下载门禁",
      "def _require_license_for_download" in gui)
check("A2 文档写明未授权不能下载", "不能：下载视频文件" in text)
check("A3 文档不再谎称「没授权默认 500 条可用」",
      "默认就是轻量" not in text and "没授权能用" not in text)
check("A4 代码默认档位 DEFAULT_MAX_RECORDS = 0（未授权=无容量）",
      re.search(r"^DEFAULT_MAX_RECORDS = 0", cfg, re.M) is not None)
check("A5 代码「下载图片」默认关闭", "self.download_images = False" in gui)
_img_sec = text[text.find("【🖼 下载图片】"):text.find("【🎯 自然捕获】")]
check("A6 文档「下载图片」也写默认不勾",
      "不勾（默认）" in _img_sec, _img_sec.strip().splitlines()[0][:40])
check("A7 文档给了未授权试用上限（与 UNLICENSED_CAPTURE_LIMIT 一致）",
      "500 条" in text and re.search(r"^UNLICENSED_CAPTURE_LIMIT = 500", cfg, re.M) is not None)

# ---------- 3. 用户必须能查到的信息还在 ----------
print("\n" + "=" * 74)
print("C 覆盖度（该有的操作信息没被删掉）")
print("=" * 74)
for tier in ["轻量 500 条", "标准 1000", "旗舰 2000", "至尊 2 万"]:
    check(f"C1 档位「{tier}」在文档里", tier in text)
for plat, key in [("📄 公众号文章视频", "公众号"),
                  ("🎵 抖音批量下载", "抖音"),
                  ("🎬 B 站视频下载", "B 站"),
                  ("🎓 小鹅通课程下载", "小鹅通"),
                  ("🧩 小程序短剧（绿泡泡）", "绿泡泡")]:
    check(f"C2 产品段「{plat}」在文档里", plat in text and key in text)
check("C3 授权激活的两种方式都在（激活 / 粘贴并激活）",
      "📋 粘贴并激活" in text and "「激活」" in text)
check("C4 关键故障自助办法在（点一下视频号窗口）",
      "点一下视频号窗口" in text)
check("C5 视频号播不出来的处理办法在（客户实测踩过）",
      "播不出来" in text and "停止嗅探" in text)
check("C6 三个平台都是「粘贴→解析→下载」三步",
      text.count("② 解析链接") >= 3 and text.count("③ 下载选中") >= 3)
check("C7 授权码示例全是 0（不会泄真码）",
      len(re.findall(r"SPHDL-(?:[0-9A-Z]{4}-){5}[0-9A-Z]{4}", text)) >= 1
      and all(set(m.replace("SPHDL-", "").replace("-", "")) == {"0"}
              for m in re.findall(r"SPHDL-(?:[0-9A-Z]{4}-){5}[0-9A-Z]{4}", text)))

# ---------- 4. 打包替换只动标题 ----------
print("\n" + "=" * 74)
print("S 打包替换（标题换版本、正文绝不改写）")
print("=" * 74)
with tempfile.TemporaryDirectory() as td:
    out = Path(td)
    release.stage_usage_instructions(out, (9, 9, 9))
    staged = (out / "使用说明.txt").read_text(encoding="utf-8")
s_lines = staged.splitlines()
check("S1 标题已换成 v9.9.9",
      s_lines[TITLE_IDX] == "微信视频号下载器 v9.9.9 · 使用说明",
      s_lines[TITLE_IDX])
check("S2 除标题外正文完全未被改动",
      s_lines[:TITLE_IDX] + s_lines[TITLE_IDX + 1:] == lines[:TITLE_IDX] + lines[TITLE_IDX + 1:])
check("S3 打包后全文只剩标题一处版本号",
      len(re.findall(r"v\d+\.\d+\.\d+", staged)) == 1)

print()
ok = sum(1 for _, p, _ in RESULTS if p)
print(f"RESULT: {'ALL PASS' if ok == len(RESULTS) else 'FAIL'} ({ok}/{len(RESULTS)})")
for n, p, _ in RESULTS:
    if not p:
        print("  未通过: " + n)
sys.exit(0 if ok == len(RESULTS) else 1)
