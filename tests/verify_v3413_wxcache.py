"""v3.4.13 回归：微信 4.x 网页缓存清理（根治「视频号页面不发请求」）+ 更名。

背景（2026-11-23）：微信 4.2 的视频号窗口把页面写进
`%APPDATA%\\Tencent\\xwechat\\radium\\web\\profiles\\webview_*\\Cache`，
页面一旦缓存，重开窗口/重启微信都从磁盘取、**一个请求都不发** →
代理看不到 channels → 钩子无处可挂 → 「有播放、有流量、页面注入 0 次」。
实测：155.7MB 缓存最后写入停在 10-30，而 11-23 视频号在播。

守四件事：
  A 判据：只有在「缓存够大且很久没写入」时才算 stale（不误清正常机器）
  B 安全：只动 Cache / Code Cache，绝不碰 Local Storage / IndexedDB / Network
  C 可回滚：改名成 .bak-<时间戳>，原数据还在；备份只留 1 份
  D 更名：交付物/窗口标题为「多平台视频下载器」
"""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sphdl import wxwebcache as wc                          # noqa: E402

_res = []


def check(name, cond, detail=""):
    _res.append((bool(cond), name, detail))
    print(("  ✓ " if cond else "  ✗ ") + name + (f"  [{detail}]" if detail else ""))


def mk_profile(root: Path, name: str, cache_mb: float, age_h: float,
               extra_dirs=("Local Storage", "IndexedDB", "Network")) -> Path:
    """造一个假 profile：Cache 里塞指定体积的文件，mtime 往前调。"""
    p = root / name
    p.mkdir(parents=True, exist_ok=True)
    cd = p / "Cache" / "Cache_Data"
    cd.mkdir(parents=True, exist_ok=True)
    # ★ v3.4.24：原来每个文件 1KB，造 8MB 要写 8192 个文件 × 3 个 profile
    #   ≈ 2.4 万次 write —— 在机械盘/杀软实时扫描下能跑 1 分多钟，被超时打断后
    #   测试看起来"无输出直接失败"。改成每文件 256KB，文件数少 256 倍，
    #   判据（按总体积与最旧 mtime 判 stale）完全不变。
    _CHUNK = 256 * 1024
    n = max(1, int(cache_mb * 1024 * 1024 / _CHUNK))
    blob = b"x" * _CHUNK
    for i in range(n):
        (cd / f"f{i:05d}").write_bytes(blob)
    old = time.time() - age_h * 3600
    for f in cd.iterdir():
        os.utime(f, (old, old))
    (p / "Code Cache" / "js").mkdir(parents=True, exist_ok=True)
    (p / "Code Cache" / "js" / "a").write_bytes(b"js")
    os.utime(p / "Code Cache" / "js" / "a", (old, old))
    for d in extra_dirs:
        (p / d).mkdir(parents=True, exist_ok=True)
        (p / d / "keep.dat").write_bytes(b"important")
    return p


print("== A. stale 判据 ==")
root = Path(tempfile.mkdtemp()) / "profiles"
mk_profile(root, "webview_aaa", 8.0, 30)          # 够大 + 很旧 → stale
mk_profile(root, "webview_bbb", 8.0, 1)           # 够大但刚写过 → 不 stale
mk_profile(root, "webview_ccc", 1.0, 30)          # 很旧但太小 → 不 stale
notprof = root / "game"
notprof.mkdir(parents=True, exist_ok=True)

items = {it["profile"]: it for it in wc.scan(root)}
check("A1 只扫 webview_* profile", set(items) == {"webview_aaa", "webview_bbb", "webview_ccc"},
      str(sorted(items)))
check("A2 大且旧 → stale", items["webview_aaa"]["stale"],
      f"{items['webview_aaa']['bytes']}B / {items['webview_aaa']['age_h']}h")
check("A3 刚写过 → 不算 stale（不误清）", not items["webview_bbb"]["stale"],
      f"age={items['webview_bbb']['age_h']}h")
