#!/usr/bin/env python3
"""
sphdl 发布脚本：自动升版本（三位语义化 X.Y.Z）→ 构建冻结包 → 生成分享版 zip。

用法（在 sphdl/ 下，用 venv 的 python 运行）：
    python release.py                 # 自动：自上个 tag 有变更（提交或工作区改动）
                                      #       则 patch+1；构建 dist/vX.Y.Z + 分享 zip
    python release.py --major         # 手动升大版本（X+1.0.0）
    python release.py --minor         # 手动升中版本（X.Y+1.0）
    python release.py --patch         # 手动升补丁版本（X.Y.Z+1）
    python release.py --no-bump       # 不升版本（同版本产物已存在则拒绝，--force 覆盖）
    python release.py --note "说明"   # 在 CHANGELOG 新版本节追加一行
    python release.py --no-commit     # 构建/打包后不自动 git 提交 + 打 tag

列表容量档位（v2.0.17）—— 两条构建通道：

  A. 通用版（推荐，一个包打天下）：未授权默认档 + 授权码解锁
     python release.py                      # 未授权默认档 500 条
     python release.py --default-records 100 # 试用版：未授权默认档 100 条
     客户在界面点「🔑 授权管理」粘贴你发的码 → 解锁 500/1000/2000/20000。
     授权码用 tools/license_tool.py gen <档位> 生成（密钥 .license_secret 不入库）。

  B. 预置版（档位写死，界面无授权入口，按需发不同版本）
     python release.py --max-records 500        # 500 条版
     python release.py --max-records 1000       # 1000 条版
     python release.py --max-records 2000       # 2000 条版
     python release.py --max-records 20000      # 至尊（2 万条）
     python release.py --all-editions           # 一次性构建上述 4 个版本
     说明：输出 dist/vX.Y.Z/多平台视频下载器-<档位>/ 与
           dist/多平台视频下载器-vX.Y.Z-<档位>-win64-portable.zip；
           预置版默认不自动提交/打 tag（加 --commit 可强制）。

  构建期：从仓库根 .license_secret 注入 sphdl/_lic_key.py（不入库，构建后自动清理）；
          缺密钥时中止（--no-license 可构建无授权功能的包）。
          构建后自动跑 exe --selftest-license 验证密钥已注入（防"发出去所有码都无效"）。

行为约定：
  - 版本单一事实源 sphdl/__init__.py 的 __version__，恒为三位 X.Y.Z
  - 有变化（自上个 tag 有提交或工作区有改动）→ 自动升补丁号
  - 保留旧版本：dist/vX.Y.Z/ 与 dist/*-win64-portable.zip 一律不删；
    目标版本产物已存在则拒绝（--force 才覆盖）
  - 分享版 zip 默认放 dist/，内容白名单（exe + _internal + install-cert.bat
    + 用户使用说明.txt），绝不含 config/records/logs/downloads 等本机数据
  - 构建后 PII 扫描（本机路径/用户名/邮箱/手机号），命中即中止
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent          # sphdl/（git 仓库根）
PKG = ROOT / "sphdl" / "__init__.py"            # 版本单一事实源
SPEC = ROOT / "多平台视频下载器.spec"
CHANGELOG = ROOT / "CHANGELOG.md"
DIST = ROOT / "dist"
WORK = ROOT / "build_tmp_release"
def _app_name() -> str:
    """产品名从 sphdl/config.py 取（单一事实源），失败才退回字面量。"""
    try:
        import re as _re
        _src = (ROOT / "sphdl" / "config.py").read_text(encoding="utf-8")
        m = _re.search(r'^APP_NAME\s*=\s*"([^"]+)"', _src, _re.M)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "多平台视频下载器"


APP_DIR_NAME = _app_name()
ZIP_PREFIX = f"{APP_DIR_NAME}-v"
ZIP_SUFFIX = "-win64-portable.zip"

# 分享 zip 白名单：只打包这些内容（其余一律不带，防本机数据泄漏）
ZIP_INCLUDE = {"多平台视频下载器.exe", "_internal", "install-cert.bat",
               "用户使用说明.txt", "诊断-双击我.bat",
               # ★ v2.2.19：CA 证书手动安装 SOP（客户要求随包提供）
               "CA证书手动安装SOP.pdf"}

# ★★★ v2.2.7 硬红线：这些文件名**永不进包**，与 ZIP_INCLUDE 无关
#
#   用户明确要求（2026-10-23）：
#   「后续压缩包分享给别人时，默认是不能有授权的。只能是对方电脑装过授权，
#     更换新版本时继承电脑里已有的授权」
#
#   即：授权跟着**电脑**（%LOCALAPPDATA%\sphdl\config.json），不跟压缩包。
#   一旦 config.json 混进 zip，别人解压就直接是已授权状态 → 授权体系崩了。
#
#   为什么要有这份独立黑名单（而不只靠 ZIP_INCLUDE 白名单）：
#     · ZIP_INCLUDE 是"允许什么"，将来有人图省事加一项（如 "."、"_internal"）
#       就可能把 config.json 一起带进去
#     · 这份是"绝对禁止什么"，无视白名单，双保险
FORBIDDEN_IN_ZIP = {
    "config.json", "config.json.bak", "records.json", "records.json.bak",
    "proxy_backup.json", ".license_secret", "_lic_key.py", "_key.py",
    ".admin_token", "snippets.json", "licenses.jsonl", "license.db",
}
# 目录级禁入：整个目录都不许出现在包里
FORBIDDEN_DIRS_IN_ZIP = {"downloads", "logs", "data", ".venv", ".git"}


def _zip_forbidden(rel) -> str:
    """返回命中原因（空串 = 允许）。供打包与校验共用。"""
    parts = [x.lower() for x in rel.parts]
    if not parts:
        return ""
    if parts[0] in FORBIDDEN_DIRS_IN_ZIP:
        return f"禁入目录 {parts[0]}"
    name = parts[-1]
    if name in FORBIDDEN_IN_ZIP:
        return f"敏感文件 {name}"
    # 兜底：任何 .log / .db / .jsonl / .secret 都不进包
    if name.endswith((".log", ".db", ".jsonl", ".secret")):
        return f"敏感后缀 {name}"
    return ""

# 列表容量锁档（v2.0.17）：档位 → 产物名后缀；键与 sphdl.config.MAX_RECORDS_TIERS 一致
# v2.1.5 档位改名：轻量 / 标准 / 旗舰 / 至尊
EDITION_SUFFIX = {500: "轻量", 1000: "标准", 2000: "旗舰", 20000: "至尊"}
EDITION_CLI = {"500": 500, "1000": 1000, "2000": 2000, "20000": 20000,
               "2万": 20000,
               # ★ v2.1.5 新档位名
               "轻量": 500, "标准": 1000, "旗舰": 2000, "至尊": 20000,
               "至尊版": 20000,
               # 兼容旧称呼（v2.1.4 及更早：专业版=2000，旗舰版=20000）
               "轻量版": 500, "标准版": 1000, "专业版": 2000,
               "旗舰版": 20000}
EDITION_FILE = ROOT / "sphdl" / "_edition.py"   # 构建期档位文件（构建后还原）
_LIC_NAME = ".license" + "_secret"   # 授权密钥文件名（不入库）
LIC_KEY_SRC = ROOT / _LIC_NAME        # 授权密钥路径
LIC_KEY_FILE = ROOT / "sphdl" / "_lic_key.py"   # 构建期注入的校验密钥（构建后清理）

# PII 扫描：本机路径/用户名命中即中止（只匹配真实用户数据，避免第三方
# 二进制内嵌的 CI 构建路径如 C:\Users\runneradmin 造成误报）；
# 邮箱/手机命中仅在文本类文件中打印警告（限量，二进制随机字节极易误报）
PII_ABORT_PATTERNS = [
    b"Dancing", b"myHermesWorkSpace", b"ObsidianHouse",
    b"C:\\Users\\Dancing", "E:\\视频号下载".encode("utf-8"),
]
PII_WARN_PATTERNS = [
    (re.compile(rb"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "邮箱"),
    (re.compile(rb"1[3-9]\d{9}"), "11 位手机号"),
]
TEXT_SUFFIXES = {".txt", ".md", ".log", ".json", ".py", ".bat", ".tcl", ".msg",
                 ".tm", ".dat", ".eps", ".pem", ".toml", ".cfg", ".ini",
                 ".yaml", ".yml", ".enc"}
WARN_LIMIT = 15
VERSION_RE = re.compile(r'__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"')


def log(msg):
    print(msg, flush=True)


def run(cmd, **kw):
    log("  $ " + " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def git(*args):
    return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True,
                          text=True)


def read_version() -> tuple:
    m = VERSION_RE.search(PKG.read_text(encoding="utf-8"))
    if not m:
        sys.exit(f"❌ 无法从 {PKG} 解析 __version__")
    return tuple(int(x) for x in m.groups())


def write_version(v: tuple):
    text = PKG.read_text(encoding="utf-8")
    PKG.write_text(VERSION_RE.sub(f'__version__ = "{v[0]}.{v[1]}.{v[2]}"',
                                  text, count=1), encoding="utf-8")


def bump(v: tuple, level: str) -> tuple:
    major, minor, patch = v
    if level == "major":
        return major + 1, 0, 0
    if level == "minor":
        return major, minor + 1, 0
    return major, minor, patch + 1


def last_tag() -> str:
    r = git("describe", "--tags", "--abbrev=0")
    return r.stdout.strip() if r.returncode == 0 else ""


def has_changes_since(tag: str) -> bool:
    """自上个 tag 有提交，或工作区有（非产物类）改动 → 视为有变化。"""
    if tag:
        r = git("rev-list", f"{tag}..HEAD")
        if r.returncode == 0 and r.stdout.strip():
            return True
    r = git("status", "--porcelain")
    if r.returncode != 0:
        return True
    ignore = re.compile(
        r"^\?\?\s+(build|build_|dist|dist_|dist/|tests/.*\.mp4|usage_instructions_v12[35])")
    for line in r.stdout.splitlines():
        if line.startswith("!!"):      # ignored
            continue
        if line.startswith("??") and ignore.match(line):
            continue                   # 构建/产物类 untracked 不算变化
        return True
    return False


def ensure_changelog_section(v: tuple, note: str = ""):
    """确保 CHANGELOG 存在 [X.Y.Z] 节；把「待发版」头规范化；追加 note。"""
    text = CHANGELOG.read_text(encoding="utf-8")
    header = f"## [{v[0]}.{v[1]}.{v[2]}] - {date.today():%Y-%m-%d}"
    lines = text.split("\n")
    idx = next((i for i, ln in enumerate(lines) if ln.startswith("## [")), None)
    existing = next((i for i, ln in enumerate(lines)
                     if ln.startswith(f"## [{v[0]}.{v[1]}.{v[2]}]")), None)
    if existing is not None:
        # 规范化「待发版」头 → 正式版头
        if "待发版" in lines[existing]:
            lines[existing] = header
    else:
        insert_at = idx if idx is not None else 2
        lines[insert_at:insert_at] = ["", header, ""]
    if note:
        anchor = existing if existing is not None else (
            next(i for i, ln in enumerate(lines) if ln.startswith(f"## [{v[0]}.{v[1]}.{v[2]}]")))
        # 在节头后的第一个空行处插入 bullet
        j = anchor + 1
        while j < len(lines) and lines[j] == "":
            j += 1
        lines.insert(j, f"- {note}")
    CHANGELOG.write_text("\n".join(lines), encoding="utf-8")


def build_frozen(v: tuple, force: bool, edition_sfx: str = "",
                 dist_suffix: str = ""):
    """构建冻结目录。

    dist_suffix: 输出到 dist/v<版本><suffix>/，用于同一个版本号需要多次
    构建时避免与上一次产物互相覆盖/争抢（Windows 上旧目录里的文件常被
    杀软或残留句柄锁住，删不掉时会卡住整个构建）。
    """
    ver_dir = DIST / f"v{v[0]}.{v[1]}.{v[2]}{dist_suffix}"
    out_dir = ver_dir / f"{APP_DIR_NAME}{edition_sfx}"
    if out_dir.exists() and not force:
        sys.exit(f"❌ {out_dir} 已存在（保留旧版本）。确认要覆盖请加 --force")
    log(f"📦 PyInstaller 构建 → {out_dir}")
    # ★★★ v2.2.9 打包前自动清理：构建目录里绝不许带本机数据
    #
    #   客户担忧（2026-10-23）：
    #   「视频清单里面有很多文件，假如我把 2.2.8 压缩包发给用户，
    #     他们不会看到我的这些视频清单吧？」
    #
    #   实测发现历史版本目录（v2.2.2/3/4）里确实残留着
    #   config.json + records.json（含开发机的授权码和视频清单）。
    #   虽然 zip 有白名单+黑名单双拦，但**残留本身就是隐患**：
    #   一旦有人手工打包、或用别的工具压缩整个目录，就全泄了。
    #   所以这里构建前主动清一遍，让目录本身就干净。
    _purge = ("config.json", "config.json.bak", "records.json",
              "records.json.bak", "proxy_backup.json", ".devcache")
    if out_dir.exists():
        for _fn in _purge:
            _f = out_dir / _fn
            if _f.exists():
                try:
                    _f.unlink()
                    log(f"  🧹 构建目录已清理残留: {_fn}")
                except Exception as _e:
                    log(f"  ⚠️ 清理 {_fn} 失败: {_e}")
    # 源码根目录同样清理（PyInstaller 有时会把同目录文件带进包）
    for _fn in _purge:
        _f = ROOT / _fn
        if _f.exists():
            try:
                _f.unlink()
                log(f"  🧹 源码目录已清理残留: {_fn}")
            except Exception:
                pass
    # ★★★ v2.2.7 打包前红线：源目录里不许有含授权码的 config.json
    #   （用户要求：分享出去的包默认不能有授权，授权只跟电脑走）
    _src_cfg = ROOT / "config.json"
    if _src_cfg.exists():
        try:
            import json as _json
            _d = _json.loads(_src_cfg.read_text(encoding="utf-8"))
            _lic = _d.get("license_codes") or {}
            _n = sum(1 for x in _lic.values() if x) if isinstance(_lic, dict) else 0
            _n += 1 if _d.get("license_code") else 0
        except Exception:
            _n = -1
        if _n > 0:
            log(f"  ⚠️ 源码目录的 config.json 含 {_n} 个授权码")
            log("     → 不会进 zip（ZIP_INCLUDE 白名单 + 黑名单双拦），但建议清理")
            log("     → 打包后会自动校验包内无敏感文件")
    if WORK.exists():
        shutil.rmtree(WORK)
    # ★★★ v2.9.7 修复（打包出旧代码的严重事故）★★★
    #   原来没有 --clean，PyInstaller 会复用 ~/.pyinstaller 缓存 +
    #   项目里残留的 *.pyc，导致**改了源码但打出来还是旧代码**。
    #   本次事故：v2.9.6/v2.9.7 都带着旧 gui.py（缺 self.tree）
    #   → 客户双击直接崩「AttributeError: 'App' object has no attribute 'tree'」。
    #   加 --clean 强制全新构建，代价只多几秒。
    #   同时清 __pycache__：确保没有陈旧 .pyc 被塞进包。
    for pc in (Path("sphdl/__pycache__"), Path("__pycache__")):
        if pc.exists():
            try:
                shutil.rmtree(pc)
            except Exception:
                pass
    run([sys.executable, "-m", "PyInstaller", str(SPEC), "--noconfirm",
         "--clean",
         "--distpath", str(ver_dir),
         "--workpath", str(WORK)])
    return out_dir


def verify_frozen(out_dir: Path):
    exe = out_dir / "多平台视频下载器.exe"
    log(f"🧪 冻结自检: {exe} --selftest-threaded")
    subprocess.run([str(exe), "--selftest-threaded"], timeout=90)
    logf = out_dir / "logs" / "sphdl.log"
    if not logf.exists():
        sys.exit("❌ 冻结自检未生成日志")
    tail = logf.read_text(encoding="utf-8", errors="replace")
    if "线程自检通过" not in tail:
        sys.exit("❌ 冻结自检未通过（日志未见「线程自检通过」）")
    log("  ✅ 冻结自检通过")


def stage_user_scripts(out_dir: Path):
    """把用户要双击的 .bat 拷到**解压目录顶层**（v2.1.2）。

    ★ 为什么需要：这两个脚本通过 spec 的 datas 进的是 _internal/，
      用户解压后只看到 exe 和 用户使用说明.txt，**根本找不到诊断/装证书脚本**。
      证书向导由程序自动拉起（能找到 _internal），但"诊断-双击我.bat"
      必须能被用户自己双击，所以要在顶层放一份。
    """
    for nm in ("install-cert.bat", "诊断-双击我.bat"):
        src = ROOT / nm
        if not src.exists():
            continue
        try:
            shutil.copy2(src, out_dir / nm)
            log(f"  ✅ 已放置 {nm}（解压目录顶层）")
        except Exception as e:                      # noqa: BLE001
            log(f"  ⚠ 拷贝 {nm} 失败: {e}")


def stage_ca_sop(out_dir: Path):
    """把《CA 证书手动安装 SOP》PDF 放到解压目录顶层（v2.2.19）。

    ★ 客户要求（2026-10-25）：「把这份 SOP 的 pdf 版放进打包里」。
      起因：装证书闪退导致 2 位客户退款，需要有随包可见的自助文档。
      放顶层而不是 _internal：客户解压后要能一眼看到、直接双击打开。

    源文件：<项目根>/docs/CA证书手动安装SOP.pdf
    （仓库根是 sphdl/，docs 在上一级，所以从 ROOT.parent 找）
    """
    cands = [
        ROOT.parent / "docs" / "CA证书手动安装SOP.pdf",
        ROOT / "docs" / "CA证书手动安装SOP.pdf",
        ROOT / "CA证书手动安装SOP.pdf",
    ]
    src = next((c for c in cands if c.exists()), None)
    if src is None:
        log("  ⚠ 未找到 CA证书手动安装SOP.pdf（跳过，不影响出包）")
        log("     生成方法：先产出 docs/CA证书手动安装SOP.pdf 再打包")
        return
    try:
        shutil.copy2(src, out_dir / "CA证书手动安装SOP.pdf")
        size = (out_dir / "CA证书手动安装SOP.pdf").stat().st_size
        log(f"  ✅ 已放置 CA证书手动安装SOP.pdf（{size / 1024:.0f} KB）")
    except Exception as e:                          # noqa: BLE001
        log(f"  ⚠ 拷贝 SOP PDF 失败: {e}")


# 使用说明是给**最终用户**看的操作手册，不是开发日志 / 商务口径说明。
# 下面这些特征一旦出现，说明又把"与用户使用无关的内容"写进去了。
#   事故（2026-11-14）：整份说明堆满「v2.0.9 起…」「v2.0.18 已修复…」，
#   加上打包时全文替换版本号，客户看到的是自相矛盾的句子。
_USAGE_BANNED = (
    (re.compile(r"v\d+\.\d+\.\d+"), "正文出现具体版本号（开发历史痕迹）"),
    (re.compile(r"旧版（?v?\d"), "历史版本对比"),
    (re.compile(r"(界面不能自配|发布方授权管控|厂家口径|内部)"), "内部口径"),
    (re.compile(r"(PRODUCTS?_NO_TIER|_lic_key|_edition|ver[1-5]\b|"
                r"product\s*==|has_feature|tier\b)"), "内部实现标识"),
    (re.compile(r"(mitmproxy|gzip|Content-Encoding|object_nonce_id|"
                r"单字节|码型|静默失败)"), "内部技术细节"),
)


def lint_usage_doc(text: str):
    """检查使用说明里是否混入非用户内容。返回 [(行号, 原因, 行内容)]。"""
    _title_rx = re.compile(
        r"^多平台视频下载器\s+v\d+\.\d+\.\d+\s*·\s*(?:用户)?使用说明$")
    bad = []
    for i, line in enumerate(text.splitlines(), 1):
        if _title_rx.match(line.strip()):   # 标题行的版本号是本版号，正常
            continue
        for rx, why in _USAGE_BANNED:
            if rx.search(line):
                bad.append((i, why, line.strip()))
                break
    return bad


def stage_usage_instructions(out_dir: Path, v: tuple):
    """把最新 usage_instructions_v*.txt 拷为 用户使用说明.txt，并更新版本号。

    ★ 只在**标题行**替换版本号（count=1）。
      历史实现是无差别全文 re.sub，把正文里所有形如 vX.Y.Z 的字样
      全部改成当前版本 —— 结果打包出来的说明里出现
      「旧版（v3.4.7 及以前）存在一个缺陷…v3.4.7 已修复」这种自相矛盾句，
      客户看了只会更糊涂。见 docs/PITFALLS.md P72。
    """
    cands = sorted(ROOT.glob("usage_instructions_v*.txt"))
    if not cands:
        return
    src = cands[-1]
    text = src.read_text(encoding="utf-8")
    vstr = f"v{v[0]}.{v[1]}.{v[2]}"
    text, n = re.subn(r"(?m)^(多平台视频下载器\s+)v\d+\.\d+\.\d+",
                      rf"\g<1>{vstr}", text, count=1)
    if n == 0:
        log("  ⚠ 用户使用说明标题行未找到版本号占位（应为"
            "「多平台视频下载器 vX.Y.Z · 用户使用说明」），版本号未更新")
    _bad = lint_usage_doc(text)
    if _bad:
        log(f"  ⚠ 使用说明含 {_bad.__len__()} 处「非用户内容」（建议改掉）：")
        for _ln, _why, _txt in _bad[:6]:
            log(f"      L{_ln} [{_why}] {_txt[:60]}")
    (out_dir / "用户使用说明.txt").write_text(text, encoding="utf-8")


def pii_scan(out_dir: Path):
    log("🕵️  PII 扫描（分享包白名单内容）")
    hits = []
    warns = []
    for p in out_dir.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(out_dir)
        if rel.parts and rel.parts[0] not in ZIP_INCLUDE:
            continue
        data = p.read_bytes()
        for pat in PII_ABORT_PATTERNS:
            if pat in data:
                hits.append((str(rel), pat))
        if p.suffix.lower() in TEXT_SUFFIXES:
            for rx, name in PII_WARN_PATTERNS:
                if rx.search(data):
                    warns.append((str(rel), name))
    shown = 0
    for rel, pat in warns:
        if shown < WARN_LIMIT:
            log(f"  ⚠️ 警告（{pat}）: {rel}")
            shown += 1
    if len(warns) > shown:
        log(f"  …另有 {len(warns) - shown} 条警告（文本类文件，非阻断）")
    if hits:
        for rel, pat in hits:
            log(f"  ❌ 命中: {rel}  {pat}")
        sys.exit("❌ PII 扫描中止：分享包内含本机路径/用户名")
    log("  ✅ PII 扫描通过")


def make_share_zip(v: tuple, out_dir: Path, force: bool, edition_sfx: str = "",
                   dist_suffix: str = ""):
    zip_path = DIST / (f"{ZIP_PREFIX}{v[0]}.{v[1]}.{v[2]}{dist_suffix}"
                       f"{edition_sfx}{ZIP_SUFFIX}")
    if zip_path.exists() and not force:
        sys.exit(f"❌ {zip_path} 已存在（保留旧版本）。确认要覆盖请加 --force")
    log(f"🗜️  分享版 zip → {zip_path}")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in out_dir.rglob("*"):
            rel = p.relative_to(out_dir)
            if not p.is_file():
                continue
            if rel.parts[0] not in ZIP_INCLUDE:
                continue
            # ★★★ v2.2.7 硬红线：敏感文件/目录永不进包（无视 ZIP_INCLUDE）
            _why = _zip_forbidden(rel)
            if _why:
                log(f"  🚫 已拦截（不进包）: {rel.as_posix()}  ← {_why}")
                continue
            z.write(p, arcname=f"{out_dir.name}/{rel.as_posix()}")
    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    # ★★★ v2.2.7 打完包立刻自检：确认里面没有任何授权/配置/日志
    #   （用户要求：分享出去的包默认必须未授权）
    _leak = []
    with zipfile.ZipFile(zip_path) as _z:
        for _n in _z.namelist():
            _rel = _n.split("/", 1)[1] if "/" in _n else _n
            from pathlib import PurePosixPath as _PP
            _why = _zip_forbidden(_PP(_rel))
            if _why:
                _leak.append((_n, _why))
    # ★★★ v2.2.17：批处理必须 CRLF —— 否则客户双击「命令窗口闪退」
    #
    #   客户事故（2026-10-25，3 个客户报障）：
    #     install-cert.bat 被存成 LF 换行 → cmd 解析不了
    #     → `cd /d "%~dp0"` 报「系统找不到指定的路径」→ 0.03 秒退出
    #     → 客户看到窗口一闪就没了，CA 证书装不上。
    #     v2.2.2 ~ v2.2.16 全部受影响。
    _bat_bad = []
    with zipfile.ZipFile(zip_path) as _z:
        for _n in _z.namelist():
            if not _n.lower().endswith((".bat", ".cmd")):
                continue
            _b = _z.read(_n)
            if b"\r\n" not in _b:
                _bat_bad.append((_n, "整份没有 CRLF（LF 换行）"))
            elif _b.replace(b"\r\n", b"").count(b"\n") > 0:
                _bat_bad.append((_n, "CRLF/LF 混排"))
    if _bat_bad:
        for _n, _why in _bat_bad:
            log(f"  ❌ 批处理换行符错误: {_n}  ← {_why}")
        sys.exit("❌ 打包自检失败：*.bat 必须全部是 CRLF 换行"
                 "（LF 会导致客户双击闪退）")
    log("  ✅ 批处理换行符检查通过（全部 CRLF）")

    if _leak:
        for _n, _why in _leak[:10]:
            log(f"  ❌ 分享包里发现敏感文件: {_n}  ← {_why}")
        sys.exit("❌ 打包自检失败：分享包内不允许出现授权/配置/日志文件")
    # ★★★ v2.2.8：文本内容扫描 —— 包内说明文档不得含完整授权码
    #
    #   事故（2026-10-23）：usage_instructions_v20.txt 的"格式示例"
    #   贴的是一个**真实可用**的授权码（tier=1000），
    #   v2.2.2~v2.2.7 所有发出的 zip 里都带着它。
    import re as _re
    _LIC_RX = _re.compile(rb"SPHDL-[0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4}-"
                          rb"[0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4}")
    _txt_leak = []
    with zipfile.ZipFile(zip_path) as _z:
        for _n in _z.namelist():
            if not _n.lower().endswith((".txt", ".md", ".json", ".bat", ".ini")):
                continue
            try:
                _data = _z.read(_n)
            except Exception:
                continue
            for _m in _LIC_RX.finditer(_data):
                _code = _m.group(0).decode("ascii", "replace")
                # 全 0 是文档里的格式示例，允许
                if set(_code.replace("SPHDL-", "").replace("-", "")) == {"0"}:
                    continue
                _txt_leak.append((_n, _code))
    if _txt_leak:
        for _n, _c in _txt_leak[:10]:
            log(f"  ❌ 包内文本含完整授权码: {_n}  →  {_c}")
        log("     （格式示例请用全 0：SPHDL-0000-0000-0000-0000-0000-0000）")
        sys.exit("❌ 打包自检失败：分享包内的文本不得出现真实授权码")
    log("  ✅ 分享包自检通过：无 config.json / records.json / 密钥 / 日志 / 授权码")
    log(f"  ✅ zip 完成: {zip_path.stat().st_size / 1048576:.1f} MB")
    log(f"  sha256: {sha}")
    return zip_path


def _lic_key_matches_secret() -> bool:
    """校验 sphdl/_lic_key.py 的内容是否**当前**与 .license_secret 一致。

    ★ v3.4.10（2026-11-16 踩坑）：本仓库有一批测试会临时改写
      `sphdl/_lic_key.py`（写入自造密钥），跑完再 unlink 复原。
      如果这时正好在发版构建，PyInstaller 分析阶段读到的就是**假密钥或被删的文件**，
      打出来的 exe 授权功能全废（本次实测：构建日志出现
      「授权密钥: 缺失 ❌ / 构建未注入 sphdl/_lic_key.py」）。
      冻结自检把它拦住了（包没发出去），但报错信息指向"密钥未注入"，很容易误判。
      这里补一条明确的一致性校验，命中时直接说清是哪个文件被别人改写了。
    """
    try:
        secret = bytes.fromhex(LIC_KEY_SRC.read_text(encoding="utf-8").strip())
        from sphdl import license as _lic
        want = list(_lic.obfuscate(secret))
        txt = LIC_KEY_FILE.read_text(encoding="utf-8")
        m = re.search(r"K\s*=\s*bytes\(\[([0-9,\s]+)\]\)", txt)
        if not m:
            return False
        got = [int(x) for x in m.group(1).split(",") if x.strip()]
        return got == want
    except Exception:
        return False


def inject_license_key() -> bool:
    """把 .license_secret 混淆后写入 sphdl/_lic_key.py；返回是否注入成功。"""
    if not LIC_KEY_SRC.exists():
        return False
    try:
        secret = bytes.fromhex(LIC_KEY_SRC.read_text(encoding="utf-8").strip())
    except Exception as e:
        sys.exit(f"❌ {LIC_KEY_SRC} 内容非法（应为 hex）: {e}")
    if len(secret) < 16:
        sys.exit(f"❌ {LIC_KEY_SRC} 太短（≥16 字节，建议 32 字节）")
    sys.path.insert(0, str(ROOT))
    from sphdl import license as lic
    blob = lic.obfuscate(secret)
    LIC_KEY_FILE.write_text(
        '"""构建期注入的授权校验密钥（不入库；release.py 由 .license_secret 生成）。"""\n\n'
        "K = bytes([" + ", ".join(str(b) for b in blob) + "])\n",
        encoding="utf-8")
    log(f"🔑 授权密钥已注入 → {LIC_KEY_FILE.relative_to(ROOT)}")
    if not _lic_key_matches_secret():
        sys.exit("❌ 密钥写入后校验不一致（磁盘写入异常？）—— 中止构建")
    return True


def cleanup_license_key():
    """删除构建期注入的校验密钥（仓库里不能留）。"""
    if LIC_KEY_FILE.exists():
        LIC_KEY_FILE.unlink()
        log(f"🧹 已清理 {LIC_KEY_FILE.relative_to(ROOT)}")


def lic_label(n) -> str:
    """档位展示名（与 config.MAX_RECORDS_LABELS 一致：轻量/标准/旗舰/至尊）。"""
    from sphdl import config as _cfg
    return _cfg.label_of(500 if n is None else n)


def verify_license_in_frozen(out_dir: Path, expect: bool = True):
    """构建后验证：冻结包内授权密钥已注入（否则发出去的包所有授权码都无效）。"""
    exe = out_dir / "多平台视频下载器.exe"
    log("🧪 授权自检: exe --selftest-license")
    r = subprocess.run([str(exe), "--selftest-license"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=120)
    out = (r.stdout or "") + (r.stderr or "")
    if not expect:
        log("  ℹ️  --no-license 构建，跳过授权自检")
        return
    if "ALL PASS" not in out:
        sys.exit(f"❌ 冻结包授权自检未通过（密钥未注入或实现异常）：\n{out[-800:]}")
    log("  ✅ 授权自检通过（密钥已注入，4 档往返一致）")


def write_edition_lock(locked, default_records=None):
    """构建前写入 sphdl/_edition.py。

    locked=None → 未锁档（档位由授权码决定）；default_records → 未授权默认档。
    返回原文本以便还原。
    """
    original = EDITION_FILE.read_text(encoding="utf-8")
    body = ('"""构建期档位配置（由 release.py 生成；仓库默认为未锁档 + 默认 500）。"""\n\n'
            f"LOCKED_MAX_RECORDS = {'None' if locked is None else int(locked)}\n"
            "DEFAULT_MAX_RECORDS_OVERRIDE = "
            f"{'None' if default_records is None else int(default_records)}\n")
    EDITION_FILE.write_text(body, encoding="utf-8")
    return original


def restore_edition(original: str):
    EDITION_FILE.write_text(original, encoding="utf-8")


def build_one_edition(v: tuple, force: bool, locked, args,
                      default_records=None) -> Path:
    """构建一个版本。

    locked=None → 通用版：未授权默认档 default_records（默认 500），
                  客户端凭授权码解锁 500/1000/2000/20000
    locked=N    → 预置版：档位写死 N，界面隐藏授权入口
    """
    sfx = "" if locked is None else "-" + EDITION_SUFFIX[locked]
    tag_txt = (f"通用版（授权码解锁；未授权默认档 {lic_label(default_records)}）"
               if locked is None else f"{EDITION_SUFFIX[locked]}（预置锁档）")
    log(f"\n{'=' * 62}\n🏷️  构建: {tag_txt}\n{'=' * 62}")
    if not args.no_license and not LIC_KEY_SRC.exists():
        sys.exit("❌ 未找到 .license_secret —— 授权码功能将不可用。\n"
                 "   先运行: python tools/license_tool.py init\n"
                 "   或加 --no-license 构建一个不含授权功能的包")
    original = write_edition_lock(locked, default_records)
    try:
        if not args.no_license:
            inject_license_key()
        out_dir = build_frozen(v, force, sfx,
                               dist_suffix=getattr(args, "dist_suffix", "") or "")
        verify_frozen(out_dir)
        verify_license_in_frozen(out_dir, expect=not args.no_license)
        # ★ v3.4.10：再确认构建期间没有别的进程改写/删掉密钥文件
        #   （实测：并行跑测试会 unlink sphdl/_lic_key.py，PyInstaller 打包时
        #    正好读不到 → exe 里没有密钥。若不提前说清，报错只会指向"未注入"）
        if not args.no_license and not _lic_key_matches_secret():
            sys.exit("❌ 构建期间 sphdl/_lic_key.py 被其他进程改写或删除"
                     "（常见原因：同时跑了会临时改密钥的测试）。\n"
                     "   请单独重跑构建，不要与测试并行。")
        stage_usage_instructions(out_dir, v)
        stage_ca_sop(out_dir)             # ★ v2.2.19 SOP PDF 随包
        stage_user_scripts(out_dir)
        pii_scan(out_dir)
        zip_path = make_share_zip(v, out_dir, force, sfx,
                                  dist_suffix=getattr(args, "dist_suffix", "") or "")
    finally:
        restore_edition(original)
        cleanup_license_key()
    log(f"  ✅ 完成: {tag_txt} → {zip_path.name}")
    return zip_path


def commit_and_tag(v: tuple, note: str):
    ver = f"{v[0]}.{v[1]}.{v[2]}"
    run(["git", "add", "-u"])
    # ★ v3.2.0 修复：`git add -u` 只暂存**已跟踪**文件的改动，
    #   本次新增的模块（bilibili.py / bilibili_store.py / bilibili_ui.py）
    #   全被漏在提交外 —— 产物 exe 是完整的（PyInstaller 直接读磁盘），
    #   但仓库缺代码，别人 clone 下来跑不起来，tag 也就成了假的。
    #
    #   ⚠️ 这里**绝对不能用 `git add -A`**：
    #   `.gitignore` 里只有单层的 `dist/*`，它匹配不到
    #   `dist/v3.2.0/多平台视频下载器/...` 这种二级路径，
    #   -A 会把几百 MB 构建产物一起送进库（2026-10-16 已经翻过同样的车）。
    #   所以按「源码后缀白名单」逐个补，宁可多写几行。
    # ★ v3.4.14：白名单里要带 `*.spec`。
    #   改名那天 spec 跟着改了名（旧文件删除 + 新文件新增），旧文件被 `-u`
    #   记成 deleted，**新文件却没人 add** —— 提交里只有"删掉旧 spec"，
    #   构建照样能跑（PyInstaller 直接读磁盘），但别人 clone 下来没 spec，
    #   打不了包。同 v3.2.0 那次漏新增模块是一类问题。
    for _pat in ("sphdl/*.py", "tests/*.py", "docs/*.md", "*.md", "*.spec"):
        run(["git", "add", _pat])
    run(["git", "add", str(PKG), str(CHANGELOG), str(ROOT / "release.py"),
         str(ROOT / ".gitignore"), str(ROOT / "README.md")])
    if git("diff", "--cached", "--quiet").returncode == 0:
        log("ℹ️  无暂存变更，跳过提交")
    else:
        msg = f"release v{ver}"
        if note:
            msg += f": {note}"
        run(["git", "commit", "-m", msg])
    # tag 必须指向包含本次版本号的提交：已存在（可能指向旧提交）则删除重建
    if git("tag", "-l", f"v{ver}").stdout.strip():
        run(["git", "tag", "-d", f"v{ver}"])
    run(["git", "tag", "-a", f"v{ver}", "-m", f"v{ver}"])
    log(f"  ✅ 已提交并打 tag v{ver}")


def main():
    ap = argparse.ArgumentParser(description="sphdl 自动发布脚本")
    ap.add_argument("--major", action="store_true")
    ap.add_argument("--minor", action="store_true")
    ap.add_argument("--patch", action="store_true")
    ap.add_argument("--no-bump", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dist-suffix", default="",
                    help="输出目录/包名后缀，如 '-b2' → dist/v2.0.19-b2/ 与 "
                         "多平台视频下载器-v2.0.19-b2-win64-portable.zip。\n"
                         "用于同版本号重复构建时避开被锁住的旧目录"
                         "（Windows 上杀软/残留句柄常锁住 dist 里的文件）")
    ap.add_argument("--no-commit", action="store_true")
    # ★ v2.2.10：跳过「同步 CHANGELOG 到发码后台」（离线/没网时用）
    ap.add_argument("--no-sync-changelog", action="store_true",
                    help="不把 CHANGELOG 同步到 VPS 发码后台")
    ap.add_argument("--note", default="")
    ap.add_argument("--max-records", default=None, choices=sorted(EDITION_CLI),
                    help="预置锁档构建：档位写死（500/1000/2000/20000）")
    ap.add_argument("--default-records", default=None,
                    help="通用版未授权默认档位（如 100 做试用版；默认 500）")
    ap.add_argument("--no-license", action="store_true",
                    help="不注入授权密钥（构建无授权功能的包）")
    ap.add_argument("--all-editions", action="store_true",
                    help="一次性构建 500/1000/2000/无限 四个锁档版本")
    ap.add_argument("--commit", action="store_true",
                    help="锁档构建时也执行 git 提交 + 打 tag")
    args = ap.parse_args()

    level = "patch"
    if args.major:
        level = "major"
    elif args.minor:
        level = "minor"
    elif args.patch:
        level = "patch"

    ver = read_version()
    tag = last_tag()
    changes = has_changes_since(tag)
    log(f"当前版本: {ver[0]}.{ver[1]}.{ver[2]} | 上个 tag: {tag or '(无)'} "
        f"| 有变化: {changes}")
    if args.no_bump:
        new = ver
    elif args.major or args.minor or args.patch:
        new = bump(ver, level)
    elif changes:
        new = bump(ver, "patch")
        log(f"🔢 检测到变化，自动升补丁版 → {new[0]}.{new[1]}.{new[2]}")
    else:
        new = ver

    if new != ver:
        write_version(new)
        log(f"✏️  __version__: {ver[0]}.{ver[1]}.{ver[2]} → "
            f"{new[0]}.{new[1]}.{new[2]}")
    ensure_changelog_section(new, args.note.strip())

    # 档位版本构建（v2.0.17）
    #   --all-editions / --max-records → 预置锁档的版本（默认不提交/打 tag）
    #   无参数 → 通用版（授权码解锁；未授权默认档 --default-records 或 500）
    if args.all_editions or args.max_records is not None:
        locked_list = ([500, 1000, 2000, 20000] if args.all_editions
                       else [EDITION_CLI[args.max_records]])
        zips = [build_one_edition(new, args.force, locked, args)
                for locked in locked_list]
        if args.commit and not args.no_commit:
            commit_and_tag(new, args.note.strip())
        log(f"\n🎉 档位版本构建完成: v{new[0]}.{new[1]}.{new[2]} 共 {len(zips)} 个")
        for zp in zips:
            log(f"  · {zp.relative_to(ROOT)}")
        return

    default_records = (None if args.default_records is None
                       else EDITION_CLI.get(str(args.default_records).lower(),
                                            args.default_records))
    zip_path = build_one_edition(new, args.force, None, args, default_records)

    if not args.no_commit:
        commit_and_tag(new, args.note.strip())
    # ★★★ v2.3.2：README 版本号漂移检查（已连续踩 6 次）
    #
    #   每次发版后两份 README 都会指向旧版本号，而这是**必然**漂移
    #   （不是偶发疏忽）。所以改成自动检查 + 自动修正提示。
    #   两份都要查：仓库外的 ../README.md 和仓库内的 README.md。
    try:
        _ver = f"v{new[0]}.{new[1]}.{new[2]}"
        _stale = []
        for _rd in (ROOT / "README.md", ROOT.parent / "README.md"):
            if not _rd.exists():
                continue
            _t = _rd.read_text(encoding="utf-8", errors="replace")
            _found = re.findall(
                r"多平台视频下载器-(v[\d.]+)[a-z0-9-]*\.zip", _t)
            _old = sorted({v for v in _found if v != _ver})
            if _old:
                _stale.append((_rd, _old))
        if _stale:
            log("  ⚠ README 版本号漂移（请手工修正，或在下次发版前改好）：")
            for _rd, _old in _stale:
                log(f"     {_rd}: 引用 {', '.join(_old)} → 应为 {_ver}")
        else:
            log("  ✅ README 版本号已对齐")
    except Exception as _e:                       # noqa: BLE001
        log(f"  ⚠ README 检查跳过: {_e}")

    log(f"\n🎉 发布完成: v{new[0]}.{new[1]}.{new[2]}")
    log(f"  构建: dist/v{new[0]}.{new[1]}.{new[2]}/")
    log(f"  分享: dist/{ZIP_PREFIX}{new[0]}.{new[1]}.{new[2]}{ZIP_SUFFIX}")

    # ★★★ v2.2.10：把 CHANGELOG 同步到发码后台
    #
    #   为什么要有（2026-10-23）：
    #     发码后台的「版本更新要点」是从 VPS 上的
    #     /opt/sphdl-admin/data/CHANGELOG.md 里提取的。
    #     此前靠手工 scp，**发版时很容易忘** ——
    #     结果 v2.2.8 / v2.2.9 上线后后台显示「暂无更新要点」。
    #     现在发完版自动 scp，并重启服务让缓存失效。
    #
    #   失败不阻断发版（网络问题不该让打包白跑），只提示手工补。
    if not getattr(args, "no_sync_changelog", False):
        try:
            r = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=8", "vps-aliyun",
                 "sudo tee /opt/sphdl-admin/data/CHANGELOG.md >/dev/null "
                 "&& sudo systemctl restart sphdl-admin && echo SYNCED"],
                input=CHANGELOG.read_text(encoding="utf-8"),
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90)
            if "SYNCED" in (r.stdout or ""):
                log("  ✅ 更新要点已同步到发码后台（VPS CHANGELOG）")
            else:
                _e = (r.stderr or r.stdout or "").strip()[:100]
                log(f"  ⚠️ 更新要点同步失败（发版不受影响）：{_e}")
                log("     手工补：scp CHANGELOG.md vps-aliyun:/tmp/ && "
                    "ssh vps-aliyun 'sudo cp /tmp/CHANGELOG.md "
                    "/opt/sphdl-admin/data/ && sudo systemctl restart sphdl-admin'")
        except Exception as _e:                      # noqa: BLE001
            log(f"  ⚠️ 更新要点同步异常（发版不受影响）：{str(_e)[:80]}")
            log("     后台会显示「暂无更新要点」，可手工 scp CHANGELOG.md 补救")


if __name__ == "__main__":
    main()
