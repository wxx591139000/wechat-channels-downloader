"""v3.4.13：产品名「单一事实源」守卫。

★ 为什么要有这道测试：
  2026-11-23 把产品从「微信视频号下载器」改名「多平台视频下载器」，暴露出
  这个名字被**手写复制在 8 个地方**（窗口标题 / release.py / .spec×2 /
  使用说明标题 / 测试里的目录名×3 / README）。改一处漏一处，后果不是报错而是
  **静默失联**：
    · 测试 `verify_zip_clean_for_new_pc` 在改名后解压到旧目录名 → 崩在
      FileNotFoundError（这次是它崩了才被发现，算运气好）；
    · 若新旧目录名恰好都能建出来，它会一声不响地继续测**上一版的包**，
      新包一次都没被检查过，然后报「全部通过」。
  所以：名字只留 `sphdl/config.py: APP_NAME` 一处，其余全部引用；
  下面这几条把「谁跟谁不一致」变成红灯，而不是靠人记得。

跑：python tests/verify_v3413_appname.py
"""
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _zips import latest_zip                                   # noqa: E402
from sphdl.config import APP_NAME                              # noqa: E402

R = []


def check(name, cond, detail=""):
    R.append((name, bool(cond), detail))
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (f"  {detail}" if detail else ""))


print("=" * 74)
print("N1 常量本身")
print("=" * 74)
print(f"  config.APP_NAME = {APP_NAME!r}")
check("N1a APP_NAME 非空且不含版本号", bool(APP_NAME) and not re.search(r"v?\d+\.\d+", APP_NAME),
      APP_NAME)
check("N1b 不含旧名「微信视频号下载器」", "微信视频号下载器" not in APP_NAME, APP_NAME)

print()
print("=" * 74)
print("N2 release.py / .spec 与 config 一致")
print("=" * 74)
rel_src = (ROOT / "release.py").read_text(encoding="utf-8")
check("N2a release.py 从 config 读取（有 _app_name）", "_app_name" in rel_src)
check("N2b release.py 不再硬编码名字常量",
      'APP_DIR_NAME = "' not in rel_src,
      "仍有 APP_DIR_NAME = 字面量" if 'APP_DIR_NAME = "' in rel_src else "")

sys.path.insert(0, str(ROOT))
try:
    import release                                            # noqa: E402
    check("N2c release.APP_DIR_NAME == config.APP_NAME",
          release.APP_DIR_NAME == APP_NAME,
          f"{release.APP_DIR_NAME!r} vs {APP_NAME!r}")
except Exception as e:                                        # noqa: BLE001
    check("N2c release.APP_DIR_NAME == config.APP_NAME", False, f"{type(e).__name__}: {e}")

specs = list(ROOT.glob("*.spec"))
check("N2d 只有一个 .spec 且文件名就是产品名",
      len(specs) == 1 and specs[0].stem == APP_NAME,
      str([s.name for s in specs]))

# ★ 改名当天踩到的第二个坑：spec 改名 = 旧文件删除 + 新文件新增。
#   release.py 的 `git add -u` 只记下"删除旧 spec"，白名单里又没有 *.spec，
#   于是新 spec 一直游离在版本控制外 —— 构建正常（PyInstaller 直接读磁盘），
#   别人 clone 下来却打不了包。这条把"白名单必须覆盖 spec"钉住。
check("N2e release.py 的暂存白名单包含 *.spec",
      '"*.spec"' in rel_src or "'*.spec'" in rel_src,
      "release.py 的 add 白名单里没有 *.spec")

print()
print("=" * 74)
print("N3 .spec 里的 exe 名 / 窗口标题 / 使用说明标题")
print("=" * 74)
if specs:
    spec_txt = specs[0].read_text(encoding="utf-8")
    names = re.findall(r"name='([^']+)'", spec_txt)
    check("N3a .spec 的 name 全部等于 APP_NAME",
          names and all(n == APP_NAME for n in names), str(names))

gui_src = (ROOT / "sphdl" / "gui.py").read_text(encoding="utf-8")
check("N3b 窗口标题用 config.APP_NAME",
      'self.root.title(f"{config.APP_NAME}' in gui_src,
      "标题仍是手写中文名" if "self.root.title(f\"" + APP_NAME in gui_src else "")

doc = (ROOT / "usage_instructions_v20.txt").read_text(encoding="utf-8")
first = doc.strip().splitlines()[1] if len(doc.strip().splitlines()) > 1 else ""
check("N3c 使用说明标题首行是 APP_NAME", first.startswith(APP_NAME), first[:40])

print()
print("=" * 74)
print("N4 最新 zip 里的目录名与 exe 名")
print("=" * 74)
zp = latest_zip(ROOT)
if zp is None:
    check("N4a 找到最新 zip", False, "dist 下没有带版本号的 zip")
else:
    print(f"  被测包: {zp.name}")
    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
    tops = sorted({n.split("/")[0] for n in names})
    check("N4a zip 顶层目录 == APP_NAME", tops == [APP_NAME], str(tops))
    exes = [n for n in names
            if n.lower().endswith(".exe") and n.count("/") == 1]
    check("N4b zip 里的 exe 名 == APP_NAME.exe",
          all(Path(n).stem == APP_NAME for n in exes) and bool(exes), str(exes[:3]))
    check("N4c zip 内不含旧名路径",
          not [n for n in names if "微信视频号下载器" in n],
          str([n for n in names if "微信视频号下载器" in n][:3]))
    check("N4d zip 文件名以 APP_NAME 开头", zp.name.startswith(APP_NAME), zp.name)

print()
ok_n = sum(1 for _, p, _ in R if p)
print(f"RESULT: {'ALL PASS' if ok_n == len(R) else 'FAIL'} ({ok_n}/{len(R)})")
for nm, p, _ in R:
    if not p:
        print("  未通过: " + nm)
sys.exit(0 if ok_n == len(R) else 1)