check("A4 太小 → 不算 stale", not items["webview_ccc"]["stale"],
      f"{items['webview_ccc']['bytes']}B")
check("A5 非 webview 目录不扫", "game" not in items)

print("== B/C. 清理只动缓存目录、可回滚 ==")
prof = root / "webview_aaa"
res = wc.purge([items["webview_aaa"]], kill=False)
check("B1 purge 报告成功", res["purged"] == ["webview_aaa"], str(res["purged"]))
check("B2 Cache 被改名（原目录消失）", not (prof / "Cache").is_dir())
check("B3 Code Cache 被改名", not (prof / "Code Cache").is_dir())
baks = [p.name for p in prof.iterdir() if ".bak-" in p.name]
check("B4 备份存在且可回滚", len(baks) == 2, str(baks))
check("B5 备份里数据还在（不是删除）",
      (prof / [b for b in baks if b.startswith("Cache")][0] / "Cache_Data").is_dir())
for d in ("Local Storage", "IndexedDB", "Network"):
    check(f"B6 {d} 原封不动",
          (prof / d / "keep.dat").read_bytes() == b"important")

print("== D. 清理后不再重复触发 ==")
after = {it["profile"]: it for it in wc.scan(root)}
check("D1 清完 stale 变 False", not after["webview_aaa"]["stale"],
      f"{after['webview_aaa']['bytes']}B")

# 备份只留 1 份
for _ in range(2):
    time.sleep(0.01)
    mk_profile(root, "webview_aaa", 6.0, 20)
    wc.purge([it for it in wc.scan(root) if it["profile"] == "webview_aaa"], kill=False)
nbak = [p for p in prof.iterdir() if ".bak-" in p.name]
check("D2 备份数量收敛到 <= 2（Cache + Code Cache 各一份）", len(nbak) <= 2,
      str([p.name for p in nbak]))

print("== E. 真机现状（这台机器已清过一次）==")
live = wc.scan()
print("     ", [(it["profile"][:16], it["bytes"], it["stale"]) for it in live] or "无 profile")
check("E1 真机扫描不抛异常（root 不存在也安全）", isinstance(live, list))

print("== F. 更名 ==")
ROOT = Path(__file__).resolve().parent.parent
check("F1 spec 已更名", (ROOT / "多平台视频下载器.spec").is_file())
check("F2 旧 spec 不存在", not (ROOT / "微信视频号下载器.spec").exists())
src = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
check("F3 窗口标题已更名",
      "多平台视频下载器  sphdl v" in src or '多平台视频下载器' in src)
rel = (ROOT / "release.py").read_text(encoding="utf-8")
# ★ 不再断言源码里那行字面量 —— 产品名已收敛到 config.APP_NAME，
#   release.py 改成从 config 读取（见 verify_v3413_appname.py N2a-N2c）。
#   这里只验「实际取值」对不对，写法怎么变都不影响本断言。
try:
    sys.path.insert(0, str(ROOT))
    import release as _rel
    _appname = _rel.APP_DIR_NAME
except Exception as _e:                                       # noqa: BLE001
    _appname = f"<import failed: {_e}>"
check("F4 release 的 APP_DIR_NAME 已更名", _appname == "多平台视频下载器", _appname)
check("F5 release 的 SPEC 指向新文件", '多平台视频下载器.spec' in rel)
doc = (ROOT / "usage_instructions_v20.txt").read_text(encoding="utf-8")
check("F6 使用说明标题已更名",
      doc.splitlines()[1].startswith("多平台视频下载器 v"), doc.splitlines()[1][:40])

ok = sum(1 for p, _n, _d in _res if p)
total = len(_res)
print(f"\nRESULT: {ok}/{total} passed")
for p, n, d in _res:
    if not p:
        print(f"  FAIL: {n}  {d}")
sys.exit(0 if ok == total else 1)
