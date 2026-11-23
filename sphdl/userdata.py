"""用户数据目录解析 + 跨版本自动迁移（v2.2.5）。

═══ 为什么需要（2026-10-23 真实事故）═══

客户报障：「为何我换新版本 2.2.4 时，之前授权好的视频号与公众号授权没了」

排查：
```
dist/v2.2.2/多平台视频下载器/config.json   授权码 1 个（视频号）
dist/v2.2.3/多平台视频下载器/config.json   授权码 2 个（视频号+公众号）
dist/v2.2.4/多平台视频下载器/config.json   授权码 0 个   ← 新目录，空的
```

根因：`BASE_DIR = exe 所在目录`（便携布局），
每发一个新版客户解压到**新文件夹** → `config.json` 从头开始 →
授权码、列表、设置全没了。客户得重新贴一遍授权码，体验极差。

═══ 做法 ═══

配置与记录改存**用户级目录**（`%LOCALAPPDATA%\\sphdl`），
换版本目录后自动沿用。首次启动时按顺序找旧数据并迁移：

  ① 用户级已有 → 直接用（常态）
  ② 程序目录有 config.json → 迁移过去（老用户首次升级）
  ③ 相邻版本目录里有授权码最多的 config.json → 迁移（跨版本升级）
  ④ 都没有 → 用空的

★ 下载目录（downloads/）**保持跟 exe 放一起** —— 视频文件体积大，
  不该塞进系统盘；只把"小而重要"的配置/列表搬到用户级。

★ 可用环境变量 `SPHDL_DATA_DIR` 覆盖（做绿色便携版或调试时用）。
"""

import json
import os
import shutil
import sys
from pathlib import Path

# ★ v3.4.13 修复：这里原本**没有**导入 logger，但下面 _resolve_inner 的
#   「来源不在程序目录 → 保留授权码」分支里写了 logger.debug(...)。
#   那个分支正是「客户把新版本解到另一个文件夹、从相邻旧目录继承设置」的
#   唯一路径，一走就 NameError；而 resolve() 外层是 `except Exception: 退回程序目录`，
#   异常被静默吞掉 → 客户升级后设置/授权全不继承，日志里一个字都没有。
#   logger 只用标准库、无内部依赖，导入安全。
from .logger import logger

APP_DIR_NAME = "sphdl"
ENV_OVERRIDE = "SPHDL_DATA_DIR"

