"""绿泡泡（小程序短剧）真实链路回归 —— v3.4.10

═══ 为什么要这一套 ═══
已有的 8 套 miniapp 测试都是在**鸭子类型的假 Host** 上直接调
`SphAddon._save_miniapp_media(h, flow)`，跳过了两段真实代码：
  ① `SphAddon.response()` 里的 `host.endswith("wxamedia.com")` 入口判定
  ② `responseheaders()` 把大响应从流式改回缓冲（不改就永远拿不到 body）
而且假 Host 缺属性时，函数末尾那个 `except Exception: pass` 会把
「回调没触发」这类错误**静默吞掉** —— 2026-11-16 实测 M3/M4 就是这样红的。

本套测试用 **真实 mitmproxy HTTPFlow + 真实 SphAddon 实例**，
从 `response()` 入口一路走到「文件落盘 + 回调触发 + GUI 入清单」。

覆盖：
G1  ★真实链路：response() → 落盘 → 回调（不再用假 Host）
G2  ★未授权 allow_miniapp=False → 不落盘、不回调、不建目录
G3  ★206 分片乱序 → 按 Content-Range 拼装，内容逐字节正确
G4  ★重复请求 → 不重复保存、不重复回调
G5  ★responseheaders 把 wxamedia 响应改回非流式（>64MB 仍保持流式）
G6  非 wxamedia 域名 / 非 mp4 / 403 都不落盘
G7  跨会话集号：接着已有 .seq.json 继续编号
G8  ★GUI 侧 miniapp_saved → _add_miniapp_record（来源/状态/去重）
G9  授权产品线：PRODUCT_MINIAPP=6、is_miniapp_product
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mitmproxy.test import tflow                      # noqa: E402

from sphdl import config                              # noqa: E402
from sphdl import license as lic                      # noqa: E402
from sphdl.addon import SphAddon                      # noqa: E402

R = []


def check(name, cond, detail=""):
    R.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


def mkflow(host="vodpreview.wxamedia.com",
           path="/vod/aabbccdd1122334455667788/f0.mp4?t=1700000000",
           status=200, body=b"", cr=None, ctype="video/mp4"):
    """构造一条真实的 mitmproxy HTTPFlow（不是鸭子类型替身）。"""
    f = tflow.tflow(resp=True)
    f.request.host = host
    f.request.path = path
    f.request.method = "GET"
    f.response.status_code = status
    f.response.content = body
    if cr:
        f.response.headers["content-range"] = cr
    if ctype:
        f.response.headers["content-type"] = ctype
    f.response.headers["content-length"] = str(len(body))
    return f


def mkaddon(out_dir, cb=None, allow=True):
    a = SphAddon(None, allow_miniapp=allow)
    a.out_dir = str(out_dir)
    a.on_miniapp = cb
    a.auto_download = False          # 本套只测落盘，不测自动下载
    a.allow_images = False
    return a


def saved_mp4s(d):
    return sorted(Path(d).rglob("*.mp4"))


print("=" * 74)
print("G1 ★真实链路：response() → 落盘 → 回调")
print("=" * 74)
d1 = Path(tempfile.mkdtemp(prefix="gb1_"))
got = []
a1 = mkaddon(d1, cb=lambda ep, p, sz: got.append((ep, p, sz)))
body1 = bytes(range(256)) * 12000                     # ≈3.0MB，接近真实单集
a1.response(mkflow(body=body1))
files1 = saved_mp4s(d1)
print(f"  目录: {d1}")
print(f"  产出: {[f.name for f in files1]}")
print(f"  回调: {[(g[0][:8], Path(g[1]).name, g[2]) for g in got]}")
check("G1a ★response() 入口能落盘（host 判定没断）", len(files1) == 1, str(len(files1)))
check("G1b 目录是 <下载目录>/小程序短剧",
      files1 and files1[0].parent.name == "小程序短剧")
check("G1c 文件名是 第NN集_<哈希前8位>.mp4",
      files1 and files1[0].name.startswith("第01集_aabbccdd"), 
      files1[0].name if files1 else "-")
check("G1d ★保存后回调 on_miniapp 触发", len(got) == 1, str(len(got)))
check("G1e 回调参2是已存在的完整路径", got and Path(got[0][1]).exists())
check("G1f 回调参3是字节数", got and got[0][2] == len(body1),
      str(got[0][2]) if got else "-")
check("G1g 落盘内容与响应体逐字节一致",
      files1 and files1[0].read_bytes() == body1)
check("G1h 完成后无残留 .part", not list(Path(d1).rglob("*.part")))
check("G1i 计数与累计集数已累加",
      a1._miniapp_saved == 1 and a1.miniapp_saved_total == 1,
      f"{a1._miniapp_saved}/{a1.miniapp_saved_total}")

print()
print("=" * 74)
print("G2 ★未授权（绿泡泡独立产品）→ 一律不落盘")
print("=" * 74)
d2 = Path(tempfile.mkdtemp(prefix="gb2_"))
got2 = []
a2 = mkaddon(d2, cb=lambda ep, p, sz: got2.append(ep), allow=False)
a2.response(mkflow(body=b"Z" * 5000))
left2 = [p for p in Path(d2).rglob("*") if p.is_file()]
check("G2a ★未授权不产生任何文件", not left2, str([p.name for p in left2]))
check("G2b 未授权不建 小程序短剧 目录",
      not (Path(d2) / "小程序短剧").exists())
check("G2c 未授权不回调（不进清单）", not got2, str(got2))
check("G2d 只提示一次，不刷日志",
      a2._miniapp_denied_logged is True)

print()
print("=" * 74)
print("G3 ★206 分片乱序 → 按偏移拼装")
print("=" * 74)
d3 = Path(tempfile.mkdtemp(prefix="gb3_"))
got3 = []
a3 = mkaddon(d3, cb=lambda ep, p, sz: got3.append(sz))
total3 = 9000
c1, c2, c3 = b"A" * 3000, b"B" * 3000, b"C" * 3000
a3.response(mkflow(status=206, body=c3, cr=f"bytes 6000-8999/{total3}"))
a3.response(mkflow(status=206, body=c1, cr=f"bytes 0-2999/{total3}"))
mid = saved_mp4s(d3)
check("G3a 只到 1/3 时不出 .mp4（防空洞）", not mid, str([m.name for m in mid]))
a3.response(mkflow(status=206, body=c2, cr=f"bytes 3000-5999/{total3}"))
files3 = saved_mp4s(d3)
print(f"  产出: {[f.name for f in files3]}")
check("G3b ★凑满后生成 .mp4", len(files3) == 1, str(len(files3)))
check("G3c ★乱序拼装内容正确（A+B+C）",
      files3 and files3[0].read_bytes() == c1 + c2 + c3)
check("G3d 拼装完成才回调（且只回调一次）", len(got3) == 1, str(got3))
check("G3e 回调字节数 = total", got3 and got3[0] == total3, str(got3))

print()
print("=" * 74)
print("G4 ★重复请求不重复保存")
print("=" * 74)
d4 = Path(tempfile.mkdtemp(prefix="gb4_"))
got4 = []
a4 = mkaddon(d4, cb=lambda ep, p, sz: got4.append(ep))
f4 = mkflow(body=b"Q" * 200_000)
a4.response(f4)
first = saved_mp4s(d4)
a4.response(f4)
a4.response(f4)
again = saved_mp4s(d4)
check("G4a 只有一个文件（不覆盖成多份）", len(again) == 1, str(len(again)))
check("G4b 回调只触发一次", len(got4) == 1, str(len(got4)))
check("G4c 累计集数只 +1", a4.miniapp_saved_total == 1,
      str(a4.miniapp_saved_total))
# 小体边界：旧实现用 `size > 1024` 判已完成，<1KB 的完成文件会被重复保存
d4b = Path(tempfile.mkdtemp(prefix="gb4b_"))
got4b = []
a4b = mkaddon(d4b, cb=lambda ep, p, sz: got4b.append(ep))
fb = mkflow(body=b"tiny" * 40, path="/vod/ffffeeee11223344556677/f0.mp4")
a4b.response(fb)
a4b.response(fb)
check("G4e ★小体文件重复请求也只回调一次（旧实现会重复）",
      len(got4b) == 1, str(len(got4b)))

print()
print("=" * 74)
print("G5 ★responseheaders 把 wxamedia 响应改回非流式")
print("=" * 74)
a5 = SphAddon(None)
f5 = mkflow(body=b"x" * 1024)
f5.response.stream = True
a5.responseheaders(f5)
check("G5a ★≤64MB 的 wxamedia 响应被改回缓冲（否则拿不到 body）",
      f5.response.stream is False, str(f5.response.stream))

f5b = mkflow(body=b"x" * 1024)
f5b.response.headers["content-length"] = str(200 * 1024 * 1024)
f5b.response.stream = True
a5.responseheaders(f5b)
check("G5b >64MB 保持流式（不把内存吃光）", f5b.response.stream is True)

f5c = mkflow(host="mp.weixin.qq.com", path="/mp/jsmonitor", body=b"x")
f5c.response.stream = True
a5.responseheaders(f5c)
check("G5c 非 wxamedia 域名不去动流式", f5c.response.stream is True)

print()
print("=" * 74)
print("G6 不该落盘的三种情况")
print("=" * 74)
d6 = Path(tempfile.mkdtemp(prefix="gb6_"))
a6 = mkaddon(d6)
a6.response(mkflow(host="mp.weixin.qq.com", path="/mp/jsmonitor",
                   body=b"x" * 5000, ctype="application/json"))
check("G6a 非 wxamedia 域名不落盘", not saved_mp4s(d6))
a6.response(mkflow(path="/vod/aabbccdd1122334455667788/f1.m3u8",
                   body=b"x" * 5000, ctype="application/vnd.apple.mpegurl"))
check("G6b 非 .mp4 不落盘", not saved_mp4s(d6))
a6.response(mkflow(status=403, body=b"denied" * 100))
check("G6c 403 不落盘", not saved_mp4s(d6))
a6.response(mkflow(status=404, body=b"nope" * 100))
check("G6d 404 不落盘", not saved_mp4s(d6))

print()
print("=" * 74)
print("G7 跨会话集号：接着已有 .seq.json 继续")
print("=" * 74)
d7 = Path(tempfile.mkdtemp(prefix="gb7_"))
(d7 / "小程序短剧").mkdir(parents=True)
(d7 / "小程序短剧" / ".seq.json").write_text(
    json.dumps({"deadbeef00112233445566": 27}), encoding="utf-8")
(d7 / "小程序短剧" / "第27集_deadbeef.mp4").write_bytes(b"old" * 2000)
a7 = mkaddon(d7)
a7.response(mkflow(path="/vod/0123456789abcdef012345/f0.mp4", body=b"N" * 3000))
names7 = [f.name for f in saved_mp4s(d7)]
print(f"  产出: {names7}")
check("G7a ★新集接着第 28 集编号（不回到第01集）",
      any(n.startswith("第28集_") for n in names7), str(names7))
check("G7b 旧文件没被覆盖", (d7 / "小程序短剧" / "第27集_deadbeef.mp4").read_bytes() == b"old" * 2000)

print()
print("=" * 74)
print("G8 ★GUI 侧：miniapp_saved → 入清单")
print("=" * 74)
gui = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
check("G8a GUI 注入 out_dir（用户配置目录）",
      "self.addon.out_dir = self.cfg.download_dir" in gui)
check("G8b GUI 注入 on_miniapp 回调", "self.addon.on_miniapp =" in gui)
check("G8c 回调把事件投递到 UI 队列",
      '"miniapp_saved"' in gui)
check("G8d 有事件分支并调用 _add_miniapp_record",
      'kind == "miniapp_saved"' in gui and "_add_miniapp_record(" in gui)
i = gui.find("def _add_miniapp_record")
j = gui.find("\n    def ", i + 10)
seg = gui[i:j]
check("G8e 来源=小程序短剧", 'source="小程序短剧"' in seg)
check("G8f 状态=done 且带文件路径",
      'status="done"' in seg and "file=str(path)" in seg)
check("G8g 重复集号不重复入清单", "if rid in self.store.items" in seg)
check("G8h 授权变化会实时刷新绿泡泡按钮",
      "_refresh_mini_button()" in gui)

print()
print("=" * 74)
print("G9 授权产品线 6")
print("=" * 74)
check("G9a PRODUCT_MINIAPP == 6", lic.PRODUCT_MINIAPP == 6,
      str(lic.PRODUCT_MINIAPP))
_mini_info = {"ok": True, "product": lic.PRODUCT_MINIAPP}
check("G9b is_miniapp_product 认 product=6",
      lic.is_miniapp_product(_mini_info) is True)
check("G9c 其它产品不算",
      lic.is_miniapp_product({"ok": True, "product": 1}) is False
      and lic.is_miniapp_product(None) is False)
check("G9d 有中文标签", "小程序短剧" in lic.label_of_product(_mini_info),
      lic.label_of_product(_mini_info))
check("G9e 不分档（PRODUCTS_NO_TIER）", 6 in lic.PRODUCTS_NO_TIER)

print()
ok_n = sum(1 for _, p, _ in R if p)
print(f"RESULT: {'ALL PASS' if ok_n == len(R) else 'FAIL'} ({ok_n}/{len(R)})")
for nm, p, _ in R:
    if not p:
        print("  未通过: " + nm)
sys.exit(0 if ok_n == len(R) else 1)
