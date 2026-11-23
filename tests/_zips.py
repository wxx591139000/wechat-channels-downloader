"""按**版本号**挑最新的分享包，不依赖文件名排序。

★ 为什么必须有这个模块（P79）：
  早期几个测试都写 `sorted((ROOT/"dist").glob("*.zip"))[-1]` —— 靠文件名字典序
  取"最后一个"，默认"名字越大 = 版本越新"。这个假设在**改名**当天就破了：

      旧包 微信视频号下载器-v3.4.12-...zip
      新包 多平台视频下载器-v3.4.13-...zip

  中文按码位排序，"多"(U+591A) < "微"(U+5FAE)，于是**新包排在前面**，
  `zips[-1]` 拿到的是上一版的旧包。测试继续对旧包做校验、还全绿 ——
  等于新包**一次都没被检查过**，而且没有任何报错。
  （本次就是这样：改了名之后 verify_zip_clean_for_new_pc 直接
   FileNotFoundError 才暴露；如果新旧包内部目录名恰好相同，它就静默通过了。）

  所以：取版本必须解析 `vX.Y.Z` 数字比较，且**只认带版本号的文件名**，
  避免把 `_aborted_*` 这类半成品也算进来。
"""
import re
from pathlib import Path

_RX = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def version_of(path) -> tuple:
    """从文件名里取 (major, minor, patch)；没有版本号的返回 (0,0,0)。"""
    m = _RX.search(Path(path).name)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def all_zips(root, pattern: str = "*.zip") -> list:
    """dist 下所有**带版本号**的分享包，按版本升序。"""
    dist = Path(root) / "dist"
    if not dist.is_dir():
        return []
    items = [p for p in dist.glob(pattern)
             if p.is_file() and _RX.search(p.name)]
    return sorted(items, key=version_of)


def latest_zip(root, pattern: str = "*.zip"):
    """版本号最大的那个包；没有则 None。"""
    zs = all_zips(root, pattern)
    return zs[-1] if zs else None
