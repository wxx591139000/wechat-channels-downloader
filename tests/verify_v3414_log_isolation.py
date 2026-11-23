#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3.4.15 守卫：测试进程的日志绝不能写进生产日志文件。

为什么要有这条：
  tests/verify_v3411_slowlink.py 为了验证「慢流/上游失败」诊断，会造一条假流
  `finder.video.qq.com → ConnectionResetError: upstream timeout` 交给真实 addon。
  而真实 logger 原来**无条件**写 logs/sphdl.log —— 于是运行中程序的日志里
  会凭空出现带**当前时间戳**的「视频 CDN 连接失败」。

  实测代价：2026-11-23 复查客户「抓不到视频」时，就是被这几行假故障带偏，
  差点去改网络层（真机 finder.video.qq.com 只有 A 记录，TCP 31ms / TLS 190ms
  完全正常）。这类「自己污染的日志污染自己的判断」只能靠落盘隔离根治。

本测试断言：
  ① 入口脚本在 tests/ 下 → 日志落系统临时目录，不落生产目录
  ② 生产日志文件（存在时）大小与 mtime 不被本进程改动
  ③ SPHDL_LOG_DIR 能改写日志目录（排障导出用）
  ④ 非测试入口（普通路径）仍然落应用目录 logs/（生产行为不能变）

跑法（在 sphdl/ 下）：../.venv/Scripts/python.exe tests/verify_v3414_log_isolation.py
"""
import os
import subprocess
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


PROD_LOG = ROOT / "logs" / "sphdl.log"


def prod_state():
    try:
        st = PROD_LOG.stat()
        return (st.st_size, st.st_mtime)
    except OSError:
        return None


def main():
    from sphdl.config import BASE_DIR
    from sphdl.logger import _log_dir, logger

    before = prod_state()

    print("== A. 本脚本就在 tests/ 下：日志必须改道 ==")
    tmpdir = Path(tempfile.gettempdir()) / "sphdl-test-logs"
    check("A1 日志路径落在系统临时目录",
          str(tmpdir) in logger._log_path, logger._log_path)
    check("A2 日志路径 != 生产路径",
          Path(logger._log_path) != PROD_LOG, str(Path(logger._log_path).relative_to(tmpdir.parent)) if str(tmpdir) in logger._log_path else logger._log_path)

    # 真写一行，验证「写了也不会碰生产文件」
    logger.info("【守卫测试】这行必须只落在临时日志里")
    logger.warn("【守卫测试】这条带 ⚠️ 的也一样")
    after = prod_state()
    check("A3 写完日志后生产日志未被改动", before == after,
          f"before={before} after={after}")
    tlog = Path(logger._log_path)
    check("A4 临时日志里确实收到了这两行",
          tlog.exists() and "【守卫测试】" in tlog.read_text(encoding="utf-8",
                                                             errors="replace"))
    check("A5 临时日志抬头标注了「日志目录被改写」",
          "日志目录被改写" in tlog.read_text(encoding="utf-8", errors="replace"))

    print("\n== B. SPHDL_LOG_DIR 覆盖（排障导出） ==")
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ, SPHDL_LOG_DIR=td)
        code = (
            "import sys; sys.path.insert(0, r'%s');\n"
            "from sphdl.logger import logger;\n"
            "logger.info('export-probe');\n"
            "print(logger._log_path)\n" % str(ROOT)
        )
        p = subprocess.run([sys.executable, "-c", code], env=env,
                           capture_output=True, text=True, timeout=120)
        out = (p.stdout or "").strip().splitlines()
        got = out[-1] if out else ""
        check("B1 子进程日志路径跟随 SPHDL_LOG_DIR",
              got.startswith(td), got or p.stderr[-120:])
        check("B2 导出的文件里能读到内容",
              (Path(td) / "sphdl.log").exists()
              and "export-probe" in (Path(td) / "sphdl.log").read_text(
                  encoding="utf-8", errors="replace"))

    print("\n== C. 生产入口行为不变（不能为了测试把生产也改道） ==")
    check("C1 本进程 _log_dir 被改道（前置条件成立）",
          _log_dir(BASE_DIR) != BASE_DIR / "logs", str(_log_dir(BASE_DIR)))
    # 负例必须真跑：在一个「不在 tests/ 下」的入口里调用 _log_dir。
    # 只用 -c（argv[0]="-c"）算，不落盘，绝不碰生产日志。
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "app_entry.py"
        script.write_text(
            "import sys\n"
            f"sys.path.insert(0, r'{ROOT}')\n"
            "from sphdl.config import BASE_DIR\n"
            "from sphdl.logger import _log_dir\n"
            "print(_log_dir(BASE_DIR))\n", encoding="utf-8")
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120)
        got = (p.stdout or "").strip().splitlines()
        got = got[-1] if got else ""
        check("C2 非 tests/ 入口 → 仍落应用目录 logs/",
              Path(got) == BASE_DIR / "logs", got or p.stderr[-120:])

    bad = [n for n, ok, _ in RESULTS if not ok]
    print("\n" + "=" * 58)
    print(f"共 {len(RESULTS)} 项：通过 {len(RESULTS) - len(bad)}，失败 {len(bad)}")
    print("全部通过 ✅" if not bad else "有失败 ❌")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