_MIGRATED = {}          # 本进程内缓存解析结果，避免重复扫描


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """程序所在目录（exe 目录 / 开发时的项目根）。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def user_dir() -> Path:
    """用户级数据目录。

    - 开发模式：不折腾，仍用项目目录（避免污染本机 %LOCALAPPDATA%）
    - 冻结模式：%LOCALAPPDATA%\\sphdl，换版本目录不丢
    - 环境变量 SPHDL_DATA_DIR 优先（便携/调试）
    """
    env = (os.environ.get(ENV_OVERRIDE) or "").strip()
    if env:
        p = Path(env)
        return p if p.is_absolute() else (app_dir() / p).resolve()
    if not is_frozen():
        return app_dir()
    base = (os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
            or "").strip()
    if base:
        return Path(base) / APP_DIR_NAME
    return app_dir()          # 极端情况兜底：还是放程序目录


def _license_count(cfg_path: Path) -> int:
    """配置里有多少个授权码（用于挑选"最有价值"的旧配置）。

    ★ 必须容错：这个函数会被拿去给 records.json 排序（那是 **JSON 数组**），
      原来直接 `d.get(...)` → `AttributeError: 'list' object has no attribute 'get'`
      → 客户 v2.2.5 启动即崩（2026-10-23 事故）。
      任何非 dict 的 JSON 一律返回 0，绝不抛。
    """
    try:
        d = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if not isinstance(d, dict):
        return 0            # records.json 是 list；其他脏数据同理
    try:
        lic = d.get("license_codes")
        if isinstance(lic, dict):
            return sum(1 for v in lic.values() if v)
        # 兼容单码的极老版本
        return 1 if d.get("license_code") else 0
    except Exception:
        return 0


def _record_value(path: Path) -> int:
    """records.json 的"价值"：记录条数（列表越长越值得迁移）。"""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    if isinstance(d, list):
        return len(d)
    if isinstance(d, dict):
        # 极老版本可能存成 {"items": [...]}
        items = d.get("items")
        return len(items) if isinstance(items, list) else 0
    return 0


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except Exception:
        return 0.0


def find_previous(fname: str, start: Path) -> Path:
    """在相邻的版本目录里找 fname，挑「授权码最多 → 最新」的那份。

    目录形态（客户常见）：dist/<版本>/多平台视频下载器/config.json
    所以从 start 往上找 2 层，扫 ``*/fname`` 和 ``*/*/fname``。
    """
    start = start.resolve()
    seen = set()
    cands = []
    for depth in (1, 2):
        base = start
        for _ in range(depth):
            base = base.parent
        if not base or not base.is_dir():
            continue
        try:
            patterns = (f"*/{fname}", f"*/*/{fname}", f"*/*/*/{fname}")
            for pat in patterns:
                for p in base.glob(pat):
                    try:
                        rp = p.resolve()
                    except Exception:
                        continue
                    if rp in seen or not rp.is_file():
                        continue
                    # 跳过自己这棵目录
                    try:
                        rp.relative_to(start)
                        continue
                    except Exception:
                        pass
                    seen.add(rp)
                    cands.append(rp)
        except Exception:
            continue
    if not cands:
        return None
    # ★ v2.2.6：按文件名选对应的"价值"算法
    #   config.json → 授权码个数；records.json → 记录条数
    #   原来两种情况都用 _license_count，records.json 是 list 会崩。
    if fname.startswith("records"):
        key = lambda p: (_record_value(p), _mtime(p))       # noqa: E731
    else:
        key = lambda p: (_license_count(p), _mtime(p))      # noqa: E731
    try:
        cands.sort(key=key, reverse=True)
    except Exception:
        # 排序出任何意外都不要让程序起不来 —— 退回按修改时间
        try:
            cands.sort(key=_mtime, reverse=True)
        except Exception:
            pass
    return cands[0]


def resolve(fname: str) -> Path:
    """返回该数据文件应使用的路径，必要时把旧数据迁移过来。

    fname: "config.json" / "records.json"

    ★★★ 授权继承规则（用户明确要求，2026-10-23）★★★

      「后续压缩包分享给别人时，默认不能有授权。
        只能是对方电脑装过授权，更换新版本时继承电脑里已有的授权。」

    所以 config.json（含授权码）**只在"本机已经授权过"时才沿用**：
      · 来源只有一处 —— 用户级目录 %LOCALAPPDATA%\\sphdl\\config.json
      · 程序目录 / 相邻版本目录里的 config.json **一律不迁移授权**

    为什么必须这么严：打包时若误把开发机的 config.json 带进 zip，
    别人拿到压缩包就白得授权（旧逻辑真会这么干，已实测复现）。

    ★ 列表（records.json）不属于授权，可以从程序目录迁移 ——
      老客户升级时保住他已抓的清单，不涉及权限。

    ★ 整个函数包 try：任何异常都回退程序目录，绝不因迁移失败让程序打不开。
    """
    if fname in _MIGRATED:
        return _MIGRATED[fname]
    try:
        return _resolve_inner(fname)
    except Exception:
        # ★ v3.4.13：这里原来**静默**退回程序目录。
        #   代价是「迁移逻辑写错」这种问题永远看不见 —— 客户升级后授权/设置
        #   不继承，日志干净得像没事发生（本次 logger 未导入的 NameError
        #   就这样藏了好几个版本）。现在至少留一条 warn，客服能查到原因。
        fallback = app_dir() / fname
        _MIGRATED[fname] = fallback
        try:
            logger.warn(f"数据迁移失败，退回程序目录：{fname} → {fallback}"
                        f"（{type(sys.exc_info()[1]).__name__}: "
                        f"{sys.exc_info()[1]}）")
        except Exception:                                # noqa: BLE001
            pass
        return fallback


def _is_license_file(fname: str) -> bool:
    return fname.startswith("config")


def _sanitize_license(path: Path) -> bool:
    """把配置里的授权码清空（保留其他设置）。返回是否改动过。

    ★ 用途：程序目录里的 config.json 可能带着开发机/打包机的授权，
      迁移到用户级之前必须清掉，否则等于把授权送出去。
      设置项（下载目录/开关等）保留，客户少配一遍。
    """
    try:
        if not path.exists():
            return False
        d = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            return False
        changed = False
        if d.get("license_codes"):
            d["license_codes"] = {}
            changed = True
        if d.get("license_code"):
            d.pop("license_code", None)
            changed = True
        if changed:
            try:
                path.write_text(json.dumps(d, ensure_ascii=False, indent=1),
                                encoding="utf-8")
            except Exception:
                return False
        return changed
    except Exception:
        return False


def _resolve_inner(fname: str) -> Path:
    uhome = user_dir()
    target = uhome / fname

    # ① 用户级已有 → 直接用（唯一合法的授权来源）
    if target.exists():
        _MIGRATED[fname] = target
        return target

    try:
        uhome.mkdir(parents=True, exist_ok=True)
    except Exception:
        # 建不了目录（权限/只读盘）→ 退回程序目录，别把程序弄挂
        _MIGRATED[fname] = app_dir() / fname
        return _MIGRATED[fname]

    is_lic = _is_license_file(fname)

    # ===== config.json（含授权）=====
    # ★ 只搬「设置项」，授权一律清空 —— 保证分享出去的包不含授权
    if is_lic:
        src = None
        same = app_dir() / fname
        if same.exists() and same.resolve() != target.resolve():
            src = same
        if src is None:
            try:
                src = find_previous(fname, app_dir())
            except Exception:
                src = None
        if src is not None:
            try:
                shutil.copy2(src, target)
            except Exception:
                _MIGRATED[fname] = src
                return src
            # ★★★ v2.9.7 修复（客户报障：每次换新版本授权信息都会丢失）★★★
            #
            #   原代码在这里无脑调用 _sanitize_license(target)，
            #   把**刚从旧配置复制过来的授权码清空**了。
            #   结果：客户每换一版就要重新激活一次（已售客户体验事故）。
            #
            #   为什么要区分两种情况：
            #
            #   ① src 在【程序目录】里（打包机带出来的配置）
            #      → 必须清（那是开发机的授权，不能送给客户）
            #      → 这才是 _sanitize_license 的原始设计意图
            #
            #   ② src 在【用户数据目录】里（客户自己激活的记录，
            #      或旧版本的用户数据）
            #      → **绝不能清**，那正是要保留的客户授权
            #
            #   ★★★ v3.4.13 修正判断依据 ★★★
            #
            #   原来是「src 是否位于 app_dir() 之下」→ 清。
            #   这个判据漏了一整类：**相邻版本目录**
            #     dist/v9.9.8/多平台视频下载器/config.json
            #   它既不在 app_dir（v9.9.9/…）之下，也不在用户数据目录里，
            #   于是被当成「客户自己的数据」→ 连授权码一起继承。
            #   后果与设计相反：把别人的包（或开发机另一份目录）解压到旁边，
            #   就能白拿授权 —— 而这正是本函数 ★★★ 里写的红线。
            #
            #   正确判据：**只有**来源在用户数据目录里才保留授权；
            #   其余（程序目录 / 相邻版本目录 / 任何其它位置）一律清授权、留设置。
            #   客户「换新版本不掉授权」靠的是上面 ① ——
            #   用户级 config 已存在时直接返回，根本不走迁移。
            try:
                _under_userdir = str(src.resolve()).lower().startswith(
                    str(user_dir().resolve()).lower())
            except Exception:
                _under_userdir = False
            if _under_userdir:
                logger.debug(f"迁移 {fname}：来源在用户目录，保留授权码")
            else:
                _sanitize_license(target)
        _MIGRATED[fname] = target
        return target

    # ===== records.json（列表，不含授权）=====
    src = None
    same = app_dir() / fname
    if same.exists() and same.resolve() != target.resolve():
        src = same
    if src is None:
        try:
            src = find_previous(fname, app_dir())
        except Exception:
            src = None

    if src is not None:
        try:
            shutil.copy2(src, target)
        except Exception:
            _MIGRATED[fname] = src
            return src

    _MIGRATED[fname] = target
    return target


def migration_report() -> dict:
    """给界面用：说明本次是否发生了迁移（不迁移则返回空）。"""
    out = {}
    for fname, path in _MIGRATED.items():
        try:
            app_file = app_dir() / fname
            if path.parent != app_file.parent:
                out[fname] = str(path)
        except Exception:
            continue
    return out


def reset_for_tests():
    _MIGRATED.clear()
