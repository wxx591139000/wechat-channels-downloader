"""
sphdl GUI —— tkinter 桌面界面（零新增依赖，标准库自带）
=====================================================
功能：
  1. 嗅探引擎（本地代理）一键 启动 / 停止，可选自动设置系统代理
  2. mitmproxy CA 证书状态检测 + 一键唤起 Windows 证书安装向导
  3. 下载目录选择与持久化
  4. 视频下载列表：状态/进度实时刷新、重试、打开文件/文件夹、删除记录/文件
  5. 实时日志 + 状态栏
  6. 列表与配置持久化（records.json / config.json），重启后列表不丢

线程模型：
  - tkinter 主线程只做 UI 刷新（root.after 轮询队列）
  - 嗅探引擎在独立线程跑 asyncio 事件循环
  - 下载/解密在 Pipeline 工作线程
  - 所有跨线程 UI 更新都通过 queue.Queue 投递，绝不跨线程碰 tkinter
"""
import datetime
import json
import os
import re as _re
import platform
import queue
import subprocess
import sys
import threading
import time
import uuid
import tkinter as tk
from dataclasses import dataclass, asdict, field
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter import font as tkfont


def no_md(s):
    """去掉 markdown 粗体标记（v3.4.19）。

    Tk 的 Label / Text / 消息框都不认 `**`，原样显示就是两个星号 ——
    文案里写 `**微信没有重启**` 想强调，用户看到的却是「· **微信没有重启**」。
    统一在这里收口，界面上任何地方都不该再出现字面星号。
    （说明窗口是例外：它用 Text + 字体 tag 做成**真粗体**，不需要去标记。）
    """
    return s.replace("**", "") if isinstance(s, str) and "**" in s else s


def Lbl(parent, **kw):
    """`tk.Label` 的薄包装：去掉粗体标记再交给 Tk。

    全包 68 处 `tk.Label` 统一走这里，避免「新加的弹窗忘了处理」。
    想真加粗得用 Text + 字体 tag（「用户使用说明」窗口已这么做）。
    """
    if "text" in kw:
        kw["text"] = no_md(kw["text"])
    return tk.Label(parent, **kw)


class _MsgBox:
    """messagebox 的包装：发出去之前去掉粗体标记。

    Windows 消息框把 `**` 原样画出来，弹窗里出现星号比不加粗更难看。
    只包装带文本的函数，其余属性原样透传。
    """

    _TEXT_FNS = ("showinfo", "showwarning", "showerror", "askyesno",
                 "askquestion", "askokcancel", "askretrycancel",
                 "askyesnocancel")

    def __getattr__(self, name):
        fn = getattr(messagebox, name)
        if name not in self._TEXT_FNS:
            return fn

        def _call(*args, **kw):
            args = tuple(no_md(x) for x in args)
            for _k, _v in list(kw.items()):
                kw[_k] = no_md(_v)
            return fn(*args, **kw)

        return _call


mb = _MsgBox()


def insert_md(txt, text):
    """把带 `**粗体**` 的文案插进 tk.Text，并渲染成**真粗体**（v3.4.19）。

    Windows 上 "Microsoft YaHei UI" 没有独立 bold 字重（见列表区那处踩坑），
    必须显式给 `tkfont.Font(weight="bold")`；而字体对象被 GC 掉后 tag 会失效，
    所以挂在 widget 上保命。任何一步失败就退化成「去掉标记的纯文本」——
    宁可没有加粗，也不能让用户看到字面星号。
    """
    txt.delete("1.0", "end")
    try:
        _f = tkfont.Font(family="Microsoft YaHei UI", size=10, weight="bold")
        txt._md_bold_font = _f                 # 防 GC（tag 只存字体名）
        txt.tag_configure("md_b", font=_f)
        for _i, _seg in enumerate(text.split("**")):
            if _seg:
                txt.insert("end", _seg, ("md_b",) if _i % 2 else ())
        return True
    except Exception:                          # noqa: BLE001
        txt.delete("1.0", "end")
        txt.insert("end", no_md(text))
        return False

# 应用主目录（开发=sphdl/，冻结打包=exe 所在目录 → 便携布局）
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from sphdl import config, license as lic, __version__   # noqa: E402
from sphdl.entities import VideoData           # noqa: E402
from sphdl.dedup import aliases_of, max_stats, short_id  # noqa: E402
from sphdl.logger import logger                # noqa: E402
from sphdl.pipeline import Pipeline            # noqa: E402
from sphdl.addon import SphAddon               # noqa: E402
from sphdl.proxy_manager import ProxyManager, restore_proxy   # noqa: E402
from sphdl.downloader import format_size       # noqa: E402
from sphdl import userdata                     # noqa: E402
from sphdl.util import one_line                # noqa: E402

# ★ v2.2.5：配置与列表改存用户级目录（%LOCALAPPDATA%\sphdl），
#   换版本目录不再丢授权码 —— 客户解压新版的常见操作不再清空授权。
#
#   事故背景（2026-10-23）：
#     「为何我换新版本 2.2.4 时，之前授权好的视频号与公众号授权没了」
#     dist/v2.2.3 有 2 个授权码，dist/v2.2.4 有 0 个 —— 因为
#     BASE_DIR 是 exe 目录，解压到新文件夹就等于全新安装。
#
#   首次启动会自动从「程序目录」或「相邻版本目录」把旧配置搬过来，
#   所以老客户升级后授权码、列表都还在。
CONFIG_FILE = userdata.resolve("config.json")
RECORDS_FILE = userdata.resolve("records.json")

# 列表容量档位（v2.0.17）：真实档位由 AppConfig.max_records 驱动（500/1000/2000/0=不限）。
# 这里保留常量为「默认档」，仅为兼容旧引用与测试。
MAX_RECORDS = config.DEFAULT_MAX_RECORDS
MAX_RECORDS_TIERS = config.MAX_RECORDS_TIERS
MAX_RECORDS_LABELS = config.MAX_RECORDS_LABELS

STATUS_TEXT = {
    "waiting": "待下载",
    "pending": "排队中",
    "downloading": "下载中",
    "decrypting": "解密中",
    "done": "已完成 ✓",
    "failed": "失败 ✗",
    "stopped": "已停止",
}

# 表头排序（v2.0.12）：按「状态」排序时的优先级（升序=正在进行的在前）
STATUS_SORT_ORDER = {"downloading": 0, "decrypting": 1, "pending": 2,
                     "waiting": 3, "done": 4, "failed": 5, "stopped": 6}

# 内置「用户使用说明」内容（v2.0.16）：首次启动自动弹出，也可点按钮随时查看
# ★ v3.4.18：开头必须是最短 SOP（用户不看长文），后面才是细节。
GUIDE_TEXT = """\
════════ 三步上手（SOP）════════
1) 点「安装/检测」→ 按向导装好 CA 证书（只做一次，装完重启微信）
2) 点「▶ 启动嗅探」（工具会自动接管系统代理）
3) 打开微信 →「视频号」→ 播放视频；清单出现记录后勾选 → 点「⬇ 下载选中」
   （想全自动：勾上「⚙ 自动下载」，捕获即下）

下完到下载目录取 MP4；用完点「■ 停止嗅探」自动恢复网络代理。
抓不到？看文末【抓不到视频怎么查】。微信 4.2 用户先看下面这条 ↓

【新版、旧版微信都支持】工具自动识别，不用你选。
   万一播放了列表还是空的：点本窗口左下角【🔧 微信 4.2 兼容】
   → 按提示重启微信，再进视频号播放（改前自动备份，随时可还原）。

════════ 详细说明 ════════
【快速上手 · 约 2 分钟】
① 首次使用：点「安装/检测」按向导装好 CA 证书（只需一次）
② 点「▶ 启动嗅探」——会自动接管系统代理
③ 打开微信 → 视频号 → 播放/浏览视频
   ⚠ 页面若是在启动嗅探之前打开的，请【完全关闭视频号页面再重新进入】，
     让工具把捕获钩子注入页面；只刷新可能仍走缓存
④ 视频进入列表后：
   · 手动下载：选中行点「⬇ 下载选中」（可 Ctrl/Shift 多选）
   · 自动下载：勾选「⚙ 自动下载」，新捕获的视频自动排队下载
   · 整个视频号全下：点「⚡ 批量拉取」，页面自动滚动拉到底
⑤ 完成后到下载目录查看 MP4；用完点「停止嗅探」自动恢复系统代理

【小技巧】
· 鼠标悬停任意按钮/开关 2 秒，会弹出该控件的用法与注意点说明
· 「🎯 自然捕获」= 只捕获当前播放的视频+随后几条，不会整页入库
· 「列表上限」= 视频清单容量档位（由发布方授权管控）：
  · 档位共 4 档：轻量（500 条）/ 标准（1000 条）/ 旗舰（2000 条）/
    至尊（2 万条）；当前档位显示在按钮左侧
  · **列表填满档位后不再加载后续视频**（不会顶掉已有记录），日志提示「列表已满」
  · **填满后可删掉部分记录**，列表低于上限即自动恢复加载新视频
    （买小套餐只要勤删记录，就能一直用来拉新视频）
  · 想提升容量：点「🔑 授权管理」→ 粘贴发布方提供的授权码 → 点「激活」，
    **立即生效、无需重启**
  · 换码随时可换（升级/降级都行）；降档会裁掉最旧的超出记录（磁盘文件保留）
  · 想一次拉完整个视频号（几百上千条）：需先授权「旗舰」或「至尊」
  · 满档期间未加载的视频不会被记成「已捕获」，升级档位或删记录后重新播放/
    重新拉取即可加载；授权码无效/过期时会回落到默认档（记录不删，磁盘文件保留）
· 列表点击表头可按 状态/大小/时间 升降序排列
· 「📋 复制日志」= 出问题一键复制日志发给开发者
· 「停止所有下载 / 取消所有排队 / 删除全部记录」= 批量任务管理

【状态栏怎么看】
· 列表: 共 X 条 / 上限 N = 当前清单条数与容量档位（「上限 不限」= 无上限）
  · 出现「（已满·未加载 N 条）」= 列表已满，这 N 条新视频没有加载
· 钩子: Xs前 = 页面钩子正常；「钩子: 无 ⚠」= 请重新进入视频号页面
· ⚡批量: 拉取中(+N) = 正在批量拉取，被其他窗口遮挡也会继续

【🎬 小程序短剧怎么下（边播边存 · 逐个下载）】

⚠ 先说清楚：小程序短剧**做不到一键下载整季**，只能「逐个」下载。
   这是小程序本身的技术限制，不是本工具偷懒。

【为什么做不到一键整季】
· 小程序视频地址藏在**播放请求**里，只有真正播放时才产生；
  拉不到「整季地址列表」，所以没法预先批量排队
· 地址还带**时间戳签名**（几分钟就过期），不能先收集再慢慢下
· 剧集标题/集数也没走可拦截的通道，所以文件名只能用「第01集_编号」

【实际怎么下（唯一可行方式）】
  ① 启动嗅探
  ② 打开小程序，播放你想下的那一集
  ③ 播过的这一集会自动存下来（2~7MB，完整 MP4，有声音）
  ④ 要下一集 → 在小程序里点【选集】→ 选下一集
  ⑤ 重复 ②~④

【★ 大多数情况下不用你一直点】
  小程序一集播完通常会**自动跳下一集** → 挂着不用管，会连着抓好几集。
  · 日志看到「▶ 自动连播中」= 它在自动抓，你不用管
  · 日志看到「⏸ 距上一集 N 分钟」= 连播断了，需要你点一次【选集】

【文件在哪、叫什么】
  <你设置的下载目录>\小程序短剧\第01集_xxxxxxxx.mp4
  · 第 NN 集 = 本工具按抓取顺序编号，不是小程序的真实集数
  · 从第几集开始播，编号就从 01 起；重启后接着上次的编号往下排
  · 同一集重复播放不会重复保存

【小提示】
  · 每集只有几分钟，抓取很快（几秒）
  · 中途换了别的剧，编号会接着排（想分开存就建个新目录）
  · 下载目录在「设置」里改

════════ 抓不到视频怎么查 ════════
按顺序做，90% 在前两步就能解决：
1) 视频号页面必须是【启动嗅探之后】打开的：把视频号窗口整个关掉（右上角 ×，
   不是最小化），再点微信「发现 → 视频号」重新打开，然后播放
2) 还不行：点【■ 停止嗅探】→【▶ 启动嗅探】，再重新打开视频号播放
3) 仍不行：看日志最后几行 —— 工具会直接写出原因
   （证书没生效 / 页面没重新加载 / 微信 4.2 换了显示方式）

微信 4.2 抓不到（不是设置问题，也不是证书问题）：
· 4.2 换了视频号的显示方式，工具默认抓不到 —— 这是版本差异，不是软件坏了。
· 点本窗口左下角【🔧 微信 4.2 兼容】→ 按提示退出并重开微信
  → 再进视频号播放即可；想恢复原样点「还原为微信默认」。
· 直播不在本功能范围内（视频号直播请用录屏工具）。

"""
STATUS_TAG = {
    "done": "tag_done", "failed": "tag_failed", "downloading": "tag_downloading",
    "decrypting": "tag_decrypting", "pending": "tag_pending",
    "waiting": "tag_waiting", "stopped": "tag_stopped",
}


# ============================== 悬停提示（v2.0.11） ==============================
class ToolTip:
    """控件悬停提示：鼠标停留 delay_ms 毫秒后弹出说明，移开/点击即消失。"""

    def __init__(self, widget, text, delay_ms=2000):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._tip = None
        self._after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._cancel_timer()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel_timer(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        self._after_id = None
        if self._tip is not None:
            return
        try:
            if not self.widget.winfo_exists():
                return
            x = self.widget.winfo_rootx() + 14
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 8
            top = tk.Toplevel(self.widget)
            top.wm_overrideredirect(True)
            top.wm_geometry(f"+{x}+{y}")
            Lbl(top, text=self.text, justify="left",
                     bg="#fffbe6", fg="#1f2937", relief="solid", bd=1,
                     padx=10, pady=8, font=("Microsoft YaHei UI", 9),
                     wraplength=430).pack()
            top.update_idletasks()
            # 底部放不下时改到控件上方
            sh = self.widget.winfo_screenheight()
            if y + top.winfo_height() > sh:
                y = self.widget.winfo_rooty() - top.winfo_height() - 8
                top.wm_geometry(f"+{x}+{y}")
            self._tip = top
            top.bind("<Leave>", self._hide)
            top.bind("<ButtonPress>", self._hide)
        except Exception:
            self._tip = None

    def _hide(self, _e=None):
        self._cancel_timer()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


class RowTip:
    """列表行悬停提示（v3.1.4）：列宽放不下的文字，悬停 0.35 秒看全文。

    为什么需要：Treeview 的单元格不会自动换行、也不会画省略号，
    长标题被列宽硬切后，用户只能靠拖列宽才能看全（客户原话
    "标题显示不完整"）。悬停全文是最轻的补偿手段 —— 不占版面、
    不改变任何行高列宽、不影响点击/拖选。

    只在**文字确实超出列宽**时弹（用字体实测宽度判断），
    否则满屏都在冒气泡更烦人。
    """

    def __init__(self, tree, text_for_cell, delay_ms=350, wraplength=520):
        self.tree = tree
        self.text_for_cell = text_for_cell
        self.delay_ms = delay_ms
        self.wraplength = wraplength
        self._tip = None
        self._after = None
        self._key = None
        tree.bind("<Motion>", self._on_motion, add="+")
        tree.bind("<Leave>", self.hide, add="+")
        tree.bind("<ButtonPress>", self.hide, add="+")
        tree.bind("<MouseWheel>", self.hide, add="+")

    # ---- 内部 ----
    def _cancel(self):
        if self._after is not None:
            try:
                self.tree.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _on_motion(self, evt):
        try:
            iid = self.tree.identify_row(evt.y)
            col = self.tree.identify_column(evt.x)
            region = self.tree.identify_region(evt.x, evt.y)
        except Exception:
            return
        if region != "cell" or not iid:
            self.hide()
            return
        try:
            col_0 = int(col.lstrip("#")) - 1
        except Exception:
            return
        key = (iid, col_0)
        if key == self._key:
            return                      # 同一格内移动：不重弹、不闪
        self._key = key
        self._cancel()
        self._drop()
        text = ""
        try:
            text = self.text_for_cell(iid, col_0) or ""
        except Exception as e:           # noqa: BLE001
            logger.warn(f"悬停提示取样失败: {e}")
        if not text:
            return
        x, y = evt.x_root, evt.y_root
        self._after = self.tree.after(self.delay_ms,
                                      lambda: self._show(text, x, y))

    def _show(self, text, x, y):
        self._after = None
        if self._tip is not None:
            return
        try:
            top = tk.Toplevel(self.tree)
            top.wm_overrideredirect(True)
            try:
                top.attributes("-topmost", True)
            except Exception:
                pass
            Lbl(top, text=text, justify="left", bg="#fffbe6",
                     fg="#1f2937", relief="solid", bd=1, padx=10, pady=7,
                     font=("Microsoft YaHei UI", 9),
                     wraplength=self.wraplength).pack()
            # 偏移 18/22 像素：气泡不能压住光标，否则树控件收到 <Leave>
            # → 收起 → 再进 → 再弹，肉眼看到的就是疯狂闪烁
            tx, ty = x + 18, y + 22
            top.update_idletasks()
            sw = self.tree.winfo_screenwidth()
            sh = self.tree.winfo_screenheight()
            tw, th = top.winfo_width(), top.winfo_height()
            if tx + tw > sw - 8:
                tx = max(8, sw - tw - 8)
            if ty + th > sh - 8:
                ty = max(8, y - th - 12)
            top.wm_geometry(f"+{tx}+{ty}")
            self._tip = top
        except Exception as e:           # noqa: BLE001
            logger.warn(f"悬停提示显示失败: {e}")
            self._tip = None

    def _drop(self):
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None

    def hide(self, _e=None):
        self._cancel()
        self._key = None
        self._drop()


# ============================== 配置持久化 ==============================
class AppConfig:
    def __init__(self):
        self.port = config.PROXY_PORT
        self.download_dir = str(config.DOWNLOAD_DIR)
        self.auto_proxy = True
        self.auto_download = False   # 默认手动：捕获只进列表，用户点选后下载（v1.2.5 开关可开）
        self.prefer_highest_quality = False  # 默认下载最高清晰度（原始画质优先）
        # 图片捕获开关（v2.0.4 引入，v2.0.19 起**默认关闭**）：
        #   本工具主打下载视频，图片帖混进列表会干扰视频挑选与批量操作，
        #   因此出厂默认不捕获图片；需要的用户在「捕获设置」里自行勾选。
        #   关闭时：图片不进列表、不参与下载/去重（已下载的图片文件保留）。
        self.download_images = False
        self.natural_capture = True   # 默认自然捕获：当前播放+随后几条，不整页入库（v2.0.7）
        self.guide_auto_shown = False  # 内置用户使用说明是否已自动弹出过（v2.0.16）
        # ★ v3.1.3：日志区高度（像素）。0 = 用出厂默认（矮，把高度让给视频列表）。
        #   用户拖动「列表/日志」之间的分隔条后写入这里，下次启动沿用。
        self.log_pane = 0
        # 列表容量档位（v2.0.17）：**客户端不可自行配置**
        #   ① 构建预置档位（release.py --max-records）→ 写死，无需授权码
        #   ② 否则由授权码决定（sphdl/license.py），未授权时用默认档
        self.locked_max_records = config.locked_max_records()
        self.default_max_records = config.build_default_max_records()
        # ★ v2.0.19：授权码**按产品线分别保存**。
        #   视频号 4 档 与 公众号视频 是两条独立产品线，各自一个码；
        #   以前只有单个 license_code 字段，激活新产品会把另一个顶掉
        #   （2026-10-17 客户实测 bug）。现在：
        #     license_codes = {产品号: 码}，互不影响
        #   license_code 保留为"最近一次激活的码"，仅用于兼容旧配置/展示。
        self.license_codes = {}          # {1: 视频号码, 2: 公众号码}
        self.license_activated_at = {}   # {产品号: 首次激活时间戳}
        self.license_code = ""           # 兼容旧字段（最近激活的码）
        self.license_activated_at_legacy = 0.0
        self._load()

    def _load(self):
        # ★ v2.1.8：配置自动备份 + 损坏恢复（客户实测「重启后授权丢失」）
        #
        #   真实原因不是授权失效，而是 config.json 出问题后**静默回默认档**：
        #     · 写入中途断电/磁盘满 → JSON 截断
        #     · 杀软/清理工具误删 config.json
        #   客户看到的就是"授权没了"，而且程序一个字都不提示。
        #
        #   策略：每次成功加载后存一份 config.json.bak；
        #        加载失败 → 尝试从 .bak 恢复 → 恢复不了才回默认，并记下原因
        #        供界面显示（客户不会以为是自己码坏了）。
        self._config_load_error = ""
        data = None
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # 首次运行 or 文件被删 —— 若有备份，说明是"曾经用过"
            bak = CONFIG_FILE.with_suffix(".json.bak")
            if bak.exists():
                try:
                    data = json.loads(bak.read_text(encoding="utf-8"))
                    self._config_load_error = (
                        f"配置文件 config.json 丢失，已从备份 config.json.bak 恢复"
                        f"（含授权码）。原文件可能被杀毒软件或清理工具删除。")
                except Exception:
                    self._config_load_error = (
                        "配置文件 config.json 丢失，备份也无法读取，授权需要重新激活。")
        except Exception as e:                      # noqa: BLE001
            # JSON 损坏（断电/磁盘满/写入中断）
            bak = CONFIG_FILE.with_suffix(".json.bak")
            if bak.exists():
                try:
                    data = json.loads(bak.read_text(encoding="utf-8"))
                    self._config_load_error = (
                        f"配置文件损坏（{type(e).__name__}），已从备份恢复（含授权码）。"
                        f"损坏原因通常是写入时断电或磁盘满。")
                except Exception:
                    self._config_load_error = (
                        f"配置文件损坏（{type(e).__name__}），备份也无法读取，"
                        f"授权需要重新激活。")
            else:
                self._config_load_error = (
                    f"配置文件损坏（{type(e).__name__}），且没有备份，"
                    f"授权需要重新激活。")

        if data is None:
            return                                  # 没配置可读 → 用出厂默认

        try:
            d = data
            self.port = int(d.get("port", self.port))
            self.download_dir = d.get("download_dir", self.download_dir)
            self.auto_proxy = bool(d.get("auto_proxy", True))
            self.auto_download = bool(d.get("auto_download", False))
            self.prefer_highest_quality = bool(d.get("prefer_highest_quality", False))
            # v2.0.19：缺省改为 False（与出厂默认一致）。老配置文件里
            # 显式存了 true 的仍按 true 生效，不改变老用户既有行为。
            self.download_images = bool(d.get("download_images", False))
            self.natural_capture = bool(d.get("natural_capture", True))
            self.guide_auto_shown = bool(d.get("guide_auto_shown", False))
            # v3.1.3：日志区高度（用户拖过分隔条才有值；老配置无此项 → 默认）
            try:
                self.log_pane = int(d.get("log_pane", 0) or 0)
            except Exception:
                self.log_pane = 0
            # ---- v2.0.19：按产品线恢复授权码 ----
            self.license_codes = {}
            raw_codes = d.get("license_codes") or {}
            if isinstance(raw_codes, dict):
                for k, v in raw_codes.items():
                    try:
                        if v:
                            self.license_codes[int(k)] = str(v)
                    except Exception:
                        continue
            raw_at = d.get("license_activated_at") or {}
            self.license_activated_at = {}
            if isinstance(raw_at, dict):
                for k, v in raw_at.items():
                    try:
                        self.license_activated_at[int(k)] = float(v or 0)
                    except Exception:
                        continue
            # 旧配置迁移：单个 license_code → 按码里的产品号归档
            legacy = str(d.get("license_code", "") or "")
            self.license_code = legacy
            try:
                self.license_activated_at_legacy = float(
                    d.get("license_activated_at", 0) or 0)
            except Exception:
                self.license_activated_at_legacy = 0.0
            if legacy and not self.license_codes:
                try:
                    from sphdl import license as _lic
                    info = _lic.verify_code(legacy)
                    if info:
                        prod = int(info.get("product") or 1)
                        self.license_codes[prod] = legacy
                        self.license_activated_at[prod] = \
                            self.license_activated_at_legacy
                except Exception:
                    pass
        except Exception:
            pass

    def code_of(self, product: int) -> str:
        """取某产品线的授权码（无则空串）。"""
        try:
            return self.license_codes.get(int(product), "") or ""
        except Exception:
            return ""

    def set_code(self, product: int, code: str):
        """设置某产品线的授权码（不影响其他产品线）。"""
        try:
            self.license_codes[int(product)] = code or ""
        except Exception:
            pass

    def activated_at_of(self, product: int) -> float:
        try:
            return float(self.license_activated_at.get(int(product), 0) or 0)
        except Exception:
            return 0.0

    def set_activated_at(self, product: int, ts: float):
        try:
            self.license_activated_at[int(product)] = float(ts or 0)
        except Exception:
            pass

    def save(self):
        try:
            CONFIG_FILE.write_text(json.dumps(
                {"port": self.port, "download_dir": self.download_dir,
                 "auto_proxy": self.auto_proxy,
                 "auto_download": self.auto_download,
                 "prefer_highest_quality": self.prefer_highest_quality,
                 "download_images": self.download_images,
                 "natural_capture": self.natural_capture,
                 "guide_auto_shown": self.guide_auto_shown,
                 # v3.1.3：日志区高度（用户拖动分隔条的记忆值；0=默认）
                 "log_pane": self.log_pane,
                 # v2.0.19：按产品线分别存（视频号 / 公众号 互不覆盖）
                 "license_codes": {str(k): v
                                   for k, v in (self.license_codes or {}).items()
                                   if v},
                 "license_activated_at": {
                     str(k): v for k, v in
                     (self.license_activated_at or {}).items()},
                 # 兼容旧版读取
                 "license_code": self.license_code,
                 "license_activated_at_legacy":
                     self.license_activated_at_legacy},
                ensure_ascii=False, indent=2), encoding="utf-8")
            # ★ v2.1.8：写成功后同步一份备份（供 _load 损坏时恢复）
            #   用 copy 而不是再序列化一遍，保证 .bak 与主文件字节一致。
            try:
                import shutil as _sh
                _sh.copy2(CONFIG_FILE, CONFIG_FILE.with_suffix(".json.bak"))
            except Exception:
                pass
        except Exception:
            pass


def _safe_filename(name: str, maxlen: int = 60) -> str:
    """把视频标题变成合法文件名（跨平台安全）。"""
    s2 = str(name or "untitled")
    s2 = _re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s2)
    s2 = _re.sub(r"\s+", " ", s2).strip().strip(".")
    if not s2:
        s2 = "untitled"
    return s2[:maxlen]


def _flatten_comments(nodes, depth: int = 0, out=None):
    """把评论树拍平成文本行（回复用缩进 + └ 前缀）。

    与评论区里「复制/导出」用的是同一套格式，保证两处一致。
    """
    if out is None:
        out = []
    for c in nodes or []:
        if not isinstance(c, dict):
            continue
        prefix = ("  " * depth) + ("└ " if depth else "")
        line = f"{prefix}{c.get('nick', '')}：{c.get('content', '')}"
        extra = []
        if c.get("likes"):
            extra.append(f"👍{c['likes']}")
        if c.get("time"):
            extra.append(str(c["time"])[:19])
        if extra:
            line += "（" + " ".join(extra) + "）"
        out.append(line)
        _flatten_comments(c.get("replies"), depth + 1, out)
    return out


# ============================== 下载记录（持久化列表） ==============================
def pub_text(ts) -> str:
    """发布时间显示：`11-12 13:32`；拿不到显示「—」。

    ★ v3.4.5：这一列的存在意义就是让客户自己分清「同名不同条」——
      同名多行但发布时间不同 = 博主真的发了好几条，不是抓重了。

    ★ 必须是**模块级函数**：`_note_same_title` 会被 duck-typed 测试桩
      （只有 push_log/store 的 FakeGUI）调用，调 self 上的方法会 AttributeError
      被外层 except 吞掉 → 提示静默消失（P69 同族坑，别再改成方法）。
    """
    try:
        ts = int(ts or 0)
    except Exception:
        ts = 0
    if ts <= 0:
        return "—"
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return "—"


@dataclass
class Record:
    id: str
    title: str
    url: str
    decode_key: str
    size: int
    source: str
    created: str
    status: str = "pending"
    file: str = ""
    error: str = ""
    progress: int = 0
    is_image: bool = False
    video_id: str = ""   # 稳定视频标识（md5sum），用于跨会话去重
    # ★ v3.4.4：feed 对象 ID（同一条视频跨清晰度/跨页面恒定），去重主键。
    #   老记录没有这个字段 → 加载时为空，退回 video_id / URL 旧口径。
    object_id: str = ""
    # ★ v3.4.5：发布时间（Unix 秒）。同名不同条的**唯一人话区分依据**。
    publish_ts: int = 0
    renditions: list = field(default_factory=list)  # [{url,size,width,height,bitrate,label}]
    quality_note: str = ""  # 清晰度说明（spec 档位阶梯，仅展示用）
    # v2.0.19：来源平台，用于统一清单里区分/筛选
    #   "视频号"（默认，嗅探捕获） / "公众号"（文章解析）
    platform: str = "视频号"
    # ★ v2.2.1：抓取序号（客户需求）
    #   捕获时递增分配（1,2,3...），**永不改变**。
    #   用途：客户在视频号里按某个顺序刷，希望下载顺序与之一致。
    #   点「序号」表头排序 = 按抓取先后排列。
    #   老记录没有这个字段 → 用 0 兜底（排序时排在最前，由 id 二次排序保证稳定）
    seq: int = 0
    # ★ v2.2.16：视频号对象 nonce（评论归属用）
    nonce_id: str = ""
    # ★ v2.5.0：统计数据（客户需求：点赞/转发/推荐 + 按点赞排序）
    #   0 = 没解析到（界面显示「—」），不编造数据
    #   ★ v3.1.6 口径修正：like_count = 大拇指点赞（微信字段 fav_count），
    #     recommend_count = 心形推荐（微信字段 like_count）。见 parser.py 顶部说明。
    like_count: int = 0
    forward_count: int = 0
    recommend_count: int = 0
    fav_count: int = 0
    # ★ v3.1.6：统计口径版本。0/缺失 = 旧版（把心形当成了点赞），1 = 新口径。
    #   加载旧记录时按它做一次性搬迁，之后不再动（幂等）。
    stat_sem: int = 1
    comment_count: int = 0
    # ★ v2.2.12：视频号评论（客户需求）
    #   "先在清单里点开看评论，跟视频号评论区一样的展示效果"
    #   结构：[{nick, content, likes, time, reply_to}]
    #   ★ 必须在 _load 的字段白名单里同步加上，否则重启就丢（踩过 seq 的坑）
    comments: list = field(default_factory=list)
    comment_count: int = 0        # 视频号口径的评论总数（可能 > len(comments)）
    comments_updated: str = ""    # 评论抓取时间


class RecordStore:
    """列表持久化。容量档位（v2.0.17）由 max_records 决定：
    500=轻量 / 1000=标准 / 2000=旗舰 / 20000=至尊（全部为确定数值）。

    约定：add() / set_max_records() 只负责数据结构，**返回被淘汰的记录 id 列表**，
    由 GUI 侧负责同步删除 Treeview 行与去重映射（修复 v2.0.16 的
    「幽灵行 + 被淘汰视频永久去重黑洞」，见 docs/SPEC-列表上限四档.md R3/R4）。
    """

    def __init__(self, path: Path, max_records: int = config.DEFAULT_MAX_RECORDS):
        self.path = path
        self.max_records = int(max_records or 0)
        self.items: dict = {}      # id -> Record
        self.order: list = []      # 新 → 旧
        self.trimmed_on_load = 0   # 启动时因上限被裁掉的旧记录数（供 GUI 提示）
        self.migrated_stats = 0    # v3.1.6：启动时被搬正口径的记录数（供 GUI 提示）
        self._load()

    def _load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raw = []
            if self.max_records > 0 and len(raw) > self.max_records:
                self.trimmed_on_load = len(raw) - self.max_records
                raw = raw[:self.max_records]
            for d in raw:
                kw = {k: d.get(k, "") for k in
                      ("id", "title", "url", "decode_key", "size",
                       "source", "created", "status", "file", "error",
                       "progress", "is_image", "video_id", "object_id",
                       "quality_note", "platform")}
                kw["renditions"] = d.get("renditions") or []
                # ★ v3.4.5：发布时间（漏读 → 重启后「发布」列全变「—」）
                try:
                    kw["publish_ts"] = int(d.get("publish_ts") or 0)
                except Exception:
                    kw["publish_ts"] = 0
                # ★ v2.2.1：seq 必须显式读回，否则重启后抓取序号全丢
                #   （白名单式读取容易漏字段 —— 加新字段时务必同步这里）
                try:
                    kw["seq"] = int(d.get("seq") or 0)
                except Exception:
                    kw["seq"] = 0
                # ★ v2.5.0：统计字段（漏了就会重启后全变 0 —— seq 踩过这坑）
                for _f in ("like_count", "forward_count",
                           "recommend_count", "fav_count", "comment_count"):
                    try:
                        kw[_f] = int(d.get(_f) or 0)
                    except Exception:
                        kw[_f] = 0
                # ★ v3.1.6：老记录的统计口径是反的，靠这个标记做一次性搬迁
                try:
                    kw["stat_sem"] = int(d.get("stat_sem") or 0)
                except Exception:
                    kw["stat_sem"] = 0
                # ★ v2.2.12：评论字段同样必须显式读回（seq 踩过这个坑）
                kw["nonce_id"] = d.get("nonce_id") or ""
                kw["comments"] = d.get("comments") or []
                try:
                    kw["comment_count"] = int(d.get("comment_count") or 0)
                except Exception:
                    kw["comment_count"] = 0
                kw["comments_updated"] = d.get("comments_updated") or ""
                if not kw.get("platform"):
                    kw["platform"] = "视频号"   # 老数据默认视频号
                r = Record(**kw)
                # ★ v3.1.6：把老口径的点赞/推荐搬正（幂等，见 _migrate_stat_sem）
                if getattr(r, "stat_sem", 1) != 1:
                    self._migrate_stat_sem(r)
                # 上次退出时正在处理中的，标记为失败；
                # "waiting"（还没开始下载）保持不变，重启后仍可点选下载
                if r.status in ("pending", "downloading", "decrypting"):
                    r.status = "failed"
                    r.error = "已中断（程序重启）"
                    r.progress = 0
                # ★ v2.2.14：有文件的记录，size 一律以磁盘为准
                #   （老版本保存的 size 是微信元数据最高画质值，
                #     与真实文件差很多 —— 客户看到 183M 实际 18M）
                if r.file and r.status in ("done", "failed", "stopped"):
                    try:
                        if os.path.exists(r.file):
                            _real = os.path.getsize(r.file)
                            if _real > 0:
                                r.size = _real
                    except Exception:
                        pass
                self.items[r.id] = r
                self.order.append(r.id)

            # ★ v2.2.1：给老记录（升级前没有 seq 的）补抓取序号
            #   按 created（时间戳字符串）从小到大补 1,2,3...
            #   这样老客户升级后，序号也能反映"抓取先后"。
            _missing = [rid for rid in self.order
                        if int(getattr(self.items.get(rid), "seq", 0) or 0) <= 0]
            if _missing:
                _sorted_old = sorted(
                    _missing,
                    key=lambda x: (getattr(self.items[x], "created", "") or "", x))
                _mx = max([int(getattr(self.items[r2], "seq", 0) or 0)
                           for r2 in self.order] or [0])
                for _i, _rid in enumerate(_sorted_old, 1):
                    try:
                        self.items[_rid].seq = _mx + _i
                    except Exception:
                        pass
        except FileNotFoundError:
            pass
        except Exception:
            self.items, self.order = {}, []

    def _migrate_stat_sem(self, r):
        """把 v3.1.5 及更早记录的统计口径搬正（只做一次，靠 stat_sem 标记幂等）。

        旧口径（错）：like_count = 心形(推荐)、fav_count = 大拇指(点赞)
        新口径（对）：like_count = 大拇指、recommend_count = 心形

        为什么敢直接搬：旧解析其实**两个字段都取到了**（fav_count 的别名表里
        本来就有 "fav_count"），只是标签贴反了。所以搬迁不丢数据。

        老记录若 fav_count 恰好为 0（那版报文没这个字段），点赞就留 0 →
        界面显示「—」。宁可显示没有，也不拿心形数冒充点赞。
        """
        try:
            old_like = int(getattr(r, "like_count", 0) or 0)
            old_fav = int(getattr(r, "fav_count", 0) or 0)
            r.like_count = old_fav
            if old_like and not int(getattr(r, "recommend_count", 0) or 0):
                r.recommend_count = old_like
            r.fav_count = 0
            r.stat_sem = 1
            if old_like or old_fav:
                self.migrated_stats += 1
        except Exception:
            try:
                r.stat_sem = 1
            except Exception:
                pass

    def is_full(self) -> bool:
        """列表是否已达档位上限。

        v2.0.17 定稿：4 档全部为确定数值（无「不限量」概念），
        max_records 恒为正数，达到即满。

        ★ v2.0.19：**只统计视频号记录**。公众号视频是独立产品（不分档），
          不占用视频号的档位名额，否则买了轻量的客户解析几十个公众号
          视频后，视频号就再也抓不进来了。

        ★ v2.1.7：未授权（max_records <= 0）不再"永不满档"，改为按
          `UNLICENSED_CAPTURE_LIMIT`（500 条）封顶。原因见 config.py 的说明：
          完全不限会让客户抓几万条，排序 5 万条要 38 秒（PITFALLS #7），
          界面会卡死。500 条足够看清工具确实有用，又不会拖慢。
        """
        limit = self.max_records
        if limit <= 0:
            limit = config.UNLICENSED_CAPTURE_LIMIT
        if limit <= 0:
            return False
        n = sum(1 for rid in self.order
                if (getattr(self.items.get(rid), "platform", "视频号")
                    or "视频号") == "视频号")
        return n >= limit

    def _trim_to_limit(self) -> list:
        """把超出档位的部分裁掉（只可能发生在**下调档位**时）。

        返回被裁掉的 **Record 对象** 列表——返回对象而非 id，是因为记录已从
        items 删除、取不回 video_id，而 GUI 必须用它清去重索引（v2.0.17）。

        ★ v2.0.19：**只统计/裁剪视频号记录**。公众号视频是独立产品（不分档），
          既不占用档位名额，也不该在下调档位时被误删。
        """
        removed = []
        if self.max_records > 0:
            def _is_video(rid):
                r = self.items.get(rid)
                return r is not None and (getattr(r, "platform", "视频号")
                                          or "视频号") == "视频号"
            while sum(1 for x in self.order if _is_video(x)) > self.max_records:
                # 从最旧的一端找第一条视频号记录裁掉
                for rid in reversed(self.order):
                    if _is_video(rid):
                        self.order.remove(rid)
                        rec = self.items.pop(rid, None)
                        if rec is not None:
                            removed.append(rec)
                        break
                else:
                    break
        return removed

    def add(self, rec: Record) -> bool:
        """新记录入列表头。**已满则拒收**（v2.0.17：满档 = 不再加载后续视频，
        不顶掉已有记录），返回是否入库成功。

        ★ v2.0.19：满档只对**视频号**生效。公众号视频是独立产品（不分档），
          即使视频号已满也必须能入库 —— 否则客户买了公众号版却加不进去。
        """
        is_video = (getattr(rec, "platform", "视频号") or "视频号") == "视频号"
        if is_video and self.is_full():
            return False
        self.items[rec.id] = rec
        self.order.insert(0, rec.id)
        return True

    def set_max_records(self, n: int) -> list:
        """调整档位；仅当**下调**时裁掉最旧的超出部分（返回被裁掉的 Record 列表）。

        上调档位不删除任何记录；上调后若列表不再满，会自动恢复接收新视频。
        """
        self.max_records = int(n or 0)
        return self._trim_to_limit()

    def update(self, rid, **kw):
        if rid in self.items:
            for k, v in kw.items():
                setattr(self.items[rid], k, v)

    def remove(self, rid):
        self.items.pop(rid, None)
        if rid in self.order:
            self.order.remove(rid)

    def by_status(self, status):
        return [self.items[i] for i in self.order if i in self.items
                and self.items[i].status == status]

    def save(self) -> bool:
        """原子落盘：先写 .tmp 再 os.replace 替换。

        避免 v2.0.16 全量直接改写 records.json 时（大数据量下）掉电/崩溃
        留下半截 JSON → 下次启动整份记录丢失（_load 会兜底清空）。
        """
        try:
            data = [asdict(self.items[i]) for i in self.order if i in self.items]
            blob = json.dumps(data, ensure_ascii=False, indent=1)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(blob, encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except Exception:
            return False


# ============================== 嗅探引擎（线程封装） ==============================
class SniffEngine:
    def __init__(self, app):
        self.app = app
        self.port = config.PROXY_PORT
        self.master = None
        self.loop = None
        self.thread = None
        self.pm = None
        self._running = False
        self.addon = None

    @property
    def running(self):
        return self._running

    def start(self, port: int, auto_proxy: bool) -> bool:
        if self._running or (self.thread and self.thread.is_alive()):
            return False
        from mitmproxy import options
        opts = options.Options(listen_host=config.PROXY_HOST,
                               listen_port=port, ssl_insecure=True)

        self.pm = None
        if auto_proxy:
            pm = ProxyManager(config.PROXY_HOST, port)
            if pm.setup(backup_path=config.PROXY_BACKUP_FILE):
                self.pm = pm
                self.app.push_log("ok", f"系统代理已设为 127.0.0.1:{port}（原代理状态已快照，停止时自动恢复）")
            else:
                self.app.push_log("warn", "自动设置系统代理失败，请手动将代理设为 127.0.0.1:%d" % port)

        self.port = port
        self._running = True
        # ★ v2.2.4：IPv6 不通时让解析只回 IPv4
        #   （微信域名有 AAAA 记录，mitmproxy 连 IPv6 会卡死 → 视频号播不了）
        # ★ v3.4.10：判断加了一层「微信域名 IPv6 是否真的通」。
        #   客户 11-16 报障（v3.4.7）：公网 IPv6 通、到腾讯的 IPv6 不通 →
        #   旧逻辑不装补丁 → 视频号提示「暂无法观看此视频，可尝试切换网络
        #   或检查是否配置代理」。现在把判定理由写进日志，客服一眼能看到。
        try:
            from . import netfix
            if netfix.install_prefer_ipv4():
                _why = netfix.status().get("reason") or "IPv6 不通"
                self.app.push_log(
                    "info",
                    f"网络：已强制走 IPv4（{_why}）—— 不这样视频号会提示"
                    "「暂无法观看此视频，可尝试切换网络或检查是否配置代理」")
        except Exception:
            pass
        # 注入 JS 的 bridge 回传端口必须与本次启动端口一致，否则改端口后
        # 钩子仍回传 8899，bridge 捕获静默失效（2026-08-26 审查发现）
        if self.app.addon is not None:
            try:
                self.app.addon.set_bridge_port(port)
            except Exception:
                pass
        self.thread = threading.Thread(target=self._run, args=(opts,), daemon=True)
        self.thread.start()

        # 等待端口真正监听（v1.2.5：5s 次数循环 → 30s 墙钟窗口）。
        # 本机特性：loopback 无监听端口的 SYN 不回 RST 而是挂起，
        # 每次探测占满 0.3s 超时——按次数循环会把窗口拉长到 ~20s
        # 且无进度提示，故改为按墙钟计时（≤30s），每 10s 提示一次。
        deadline = time.time() + 30
        last_note = 0.0
        while self._running and time.time() < deadline:
            if self._port_open(port):
                self.app.push_log("ok", f"代理已监听 127.0.0.1:{port}，开始嗅探。请打开微信视频号播放视频")
                # ★ v2.0.19：记录嗅探生效时刻，供「零流量」诊断计时
                try:
                    self.app._sniff_started_ts = time.time()
                    self.app._no_traffic_warned = False
                except Exception:
                    pass
                # ★ v3.4.10：接管时若摘掉了 PAC / WPAD，必须告诉客户
                #   （机器上原本开着 Clash 的 PAC 模式或公司代理脚本时，
                #     系统会无视我们写的 127.0.0.1:8899 → 代理里零流量）
                try:
                    _note = self.pm.pac_note() if self.pm else ""
                    if _note:
                        self.app.push_log(
                            "info",
                            f"已临时关闭 {_note}：PAC/自动发现会抢在系统代理前面，"
                            "不关就一条微信流量都收不到（停止嗅探时自动恢复原设置）")
                except Exception:
                    pass
                # 代理自检放后台线程：要真发一次请求，不能卡住界面
                try:
                    self.app._proxy_selftest = None
                    threading.Thread(target=self._selftest, args=(port,),
                                     daemon=True).start()
                except Exception:
                    pass
                return True
            now = time.time()
            if now - last_note >= 10:
                self.app.push_log("info",
                                   "等待代理就绪…（首次启动可能因杀毒扫描稍慢；"
                                   "若持续等待请重启本工具后重试）")
                last_note = now
            time.sleep(0.1)
        # 失败诊断：区分「引擎线程已退出（查异常日志）」与「仍在启动」
        # （替代误导性的「端口被占用」——2026-08-26 启动嗅探失败事故）
        if self.thread and not self.thread.is_alive():
            self.app.push_log("error",
                               f"代理启动失败：引擎线程已退出——请查看上方"
                               "「代理引擎异常退出 / 未捕获异常」日志行")
        else:
            self.app.push_log("error",
                               f"代理启动失败：引擎仍在启动但 30 秒内端口 {port} 未就绪"
                               "（若为首次解压启动，杀毒扫描可能拖慢首次加载，请再点一次『启动嗅探』）")
        self.stop()
        return False

    def _selftest(self, port: int):
        """经本机代理真发一次请求，区分三种病因（v3.4.11）。

        ★ v3.4.10 只分「通/不通」，漏掉了最坑的一档：**通，但慢到播放器放弃**。
          客户 2026-11-16 的日志就是「代理自检通过（HTTP 200 / 11294ms）」，
          工具因此告诉客户"代理没问题、是微信没走代理"，让客户去重启微信 ——
          方向完全错了。真实病因是到微信域名的链路要 11 秒（IPv6 劣化）。
          现在三档：
            fast  → 代理好、微信没走它（继续按老文案引导）
            slow  → 代理转发正常但链路卡 → **自动改走 IPv4 并重测**，用前后数字说话
            fail  → 代理链路本身不通（杀毒/防火墙/Clash 抢代理）
        """
        from . import netfix
        from .proxy_manager import SELFTEST_SLOW_MS, proxy_selftest_ms, selftest_verdict

        try:
            ok, detail, ms = proxy_selftest_ms(port)
        except Exception as e:                            # noqa: BLE001
            ok, detail, ms = False, f"{type(e).__name__}: {e}", 0
        verdict = selftest_verdict(ok, ms)
        try:
            self.app._proxy_selftest = (ok, detail)
            self.app._proxy_selftest_verdict = verdict
        except Exception:
            pass

        if verdict == "fast":
            try:
                self.app.push_log(
                    "ok", f"🔎 代理自检通过（经 {port} 访问微信域名：{detail}）"
                          "—— 代理本身没问题，收不到流量就是微信没走代理")
            except Exception:
                pass
            return

        if verdict == "fail":
            try:
                self.app.push_log(
                    "warn", f"🔎 代理自检失败（{detail}）—— 代理链路本身不通，"
                            "先查杀毒软件/防火墙是否拦截本机端口，"
                            "以及是否装了 Clash/VPN 抢占了系统代理")
            except Exception:
                pass
            return

        # ---- slow：通，但慢到不能用 ----
        try:
            self.app.push_log(
                "warn",
                f"🔎 代理自检**通过但极慢**（{detail}）—— 转发是通的，"
                "是到微信的链路卡住了。视频号要持续拉流，"
                "这样必然提示「暂无法观看此视频，可尝试切换网络或检查是否配置代理」。")
        except Exception:
            pass

        before = ms or 0
        try:
            patched = bool(netfix.status().get("patched"))
        except Exception:                                 # noqa: BLE001
            patched = False
        if not patched:
            try:
                v, diag = netfix.diagnose_weixin_v6()
            except Exception as e:                        # noqa: BLE001
                v, diag = "unknown", f"探测异常 {type(e).__name__}"
            try:
                self.app.push_log("info", f"🩺 微信域名 IPv6/IPv4 实测：{diag}")
            except Exception:
                pass
            if v in ("fail", "slow"):
                try:
                    netfix.install_prefer_ipv4(
                        force=True,
                        reason=f"代理到微信域名 {before}ms 过慢（{diag}）")
                    self.app.push_log(
                        "info", "🔧 已自动改为「只用 IPv4」并重测"
                                "（不需要重启工具；仍打不开就点『停止嗅探』再『启动嗅探』一次）")
                except Exception as e:                    # noqa: BLE001
                    self.app.push_log(
                        "debug", f"IPv4 兜底未生效：{type(e).__name__}: {e}")

        # ---- 重测：用「改前 / 改后」两个数字给结论 ----
        try:
            ok2, detail2, ms2 = proxy_selftest_ms(port)
        except Exception as e:                            # noqa: BLE001
            ok2, detail2, ms2 = False, f"{type(e).__name__}: {e}", 0
        try:
            if ok2 and ms2 and ms2 <= SELFTEST_SLOW_MS:
                gain = f"（{before}ms → {ms2}ms）" if before else f"（{detail2}）"
                self.app.push_log(
                    "ok", f"✅ 代理链路已恢复正常{gain} —— 现在可以重开视频号播放了。"
                          "如果刚才视频号报过「暂无法观看」，关掉那个页面重新打开即可")
            elif ok2:
                self.app.push_log(
                    "warn",
                    f"⚠️ 改走 IPv4 后仍然慢（{detail2}）：不是 IPv6 的问题，"
                    "是这台机器到微信的网络整体太差。请换网络（手机热点试一次）、"
                    "退出 VPN/加速器，或让 IT 放开对 qq.com 的限速。")
            else:
                self.app.push_log(
                    "warn", f"⚠️ 兜底重测失败（{detail2}）：代理链路已被打断，"
                            "建议点『停止嗅探』再『启动嗅探』重来一次。")
        except Exception:
            pass

    def _port_open(self, port):
        import socket
        s = socket.socket()
        s.settimeout(0.3)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except OSError:
            return False
        finally:
            s.close()

    def _run(self, opts):
        import asyncio
        # 分阶段日志（v1.2.5）：引擎卡在哪一步/死在哪一步一眼可见
        # （2026-08-26 启动嗅探失败事故——引擎线程静默死亡，无异常无 finally）
        self.app.push_log("debug", "[引擎] 线程已启动，开始导入 mitmproxy")
        from mitmproxy import addons
        from mitmproxy.master import Master
        self.app.push_log("debug", "[引擎] mitmproxy 导入完成")

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        self.app.push_log("debug", "[引擎] 事件循环已创建，进入 run_until_complete")

        # mitmproxy 11 的 Master.__init__ 及 addons 配置阶段都要求
        # 事件循环“正在运行”（内部调 asyncio.get_running_loop()）。
        # 因此把 Master 构造 / 加插件 / run 全部放进 async 函数，
        # 在 run_until_complete 内部执行（与 CLI 模式一致）。
        async def _amain():
            master = Master(opts)
            self.app.push_log("debug", "[引擎] Master 已构造，开始监听")
            master.addons.add(*addons.default_addons())
            master.addons.add(self.app.addon)
            self.master = master

            # ★★★ v3.4.1：大响应改为流式转发（修「打开嗅探就播不了视频」）
            #
            #   mitmproxy 默认 stream_large_bodies=None → **每个响应都完整缓冲**，
            #   收完整个 body 才吐第一个字节给客户端。实测（2026-11-13，同一
            #   5MB Range 请求）：不流式首字节 10.18s，流式 0.49s —— 差 20 倍。
            #   视频号播放器等不到数据，直接判定「无法播放」；关掉嗅探就恢复。
            #
            #   策略与阈值集中在 proxy_manager.apply_stream_policy（P67），
            #   CLI 的 run_sniff 也调它 —— 别在这里另写一份。
            try:
                from .proxy_manager import apply_stream_policy
                self.app.push_log("debug", "[引擎] " + apply_stream_policy(master))
            except Exception as _e:               # noqa: BLE001
                self.app.push_log("warn", f"设置流式转发失败（视频可能仍卡顿）：{_e}")

            # 事件循环延迟自测（v1.2.5，兜底侦测）：循环被同步操作阻塞时
            # 本任务会被延迟唤醒——延迟即拥塞证据，>1s 打警告
            wd = asyncio.ensure_future(self._loop_watchdog())
            try:
                await master.run()
            finally:
                wd.cancel()

        # 真正运行事件循环：Master 构造 / 监听 / run 全部在
        # run_until_complete 内执行（v1.2.1 结构）。
        # ⚠️ v1.2.2 事故根因：本 try/except/finally 曾随 _loop_watchdog
        # 的插入被误并入该协程（缩进不变、位置后移），导致 _run 定义完
        # 协程后直接返回——引擎线程无异常、无 finally 静默退出，
        # 「启动嗅探」30s 后必报「引擎线程已退出」。
        try:
            loop.run_until_complete(_amain())
        except Exception as e:
            self.app.push_log("error", f"代理引擎异常退出: {e}")
        finally:
            self._running = False
            try:
                if self.master is not None:
                    self.master.shutdown()
            except Exception:
                pass
            # 干净收尾：取消仍在挂起的任务（如 Windows IOCP 的 accept 任务）
            # 并等待其完成，确保监听端口被释放，避免再次启动时
            # 出现「端口 8899 可能被占用」。
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            self.master = None
            try:
                loop.close()
            except Exception:
                pass
            self.loop = None
            # 引擎自行退出（异常/崩溃）而未走 stop()：必须补恢复系统代理，
            # 否则浏览器/微信会一直指向已死的代理而无法联网。
            if self.pm is not None:
                try:
                    self.pm.cleanup()
                    self.app.push_log("ok", "系统代理已恢复（引擎已退出）")
                except Exception:
                    self.app.push_log("warn",
                                       "⚠️ 恢复系统代理失败，请到 设置→网络和 Internet→代理 手动关闭")
                self.pm = None
            self.app.push_event(("engine_state", False))

    async def _loop_watchdog(self):
        """每 5s 自测一次事件循环延迟（asyncio.sleep 的唤醒延迟）。
        v1.2.5 起重解析已在独立线程（sphdl-parse），循环应保持亚毫秒
        延迟；>1s 说明有同步操作卡循环（第三方/意外路径），打警告。
        延迟值写入 addon.loop_delay_ms，供 60s 心跳日志展示。"""
        import asyncio
        interval = 5.0
        warned = False
        next_wake = time.time() + interval
        try:
            while True:
                await asyncio.sleep(interval)
                now = time.time()
                delay = now - next_wake
                next_wake = now + interval
                self.app.addon.loop_delay_ms = max(0, int(delay * 1000))
                if delay > 1.0 and not warned:
                    warned = True
                    self.app.push_log(
                        "warn",
                        f"⚠️ 代理事件循环延迟 {delay:.1f}s（超过 1 秒）：循环拥塞，"
                        "捕获回调可能被延迟。v1.2.5 重解析已在独立线程，"
                        "正常不应出现——请保留日志反馈")
                elif delay < 0.5:
                    warned = False
        except asyncio.CancelledError:
            pass

    def stop(self):
        if not self._running:
            return
        self._running = False
        self.app.push_log("info", "正在停止代理引擎...")
        loop, master = self.loop, self.master
        if loop and master:
            try:
                loop.call_soon_threadsafe(master.should_exit.set)
            except Exception:
                pass
        t = self.thread
        if t and t.is_alive():
            t.join(timeout=6)
        if self.pm:
            ok = self.pm.cleanup()
            self.app.push_log("ok" if ok else "warn",
                              "系统代理已恢复" if ok else "⚠️ 恢复系统代理失败，请到 设置→网络和 Internet→代理 手动关闭")
            self.pm = None
        self.app.push_log("ok", "嗅探已停止")
        self.app.push_event(("engine_state", False))


# ============================== 主界面 ==============================
def _win32_parent(hwnd):
    """取父窗口句柄（无则 0）。失败返回 0，不抛异常。"""
    try:
        import ctypes
        return int(ctypes.windll.user32.GetParent(int(hwnd)) or 0)
    except Exception:
        return 0


def _win32_foreground():
    """当前前台窗口句柄（失败返回 0）。"""
    try:
        import ctypes
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


class App:
    POLL_MS = 300
    SAVE_MIN_INTERVAL = 3.0   # records.json 落盘最小间隔（秒，v2.0.17 节流）

    def __init__(self):
        # ★ v2.0.19 性能：**第一件事**就启动后台采集设备指纹。
        #   首次采集要调 PowerShell（1~2 秒），放在主线程会让启动卡住
        #   （用户实测"启动卡顿 4 秒"）。这里让它在后台线程跑，
        #   与界面构建并行，界面秒出；水印/横幅先显示版本号占位，
        #   就绪后自动补上设备码。
        try:
            from . import telemetry as _tel0
            _tel0.warm_up_async()
        except Exception:
            pass
        self.cfg = AppConfig()
        self.ui_q: "queue.Queue" = queue.Queue()
        self.log_q: "queue.Queue" = queue.Queue()
        logger.subscribe(self._on_log)

        self.store = RecordStore(RECORDS_FILE, self._resolve_tier())
        self.engine = SniffEngine(self)

        self.ca_state = "checking"     # checking / installed / missing / unknown
        self._dirty = False
        self._row_of: dict = {}        # record id -> treeview iid
        self._url_to_rid: dict = {}    # url -> record id
        self._vid_index: set = set()   # video_id 集合（v2.0.17：去重 O(1)，不再线性扫全表）
        # ★ v3.4.4：别名 → 记录 id。启动时从 records.json 重建，捕获时按
        #   「oid/md5/nonce/url 任一命中」判重，与 addon 共用 sphdl/dedup.py 口径。
        self._alias_to_rid: dict = {}
        self._same_title_logged: set = set()  # 同名不同条提示去重（防刷屏）
        self._known_logged: set = set()  # 已提示过"列表中已有"的 video_id/url（防刷屏）
        self._sort_col = None          # 表头排序（v2.0.12）：None=默认最新在前
        self._sort_desc = False
        self._rid_seq = 0              # 捕获记录 id 递增序号（防同秒碰撞）
        # ★ v2.2.23：嗅探运行状态（看门狗用）
        self.engine_running = False
        # ★ v2.3.0：吊销名单状态（方案 B —— 作废后立即停用）
        self._revoked_reason = ""     # 非空 = 当前码已被作废
        self._revoked_codes = {}      # {code: reason}
        self._revoke_checked_at = 0.0
        self.REVOKE_INTERVAL = 1800   # 每 30 分钟校验一次
        # 钩子看门狗状态（防"捕获静默停摆"，2026-08-25 v1.2.1）
        self._hook_warned = False
        self._last_hb_log = 0.0
        # 「零流量」诊断（v2.0.19）：嗅探启动时间戳 + 是否已提示过
        self._sniff_started_ts = 0.0
        self._no_traffic_warned = False
        # 列表容量档位（v2.0.17）：淘汰提示只打一次；落盘节流时间戳
        self._limit_warned = False
        self._rejected_count = 0       # 满档后拒收（未加载）的新视频数
        # ★ v2.1.6：批量拉取是否因「满档」被自动停掉（决定升档后要不要自动恢复）
        self._batch_stopped_by_full = False
        # ★ v2.2.0：点「停止嗅探」时选了「等下载完再停」
        self._pending_stop_after_downloads = False
        self._stop_timer_armed = False
        self._pending_slots = 0        # 已投递未处理的捕获占位数（并发防穿透）
        self._full_event_pending = False   # 满档事件是否已投递（防刷屏）
        self._last_save = 0.0
        for rid in self.store.order:
            r = self.store.items[rid]
            self._url_to_rid[r.url] = rid
            if r.video_id:
                self._vid_index.add(r.video_id)
            self._register_aliases(rid, r)

        # 「🖼 下载图片」关闭时（v2.0.4）：启动即移除历史图片记录，
        # 列表不显示、不参与下载/去重；已下载的图片文件保留在磁盘，
        # 重新开启开关后需重新捕获图片
        if not self.cfg.download_images:
            dropped = 0
            for rid in [r.id for r in self.store.items.values() if r.is_image]:
                rec = self.store.items.get(rid)
                if rec is not None and rec.video_id:
                    self._vid_index.discard(rec.video_id)
                self._release_aliases(rid)
                self.store.remove(rid)
                for k in [k for k, v in self._url_to_rid.items() if v == rid]:
                    self._url_to_rid.pop(k, None)
                dropped += 1
            if dropped:
                self._dirty = True
                self.push_log("warn",
                              f"🖼 下载图片：已关闭 —— 启动时移除 {dropped} 条历史图片记录"
                              "（图片文件保留，重新开启后需重新捕获）")

        self._build_root()
        self._build_ui()

        # 启动裁剪提示（v2.0.17）：records.json 里超出当前档位的旧记录已被裁掉，
        # 必须显式告知（v2.0.16 是静默丢弃 → 用户以为"数据丢了"）。
        if self.store.trimmed_on_load:
            self.push_log(
                "warn",
                f"⚠️ 列表上限 {self._limit_text()}：启动时已裁掉 {self.store.trimmed_on_load} "
                "条最早的历史记录（磁盘文件不受影响）。\n"
                "如需保留更多记录，请把「列表上限」调到更大档位后重新拉取。")
        # ★ v3.1.6：老记录口径修正提示（不提示的话客户会觉得数字自己变了）
        if getattr(self.store, "migrated_stats", 0):
            self.push_log(
                "info",
                f"📊 已修正 {self.store.migrated_stats} 条历史记录的点赞数："
                "之前把「心形（推荐）」当成了点赞，现在按「大拇指（点赞）」重新对齐。"
                "部分老记录若当时没取到大拇指数，会显示「—」，重新捕获即可。")
        if self.store.is_full():
            self.push_log(
                "warn",
                f"⚠️ 列表已满（{self._tier_label_of()}）："
                "后续捕获的视频将不再加载。\n"
                "如需继续加载：点「🔑 授权管理」升级档位；"
                "或删除部分记录后继续拉取。")

        # 下载管线 + 嗅探插件（管线独立于代理，停止嗅探后仍可下载/重试）
        # GUI 模式：默认捕获只进列表不自动下载；「⚙ 自动下载」开关打开后
        # 捕获即自动入队（v1.2.5，状态持久化 config.json）
        #
        # ★ v3.1.5：like_stats_getter 让管线知道「点赞增强包」是否已激活
        #   —— 激活时下载的 mp4 文件名里带点赞数。用 lambda 而不是布尔值，
        #   是因为此刻授权还没加载完（_apply_tier 在更后面），而且换码后
        #   要立刻生效，不能缓存死。
        self.pipeline = Pipeline(
            self.cfg.download_dir, on_event=self._on_pipeline_event,
            like_stats_getter=lambda: bool(getattr(self, "_like_stats_ok", False)))

        self.addon = SphAddon(self.pipeline, on_capture=self._on_capture,
                              auto_download=self.cfg.auto_download,
                              allow_images=self.cfg.download_images,
                              # ★ v3.4.6：小程序短剧（绿泡泡）独立授权
                              allow_miniapp=self._has_miniapp())
        # ★ v3.4.4：重复命中也通知 GUI（刷新统计数，不插新行）
        self.addon.on_duplicate = self._on_duplicate

        # ★ v2.8.0：小程序短剧落盘目录 + 清单回调
        #   ⚠ 必须放在 addon 创建**之后**！
        #   v2.7.8 曾把这段放在 self.addon 还是 None 时执行，
        #   AttributeError 被 except 吞掉 → out_dir 一直是 None
        #   → 文件全存到了程序目录/downloads（客户找不到，2026-10-30 实测）。
        try:
            if self.addon is not None:
                self.addon.out_dir = self.cfg.download_dir
                self.addon.on_miniapp = (lambda ep, path, size:
                                         self.ui_q.put(("miniapp_saved", ep, path, size)))
        except Exception as e:                      # noqa: BLE001
            self.push_log("warn", f"小程序短剧目录注入失败：{e}")
        self.addon.natural_capture = self.cfg.natural_capture
        # ★ v2.2.5：把授权门禁交给 addon，堵住「自动下载绕过授权」的漏洞
        self.addon.license_check = self._has_download_license
        # ★ v2.2.11：bridge 全量诊断开关（共用「开启原始数据记录.txt」）
        #   打开后，所有非视频的 bridge 调用也落盘到 diag_bridge/，
        #   用于定位评论等数据类型走哪个 cmdName。
        try:
            self.addon._bridge_diag = self._diag_raw_enabled()
            if self.addon._bridge_diag:
                self.push_log(
                    "info",
                    "🔬 bridge 诊断已开启：所有 bridge 调用会写入 diag_bridge/"
                    "（用于定位评论接口，用完请删「开启原始数据记录.txt」）")
        except Exception:
            pass
        # 自动下载提交前的跨会话去重（records.json 已有同视频/链接 → 不重复下载）
        self.addon.duplicate_check = self._is_known_video
        # ★ v2.2.12：评论回调（解析线程调用）→ 入队，主线程写清单
        self.addon.on_comments = self._on_comments
        # ★ v2.2.16：让 addon 能用评论 payload 里的视频 ID 找到正确记录
        self.addon.resolve_video_by_ids = self._resolve_video_by_ids

        # 档位显示/状态栏首次刷新（此时 self.addon 已就绪）
        self._refresh_limit_display()

        # ★ v2.2.0：清理过期的断点文件（.tmp）
        #   保留 .tmp 能续传，但失败任务多了会占磁盘 →
        #   启动时清掉 7 天以上的残留（正在用的不受影响，改不了 mtime）
        try:
            threading.Thread(target=self._cleanup_stale_tmp, daemon=True).start()
        except Exception:
            pass

        # ★ v2.1.8：配置文件读取异常必须在界面上讲明白
        #   否则客户看到"授权没了"只会以为是自己码坏了 / 软件坏了，
        #   实际是 config.json 丢失或损坏（已从 .bak 恢复或需重新激活）。
        _cerr = getattr(self.cfg, "_config_load_error", "")
        if _cerr:
            try:
                self.push_log("warn", "⚠ " + _cerr)
                # 延迟一点弹窗，等主窗口画完再弹（否则弹窗可能跑到主窗后面）
                self.root.after(600, lambda m=_cerr: mb.showwarning(
                    "配置文件异常",
                    m + "\n\n"
                    "当前配置路径：\n"
                    f"{CONFIG_FILE}\n\n"
                    "如果授权需要重新激活，请点「🔑 授权管理」粘贴你原来"
                    "的授权码（同一个码可以重复激活，不会失效）。",
                    parent=self.root))
            except Exception:
                pass

        threading.Thread(target=self._check_ca, daemon=True).start()

        # ★ v3.4.18：上次若被强杀/崩溃，系统代理可能被留在 127.0.0.1:8899
        #   而端口没人监听 —— 表现是「整台电脑突然上不了网」，用户根本
        #   想不到是抓取工具干的（2026-11-24 本机就是这么断的）。
        #   启动时查一次，命中就在日志里直接给可点的解法。
        try:
            from .proxy_manager import stale_self_proxy
            if stale_self_proxy(config.PROXY_PORT):
                _m = ("⚠ 系统代理还指着本工具地址 127.0.0.1:"
                      f"{config.PROXY_PORT}，但那个端口没在跑 —— "
                      "浏览器/微信现在应该上不了网。点【恢复网络代理】即可修好"
                      "（不会动你的聊天记录和下载文件）。")
                self.push_log("warn", _m)
                self.root.after(900, lambda m=_m: mb.showwarning(
                    "系统代理没有还原", m + "\n\n"
                    "原因：上一次抓取时程序被强制结束/崩溃，来不及还原代理。\n"
                    "你自己的 Clash/VPN 需要到它自己的界面里重新开启。",
                    parent=self.root))
        except Exception:
            pass

        # 兜底：解释器异常退出（未捕获异常等）时尽力恢复系统代理，
        # 避免浏览器/微信一直指向已死的代理而无法联网。
        import atexit

        def _safety_proxy_cleanup():
            try:
                eng = self.engine
                if eng.pm is not None and not eng._running:
                    eng.pm.cleanup()
                    eng.pm = None
            except Exception:
                pass

        atexit.register(_safety_proxy_cleanup)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(self.POLL_MS, self._poll)

    # ---------------- 列表上限档位（v2.0.17，客户端不可自配） ----------------
    def _limit_text(self, n=None) -> str:
        """档位容量文案（纯数字，如「1000」）；n 省略时取当前档位。"""
        n = self.store.max_records if n is None else int(n)
        return str(n)

    def _tier_name_of(self, n=None) -> str:
        """档位名称（轻量/标准/旗舰/至尊）；n 省略时取当前档位。"""
        n = self.store.max_records if n is None else int(n)
        return config.name_of(n)

    def _has_other_product(self) -> bool:
        """是否激活了视频号以外的产品线（公众号/抖音/B 站/小鹅通…）。

        ★ v3.3.0：只买 B 站码的客户，视频号确实是「未授权」，
          但直接写「未授权」会让他以为**整单没生效**。
          所以显示档位时要加限定词「视频号未授权」。
        ★ 遍历 lic.PRODUCT_LABELS（唯一事实源），新加产品线不用改这里。
        """
        for p in sorted(lic.PRODUCT_LABELS):
            if int(p) == int(lic.PRODUCT_VIDEO):
                continue
            try:
                if self._license_info(p):
                    return True
            except Exception as _e:                  # noqa: BLE001
                logger.warn(f"其它产品线授权判定失败（{p}）：{_e}")
        return False

    def _tier_label_of(self, n=None) -> str:
        """档位完整展示名（如「标准（1000 条）」）。"""
        n = self.store.max_records if n is None else int(n)
        base = config.label_of(n)
        # n<=0 = 视频号未授权。已经买了别的产品时，限定成「视频号未授权」，
        # 免得客户以为"码没激活"（v3.3.0）
        if n <= 0 and self._has_other_product():
            return "视频号" + base
        return base

    def _license_info(self, product: int = None):
        """授权解析（v2.0.19：按产品线）。

        product=None → 返回**任一有效产品**的信息（优先视频号），用于
                       界面通用展示；两条产品线的产品号都在返回值里。
        product=N    → 只返回该产品线的授权信息（无/无效 → None）。

        ★ 为什么按产品线：视频号与公众号是两条独立产品线，各自一个码；
          以前读单个 license_code，激活一个就把另一个顶掉（实测 bug）。

        ★ v2.0.19 设备绑定：绑定码若与本机不匹配，**视为无效授权**
          （返回 None → 档位回落到默认档、公众号功能锁定）。
          这样"拷到别人电脑上"的绑定码自动失效，无需额外流程。
          取不到本机设备码时不判失败（宁可放过，不可误伤）。
        """
        if product is not None:
            code = self.cfg.code_of(product)
            info = lic.verify_code(code) if code else None
            if info and int(info.get("product") or 0) == int(product):
                return self._check_bound(info)
            return None
        # 无指定产品：按「信息量」优先取，视频号 → 公众号 → 抖音 → B 站 → 小鹅通
        # ★ v3.3.0：补上抖音/B 站 —— 只买了 B 站码的客户，通用展示区
        #   原本会显示「未授权」，让人以为码没激活成功。
        # ★ v3.4.0（P59-⑤ 又重演了一次）：加小鹅通时这行又漏了。
        #   现在不再手写元组，直接遍历 lic.PRODUCT_LABELS（唯一事实源），
        #   以后再加产品线（如 ClassIn）**不需要**回来改这里。
        for p in sorted(lic.PRODUCT_LABELS):
            code = self.cfg.code_of(p)
            info = lic.verify_code(code) if code else None
            if info:
                return self._check_bound(info)
        return None

    def _check_bound(self, info):
        """设备绑定校验（info 无效 / 非绑定码 → 原样返回；不匹配 → None）。

        ⚠️ 性能：设备采集要调 PowerShell（200~500ms），而 _license_info()
        会被界面频繁调用（状态栏、横幅等），**必须缓存**，只采一次。

        ★ v2.0.19：传**分量列表**给 check_device，才能享受"4 项取 2"的
        抗硬件变动能力（客户换硬盘/重装系统不会被误判为换机）。
        """
        if not info or not info.get("device_bound"):
            return info
        comps = getattr(self, "_dev_comps_cache", None)
        if comps is None:
            try:
                from . import telemetry as _tel
                comps = _tel.device_components()
            except Exception:
                comps = []
            self._dev_comps_cache = comps
        ok, _why = lic.check_device(info, components=comps)
        return info if ok else None

    def _license_expired(self) -> bool:
        """当前视频号授权是否过期（档位相关）。"""
        info = self._license_info(lic.PRODUCT_VIDEO)
        if not info:
            return False
        return lic.license_expired(
            info["days"], self.cfg.activated_at_of(lic.PRODUCT_VIDEO))

    def _resolve_tier(self) -> int:
        """档位解析（唯一入口）：
        ① 构建预置档位（写死）→ 用它
        ② 有效授权码（未过期）→ 用码里的档位
        ③ 否则 → 构建默认档（一般 500）

        ★ v2.0.19 关键修复：**公众号产品不影响视频号档位**。
          公众号码的 tier 是 0（不分档），如果直接返回 0，界面会显示
          "上限 0 条"、逻辑上等于一条视频都抓不进来（2026-10-17 实测 bug：
          客户粘了公众号码后列表上限从 500 变成 0）。
          公众号产品与视频号档位是两回事 → 遇到公众号码，档位回落到
          构建默认档（未买视频号就该是最小档），而不是 0。
        """
        if self.cfg.locked_max_records is not None:
            return self.cfg.locked_max_records
        # 档位只跟**视频号**产品线有关（公众号不分档）
        info = self._license_info(lic.PRODUCT_VIDEO)
        if info and not self._license_expired():
            tier = int(info.get("tier") or 0)
            if tier > 0:
                return tier
        return self.cfg.default_max_records
        return self.cfg.default_max_records

    def _tier_source_text(self) -> str:
        """档位来源文案（界面提示用）。"""
        if self.cfg.locked_max_records is not None:
            return "版本预置"
        info = self._license_info()
        if not info:
            return "未授权 · 默认档"
        if self._license_expired():
            return "授权已过期 · 默认档"
        # ★ v3.3.0：只有 B 站/抖音码时，档位仍是默认档，但人确实付过钱，
        #   写「已授权」会让人误会视频号也开通了 → 明确说清是别的产品
        p = int(info.get("product") or 0)
        if p in (lic.PRODUCT_BILIBILI, lic.PRODUCT_DOUYIN,
                 lic.PRODUCT_MP_ARTICLE, lic.PRODUCT_XIAOE):
            name = lic.PRODUCT_LABELS.get(p, "其它产品")
            return f"{name}已授权 · 视频号默认档"
        if info["days"]:
            left = lic.days_left(info["days"], self.cfg.license_activated_at)
            return f"已授权 · 剩余 {left} 天"
        return "已授权 · 永久"

    def _refresh_limit_hint(self):
        """档位说明文案（随档位/授权状态变化）。"""
        n = self.store.max_records
        # v2.0.19：公众号产品不涉及视频号档位，说明文案要写清楚，
        # 否则客户看到「满 500 条即停止」会以为公众号视频也受限。
        info = self._license_info()
        if info and lic.is_mp_product(info) and not self._license_expired():
            head = ("当前授权为「公众号视频版」，不含视频号功能"
                    f"（视频号保持默认档 {n} 条）")
        else:
            head = (f"满 {n} 条即停止加载后续视频"
                    f"（删掉部分记录后可继续加载）")
        try:
            # ★ v3.1.4：未授权（n<=0）时**不再**显示"满 0 条即停止加载后续
            #   视频…" —— 那句话既不对（0 条不是上限，是不能下载）又长，
            #   把这一行挤到后面「打开文件夹」都快看不见了。
            #   左侧 label 已经写着"未授权（可捕获，不能下载）"，
            #   右边就是琥珀色的「🔑 授权管理」按钮，中间不需要再解释。
            if n <= 0:
                self.limit_hint.config(text="")
            else:
                self.limit_hint.config(text=f"{head}　｜　{self._tier_source_text()}")
        except Exception as _e:                      # noqa: BLE001
            logger.warn(f"列表明细提示刷新失败: {_e}")
        try:
            self.limit_value_lbl.config(text=self._tier_label_of(n))
        except Exception as _e:                      # noqa: BLE001
            logger.warn(f"列表档位文字刷新失败: {_e}")
        try:
            # 「🔑 授权管理」按钮文案随授权状态变化：未授权→「🔑 授权管理」，
            # 已授权→「🔑 授权管理」（保持一致，状态在提示里体现）
            self.btn_license.config(text="🔑 授权管理")
        except Exception as _e:                      # noqa: BLE001
            logger.warn(f"授权管理按钮文字刷新失败: {_e}")

    def _refresh_limit_display(self):
        """界面控件建好后的首次刷新（等价 _refresh_limit_hint + 状态栏）。"""
        self._refresh_limit_hint()
        self._update_status_bar()

    def _apply_tier(self, n: int, reason: str):
        """切换生效档位（**立即生效，无需重启**）：调小会裁掉最旧记录
        （只删列表记录，磁盘文件保留）。"""
        old = self.store.max_records
        if int(n) == old:
            self._refresh_limit_hint()
            self._update_status_bar()
            return
        removed = self.store.set_max_records(n)
        self._drop_records_ui(removed)
        self._limit_warned = False          # 新档位下允许再次提示满档
        self._full_event_pending = False
        self._force_save()
        if removed:
            self.push_log("warn",
                          f"列表上限 {config.label_of(old)} → "
                          f"{config.label_of(n)}："
                          f"已裁掉最旧的 {len(removed)} 条记录（磁盘文件保留）")
        self.push_log("ok", f"列表上限 {config.label_of(old)} → "
                            f"{config.label_of(n)}（{reason}）")
        if not self.store.is_full():
            self.push_log("ok", "✅ 列表未满，已恢复加载新捕获的视频（无需重启）")
        # ★ v2.1.6：升档后若批量是被满档停的 → 自动恢复
        #   （_apply_tier 不一定经过 _after_records_removed，这里必须显式调一次）
        self._maybe_resume_batch()
        self._refresh_limit_hint()
        self._update_status_bar()

    def _clear_license(self, product: int = None):
        """清除授权（售后用）：回落到默认档。返回是否真的清除过。

        product=None → 清除**所有**产品线的授权（旧行为）
        product=N    → 只清除该产品线，另一条产品线保持不变

        ★ v2.0.19：必须同时清 license_codes（按产品线存的码）——
          只清旧的 license_code 字段会导致「点了清除授权但实际还有效」
          （2026-10-17 修复）。
        """
        had = bool((self.cfg.license_codes or {}).get(
            int(product))) if product is not None else bool(self.cfg.license_codes)
        if not had and not getattr(self.cfg, "license_code", ""):
            return False

        if product is None:
            self.cfg.license_codes = {}
            self.cfg.license_activated_at = {}
            self.cfg.license_code = ""
            self.cfg.license_activated_at_legacy = 0.0
            self.push_log("warn", "🗑 已清除全部授权，档位回落到默认档")
        else:
            try:
                self.cfg.license_codes.pop(int(product), None)
                self.cfg.license_activated_at.pop(int(product), None)
            except Exception:
                pass
            name = lic.PRODUCT_LABELS.get(int(product), f"产品{product}")
            self.push_log("warn", f"🗑 已清除「{name}」授权")
        self.cfg.save()
        self._apply_tier(self._resolve_tier(), reason="清除授权")
        try:
            self._refresh_mp_button()
            self._refresh_dy_button()
            self._refresh_bili_button()
            self._refresh_xiaoe_button()
            self._refresh_mini_button()
            self._like_stats_ok = self._has_like_stats()
            self._refresh_like_column()
            self._refresh_watermark()
        except Exception:
            pass
        return True

    # ---------------- 授权管理弹窗（v2.0.17） ----------------
    def _on_license_input(self):
        """「🔑 授权管理」：查看当前授权 / 更换授权码 / 清除授权。

        换码**立即生效、无需重启**：激活后直接刷新列表上限与界面状态。
        """
        if self.cfg.locked_max_records is not None:
            mb.showinfo(
                "无需授权",
                f"本版本档位已由发布方预置为「{config.label_of(self.cfg.locked_max_records)}」，"
                "无需（也不能）输入授权码。")
            return

        win = tk.Toplevel(self.root)
        win.title("授权管理")
        win.transient(self.root)
        win.resizable(False, False)

        pad = ttk.Frame(win, padding=14)
        pad.pack(fill="both", expand=True)

        info = self._license_info()
        cur_label = config.label_of(self.store.max_records)
        source = self._tier_source_text()

        # ---- 当前状态区 ----
        ttk.Label(pad, text="当前档位：", font=("Microsoft YaHei UI", 9)).grid(
            row=0, column=0, sticky="e", pady=(0, 2))
        ttk.Label(pad, text=cur_label,
                  font=("Microsoft YaHei UI", 10, "bold"),
                  foreground="#0f766e").grid(row=0, column=1, columnspan=3,
                                             sticky="w", pady=(0, 2))
        ttk.Label(pad, text="授权状态：").grid(row=1, column=0, sticky="e",
                                               pady=(0, 2))
        ttk.Label(pad, text=source, foreground="#374151").grid(
            row=1, column=1, columnspan=3, sticky="w", pady=(0, 2))

        # ---- 功能授权（v2.0.19 起；★ v2.6.3 加抖音 + 点赞增强包）----
        # 四个能力各自独立授权，这里一次性列出客户到底买了哪些：
        #   视频号 ✓/✗ · 公众号视频 ✓/✗ · 抖音 ✓/✗ · 点赞增强包 ✓/✗
        _has_vc = lic.has_feature(info, lic.FLAG_VIDEO_CHANNEL) or info is None
        _has_mp = lic.has_feature(info, lic.FLAG_MP_ARTICLE_VIDEO)
        # ★ 抖音、点赞增强包：能力位/产品线可能存在于**另一个码**里
        #   （方案 A 叠加售卖），所以要遍历所有已激活的码，不能只看 info。
        _has_dy = _has_like = _has_bili = _has_x = False
        try:
            for _c in self._all_license_codes():
                _i = lic.verify_code(_c)
                if not _i:
                    continue
                if lic.is_douyin_product(_i):
                    _has_dy = True
                if lic.is_bilibili_product(_i):
                    _has_bili = True
                if lic.is_xiaoe_product(_i):
                    _has_x = True
                if lic.has_capability(_i, lic.CAP_LIKE_STATS):
                    _has_like = True
        except Exception as _e:                      # noqa: BLE001
            logger.warn(f"功能授权列表遍历失败（按未授权显示）：{_e}")
        feat_row = ttk.Frame(pad)
        feat_row.grid(row=1, column=2, columnspan=2, sticky="w",
                      padx=(12, 0), pady=(0, 2))
        ttk.Label(feat_row, text="功能：", foreground="#6b7280",
                  font=("Microsoft YaHei UI", 8)).pack(side="left")

        def _feat(txt, on, tip, buy=None):
            lb = ttk.Label(
                feat_row, text=txt + ("√" if on else "✗"),
                foreground="#0f766e" if on else "#b91c1c",
                font=("Microsoft YaHei UI", 8, "bold" if not on else "normal"))
            lb.pack(side="left", padx=(6, 0))
            self._tt(lb, tip)
            # ★ v2.6.3：未授权的功能点一下就出购买引导（客户不用回主界面找）
            if not on and buy:
                def _click(_e=None, _t=txt, _b=buy):
                    try:
                        mb.showinfo(
                            f"{_t}（未授权）",
                            _b + "\n\n激活方法：\n"
                            "  在本页下方输入框粘贴授权码 → 点【激活】，立即生效。\n"
                            "  （可与已有授权码共存，不会覆盖）")
                    except Exception:
                        pass
                lb.configure(cursor="hand2")
                lb.bind("<Button-1>", _click)
            return lb

        ttk.Label(feat_row, text="视频号" + ("√" if _has_vc else "✗"),
                  foreground="#0f766e" if _has_vc else "#9ca3af",
                  font=("Microsoft YaHei UI", 8)).pack(side="left")
        _feat("公众号视频", _has_mp,
              "公众号文章正文里的视频下载（独立授权，与视频号分开）",
              "「公众号视频」是独立产品，与视频号分开销售。\n\n"
              "如需使用，请联系发布方购买「公众号视频」授权码。")
        _feat("抖音", _has_dy,
              "抖音批量下载（独立授权）\n未授权请联系发布方购买「抖音批量下载版」授权码",
              "「抖音批量下载」是独立产品，需专用授权码\n"
              "（视频号码不能下抖音，抖音码也不能抓视频号）。\n\n"
              "支持：粘贴链接批量下载、1080P 音视频合一、\n"
              "      登录后可提高限额、不需要装证书。\n\n"
              "如需使用，请联系发布方购买「抖音批量下载版」授权码。")
        # ★ v3.3.0：B 站独立产品（客户要求「B 站也单独卖」）
        _feat("B站", _has_bili,
              "B 站视频下载（独立授权）\n"
              "未授权请联系发布方购买「B 站视频下载」授权码",
              "「B 站视频下载」是独立产品，需专用授权码\n"
              "（视频号码不能下 B 站，B 站码也不能抓视频号）。\n\n"
              "支持：粘贴 BV 号/链接/b23.tv 短链/分享文案，\n"
              "      单条 + 多P 合集、断点续传、不需要装证书。\n"
              "免登录最高 720P。\n\n"
              "如需使用，请联系发布方购买「B 站视频下载」授权码。")
        # ★ v3.4.0：小鹅通独立产品（客户要求「每个平台单独授权」）
        _feat("小鹅通", _has_x,
              "小鹅通课程下载（独立授权）\n"
              "未授权请联系发布方购买「小鹅通课程下载」授权码",
              "「小鹅通课程下载」是独立产品，需专用授权码\n"
              "（视频号码不含小鹅通，小鹅通码也抓不了视频号）。\n\n"
              "支持：粘贴课程视频链接（免费课免登录）、\n"
              "      多节批量、8 路并发下载、分片断点续传、\n"
              "      自动解密 AES-128 并转成 MP4。\n\n"
              "如需使用，请联系发布方购买「小鹅通课程下载」授权码。")
        _feat("点赞增强包", _has_like,
              "点赞/转发/推荐数展示 + 按点赞排序（增值功能）\n"
              "未授权请联系发布方购买「点赞增强包」授权码\n"
              "（与视频号授权叠加使用，不冲突）",
              "「点赞增强包」是增值功能，需单独授权码。\n\n"
              "作用：\n"
              "  · 列表显示每条视频的点赞 / 转发 / 推荐数\n"
              "  · 点「👍 点赞」表头即可按点赞数排序\n"
              "  · 用途：一眼挑出高赞视频优先下载，判断选题价值\n\n"
              "与视频号基础授权**叠加使用**，不会覆盖、不冲突。\n\n"
              "如需使用，请联系发布方购买「点赞增强包」授权码。")

        # ---- 本机设备码（v2.0.19 设备绑定）----
        # 客户买绑定版时，需要把这个码发给作者，作者据此生成绑定码。
        # 放在显眼处 + 一键复制按钮，避免客户手抄出错。
        try:
            from . import telemetry as _tel
            # 一次采集，同时得到展示码和绑定串（PowerShell 200~500ms，别采两遍）
            import hashlib as _hl
            _comps0 = _tel.device_components()
            _fp = _hl.sha256("|".join(_comps0).encode()).hexdigest()
            _dev_txt = _tel.device_display(_fp) or "（读取失败）"
            _tok = _tel.bind_token(_comps0)
        except Exception:
            _dev_txt = "（读取失败）"
            _tok = ""
        ttk.Label(pad, text="本机设备码：").grid(row=2, column=0, sticky="e",
                                            pady=(0, 4))
        Lbl(pad, text=_dev_txt, fg="#1e3a5f",
                 font=("Consolas", 11, "bold")).grid(
            row=2, column=1, sticky="w", pady=(0, 4))

        def _copy_dev():
            # 用已缓存的绑定串（避免重复采集：PowerShell 每次 200~500ms）
            txt = f"{_dev_txt}" + (f"  (绑定串 {_tok})" if _tok else "")
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(txt)
                hint_var.set(f"✅ 已复制：{txt}")
            except Exception:
                hint_var.set("复制失败，请手动选中设备码复制")

        _dev_btn = ttk.Button(pad, text="📋 复制", width=8, command=_copy_dev)
        _dev_btn.grid(row=2, column=2, sticky="w", padx=(8, 0), pady=(0, 4))
        self._tt(_dev_btn,
                 "复制本机设备码 + 绑定串，发给发布方开通「设备绑定版」授权。\n"
                 "绑定后该授权码只能在本机使用；换电脑请联系发布方重新绑定。")
        # 绑定串（v2.0.19）：8 位十六进制，用于"4 项取 2"的宽容比对
        try:
            from . import telemetry as _tel2
            _tok = _tel2.bind_token()
        except Exception:
            _tok = ""
        if _tok:
            Lbl(pad, text=f"（绑定串 {_tok}）", fg="#9ca3af",
                     font=("Consolas", 9)).grid(
                row=2, column=3, sticky="w", padx=(6, 0), pady=(0, 4))
        else:
            ttk.Label(pad, text="（购买设备绑定版时需发给发布方；普通版可忽略）",
                      foreground="#9ca3af").grid(row=2, column=3, sticky="w",
                                                  padx=(6, 0), pady=(0, 4))

        # ---- 当前授权码 ----
        ttk.Label(pad, text="当前授权码：").grid(row=3, column=0, sticky="e",
                                                 pady=(0, 8))
        code_shown = (info["code"] if info else
                      (getattr(self.cfg, "license_code", "") or "（未输入）"))
        code_var = tk.StringVar(value=code_shown)
        code_entry = ttk.Entry(pad, textvariable=code_var, width=44,
                               state="readonly")
        code_entry.grid(row=3, column=1, columnspan=3, sticky="we", pady=(0, 8))

        ttk.Separator(pad, orient="horizontal").grid(
            row=4, column=0, columnspan=4, sticky="we", pady=(2, 10))

        # ---- 更换授权码区 ----
        ttk.Label(pad, text="更换授权码：",
                  font=("Microsoft YaHei UI", 9, "bold")).grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(0, 4))
        ttk.Label(pad, text="把发布方发来的授权码粘到下面，点「激活」立即生效"
                           "（无需重启）：",
                  foreground="#6b7280", wraplength=380, justify="left").grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(0, 4))

        new_var = tk.StringVar()
        new_entry = ttk.Entry(pad, textvariable=new_var, width=44)
        new_entry.grid(row=6, column=0, columnspan=4, sticky="we", pady=(0, 4))

        hint_var = tk.StringVar(value="")
        hint_lbl = ttk.Label(pad, textvariable=hint_var, foreground="#b91c1c",
                             wraplength=380, justify="left")
        hint_lbl.grid(row=7, column=0, columnspan=4, sticky="w", pady=(0, 8))

        def do_activate():
            code = (new_var.get() or "").strip()
            if not code:
                hint_var.set("请先输入授权码。")
                return
            info2 = lic.verify_code(code)
            if not info2:
                hint_var.set("❌ 授权码无效：请核对是否完整复制"
                             "（含 SPHDL- 前缀，注意区分 0/O、1/I）。")
                return
            old_label = config.label_of(self.store.max_records)
            self._activate_license(code)          # 立即生效（无需重启）
            new_label = config.label_of(self.store.max_records)
            hint_var.set("")
            code_var.set(info2["code"])
            mb.showinfo(
                "授权成功",
                f"授权码已生效（无需重启）。\n\n"
                f"档位：{old_label}  →  {new_label}\n"
                f"有效期：{'永久' if not info2['days'] else str(info2['days']) + ' 天（自首次激活）'}\n\n"
                f"当前列表上限 {self.store.max_records} 条，"
                + ("已恢复加载新捕获的视频。"
                   if not self.store.is_full() else "列表仍处于满档状态。"),
                parent=win)
            win.destroy()

        def do_paste():
            """从剪贴板取码填入输入框（客户从微信复制后一键贴上）。"""
            try:
                txt = self.root.clipboard_get()
            except Exception:
                txt = ""
            txt = (txt or "").strip()
            if not txt:
                hint_var.set("剪贴板为空，请先复制授权码（选中后 Ctrl+C）。")
                return
            new_var.set(txt)
            hint_var.set("")

        def do_clear():
            if not mb.askyesno(
                    "清除授权",
                    f"确定清除当前授权码吗？\n\n"
                    f"清除后档位回落到默认档（{config.label_of(self.cfg.default_max_records)}），"
                    "超出部分记录会被裁掉（磁盘文件保留）。\n"
                    "如需恢复请重新输入授权码。",
                    parent=win):
                return
            if self._clear_license():
                code_var.set("（未输入）")
                new_var.set("")
                hint_var.set("")
                mb.showinfo("已清除授权",
                                    f"档位已回落到 {config.label_of(self.store.max_records)}。",
                                    parent=win)

        btns = ttk.Frame(pad)
        btns.grid(row=9, column=0, columnspan=4, sticky="we", pady=(2, 0))
        ttk.Button(btns, text="激活", width=10,
                   command=do_activate).pack(side="left")
        ttk.Button(btns, text="📋 粘贴并激活", width=14,
                   command=lambda: (do_paste(), do_activate())[-1]).pack(
            side="left", padx=6)
        ttk.Button(btns, text="🗑 清除授权", width=12,
                   command=do_clear).pack(side="left", padx=6)
        ttk.Button(btns, text="关闭", width=8,
                   command=win.destroy).pack(side="right")

        new_entry.focus_set()
        win.bind("<Return>", lambda e: do_activate())
        win.update_idletasks()
        # 居中到主窗
        try:
            x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_width()) // 2
            y = self.root.winfo_rooty() + 80
            win.geometry(f"+{max(0, x)}+{max(0, y)}")
        except Exception:
            pass

    def _activate_license(self, code: str) -> bool:
        """校验并激活授权码（供界面按钮与测试调用）。成功返回 True。

        换码立即生效（调 _apply_tier 刷新内存档位与界面），**无需重启**。

        ★ v2.0.19：按**产品线**分别保存 —— 激活视频号码不会顶掉公众号码，
          反之亦然（2026-10-17 客户实测 bug：激活视频号码后公众号授权消失）。
        """
        info = lic.verify_code(code)
        if not info:
            self.push_log("error", "❌ 授权码校验失败（格式/签名不符），授权不变")
            return False

        prod = int(info.get("product") or lic.PRODUCT_VIDEO)

        # ★ v2.0.19 设备绑定校验：绑定码必须在本机激活
        #   传分量列表 → 支持"4 项取 2"，抗硬件变动（换硬盘/重装系统仍可用）
        #   取不到本机设备信息时不阻止（宁可放过，不可误伤正版客户）。
        try:
            from . import telemetry as _tel
            _comps = _tel.device_components()
            _dev = _tel.device_display()
        except Exception:
            _comps, _dev = [], ""
        _ok, _why = lic.check_device(info, _dev, components=_comps)
        if not _ok:
            self.push_log("error", "❌ 该授权码绑定的不是本机：" + _why.replace("\n", " "))
            try:
                mb.showerror(
                    "授权码与本机不匹配",
                    _why + f"\n\n本机设备码：{_dev or '（读取失败）'}\n\n"
                    "如需在本机使用，请把上面的设备码发给发布方重新绑定。")
            except Exception:
                pass
            return False

        # ★ v2.0.19 台数上限校验：限台数码必须联网确认还有余量
        #   （"最多 N 台"无法纯离线实现 —— 本机不知道别的机器用过没有。
        #    服务器不可达时放行，不因网络问题拦正版客户。）
        if info.get("device_limited") and info.get("max_devices"):
            self.push_log(
                "info", f"🔍 校验设备数（此码允许 {info['max_devices']} 台）…")
            try:
                _allowed, _lmsg, _linfo = _tel.check_device_limit(
                    info["code"], info["max_devices"],
                    version=__import__("sphdl").__version__)
            except Exception as _e:                        # noqa: BLE001
                _allowed, _lmsg, _linfo = True, "", {}
                self.push_log("warn", f"⚠ 设备数校验异常（已放行）：{_e}")
            if not _allowed:
                self.push_log("error", "❌ " + _lmsg.replace("\n", " "))
                try:
                    mb.showerror("设备数已达上限", _lmsg)
                except Exception:
                    pass
                return False
            _used = (_linfo or {}).get("devices")
            _rem = (_linfo or {}).get("remaining")
            if _used is not None:
                self.push_log(
                    "info", f"✅ 设备数校验通过：已用 {_used}/"
                            f"{info['max_devices']} 台"
                            + (f"，还可激活 {_rem} 台" if _rem is not None else ""))
            else:
                self.push_log("warn", "⚠ 无法连接授权服务器，本次跳过台数校验"
                                      "（离线可用，联网后会自动记录）")

        # 该产品线是否首次激活（决定要不要记 activated_at 起点）
        first_activation = not self.cfg.code_of(prod) \
            or not self.cfg.activated_at_of(prod)
        self.cfg.set_code(prod, info["code"])
        if first_activation:
            self.cfg.set_activated_at(prod, time.time())
        # 兼容旧字段：记住"最近一次激活的码"
        self.cfg.license_code = info["code"]
        self.cfg.save()

        # 日志：按产品线分别说清楚，避免客户以为自己买了视频号却没生效
        # ★ v3.3.0：不分档的产品用产品名（B 站/抖音/公众号），
        #   视频号仍用档位名 —— 别把「轻量版（500 条）」换成「视频号下载」，
        #   客户要靠档位名确认买的是哪一档。
        name = (config.label_of(info["tier"])
                if prod == lic.PRODUCT_VIDEO
                else lic.PRODUCT_LABELS.get(prod, "未知产品"))
        # 其它产品线已经激活的，明确告诉客户「没被顶掉」
        # ★ v3.3.0：原来只判「另一条」= 视频号/公众号二选一，
        #   现在有 4 条产品线，改成把剩余的都说出来。
        _others = [p for p in lic.PRODUCT_LABELS
                   if p != prod and self.cfg.code_of(p)]
        other_txt = ""
        if _others:
            _names = "、".join(lic.PRODUCT_LABELS[p] for p in _others)
            other_txt = f"（其它已激活授权保持不变：{_names}）"
        self.push_log("ok",
                      f"🔑 授权成功：{name}，"
                      + ("永久有效" if not info["days"]
                         else f"{info['days']} 天（自首次激活）")
                      + other_txt)

        # 档位统一由 _resolve_tier() 决定（内部已处理不分档产品）：
        #   · 视频号码 → 用码里的档位
        #   · 公众号/抖音/B站码 → 回落到默认档，**绝不设成 0**
        #     （这类码 tier=0，误用会把上限设成 0 —— 客户实测过的 bug）
        self._apply_tier(self._resolve_tier(),
                         reason=("非视频号产品（不影响视频号档位）"
                                 if prod != lic.PRODUCT_VIDEO
                                 else "授权码解锁"))

        # 换码后刷新各功能按钮（可能新解锁/失去该功能）+ 顶部防盗横幅
        try:
            self._refresh_mp_button()
            self._refresh_dy_button()
            self._refresh_bili_button()
            self._refresh_xiaoe_button()
            self._refresh_mini_button()
            self._like_stats_ok = self._has_like_stats()
            self._refresh_like_column()
            self._refresh_watermark()
        except Exception:
            pass
        # 激活上报（防盗版追溯）。总开关关闭时为空操作。
        try:
            from . import telemetry as _tel
            _tel.report_activation(
                info["code"],
                version=__import__("sphdl").__version__,
                max_devices=info.get("max_devices"))
        except Exception:
            pass
        return True

    # ---------------- 跨线程安全工具 ----------------
    def push_event(self, item):
        self.ui_q.put(item)

    # ---------- ★ v2.2.12 评论 ----------
    def _on_comments(self, video_key: str, comments: list, total):
        """（解析线程调用）把新评论投递给主线程写进清单。

        ★ 不能在解析线程直接改 self.store / Treeview —— tkinter 非线程安全。
        """
        try:
            self.ui_q.put(("comments", video_key, comments, total))
        except Exception:
            pass

    def _apply_comments(self, video_key: str, comments: list, total):
        """（主线程）把评论合并进对应记录。"""
        rid = self._find_rid_by_video_key(video_key)
        if rid is None:
            return
        rec = self.store.items.get(rid)
        if rec is None:
            return
        cur = list(getattr(rec, "comments", []) or [])
        cur.extend(comments)
        rec.comments = cur
        if isinstance(total, int) and total >= 0:
            rec.comment_count = max(int(total), len(cur))
        else:
            rec.comment_count = max(len(cur), int(getattr(rec, "comment_count", 0) or 0))
        rec.comments_updated = time.strftime("%Y-%m-%d %H:%M:%S")
        self._dirty = True
        self._update_row(rid)

    def _resolve_video_by_ids(self, ids):
        """在一组候选 ID 里，找出当前清单中哪条记录匹配。

        ★ v2.2.16：评论 payload 带的是视频的 objectId / nonce 等，
          用它匹配记录，才不会把评论串到别的视频上。
        匹配顺序：video_id（md5sum）→ nonce_id → 都不中返回 None（走老逻辑）。
        """
        try:
            ids = {str(x) for x in (ids or set()) if x}
        except Exception:
            return None
        if not ids:
            return None
        for rid, r in self.store.items.items():
            vid = getattr(r, "video_id", "") or ""
            non = getattr(r, "nonce_id", "") or ""
            if vid and vid in ids:
                return vid
            if non and non in ids:
                return vid or non
        return None

    def _find_rid_by_video_key(self, key: str):
        """按 video_id（md5sum）或 url 找记录 id。"""
        if not key:
            return None
        for rid, r in self.store.items.items():
            if getattr(r, "video_id", "") == key or getattr(r, "url", "") == key:
                return rid
        return None

    # ---------- ★ v2.2.15 下载评论（批量）----------
    def _download_comments(self):
        """把选中视频的评论导出成文件，支持批量。

        输出（下载目录/评论/）：
          <标题>_评论.txt    给人看，回复用 └ 缩进
          <标题>_评论.json   给程序用，保留完整嵌套树

        客户需求（2026-10-23）：
          「需要有下载评论的按钮，并支持批量下载评论」
        """
        rids = self._selected_rids()
        if not rids:
            mb.showinfo(
                "提示",
                "请先在列表里选中视频（可 Ctrl/Shift 多选），再点「⬇ 下载评论」。\n\n"
                "提示：评论会在你于微信视频号里点开该视频评论区时自动抓取。")
            return
        # 只处理有评论的
        todo, empty = [], []
        for rid in rids:
            rec = self.store.items.get(rid)
            if rec is None:
                continue
            if getattr(rec, "comments", None):
                todo.append(rec)
            else:
                empty.append(rec)
        if not todo:
            mb.showwarning(
                "没有可导出的评论",
                f"选中的 {len(rids)} 条视频都还没有抓到评论。\n\n"
                "评论抓取方式：在微信视频号里点开该视频的评论区、往上翻几页，\n"
                "评论会自动进入清单，之后就能导出了。")
            return

        out_dir = Path(self.cfg.download_dir) / "评论"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:                      # noqa: BLE001
            mb.showerror("创建目录失败", str(e))
            return

        ok, fail = 0, []
        for rec in todo:
            try:
                base = _safe_filename(rec.title or rec.video_id or rec.id)
                comments = list(rec.comments or [])
                try:
                    from .parser import count_tree as _ct
                    n = _ct(comments)
                except Exception:
                    n = len(comments)
                total = int(getattr(rec, "comment_count", 0) or 0)
                # TXT
                flat = _flatten_comments(comments)
                txt = "\n".join(
                    [f"视频：{rec.title}",
                     f"评论总数：{total}（已捕获 {n} 条）",
                     f"导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
                     "-" * 50, ""] + flat)
                (out_dir / f"{base}_评论.txt").write_text(txt, encoding="utf-8")
                # JSON
                data = {"video_title": rec.title, "video_url": rec.url,
                        "comment_total": total, "captured": n,
                        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "comments": comments}
                (out_dir / f"{base}_评论.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                ok += 1
            except Exception as e:                  # noqa: BLE001
                fail.append(f"{rec.title[:20]}: {e}")

        msg = f"已导出 {ok} 个视频的评论 → {out_dir}"
        if empty:
            msg += f"\n（{len(empty)} 个视频还没有评论，已跳过）"
        if fail:
            msg += f"\n失败 {len(fail)} 个：\n" + "\n".join(fail[:5])
        self.push_log("ok", msg.split(chr(10))[0])
        mb.showinfo("下载评论完成", msg)

    def _show_comments(self, rid=None):
        """「查看评论」：弹出评论区窗口，风格对齐视频号。

        ★ v2.2.12 布局踩坑记录（别再犯）：
          用 pack 时——Canvas expand 会把底部按钮挤出可视区；
          改 grid 时——Canvas 里的 Frame 不会自动伸缩，评论整片消失。
          最终方案：**固定顺序的 pack（bottom 先、top 次、canvas 最后）**，
          并给 canvas 一个显式高度初值，让它有空间可画。
        """
        if rid is None:
            sel = self._selected_rids()
            if not sel:
                mb.showinfo(
                    "提示",
                    "请先在列表里选中一个视频，再点「💬 查看评论」")
                return
            rid = sel[0]
        rec = self.store.items.get(rid)
        if rec is None:
            return

        win = tk.Toplevel(self.root)
        win.title(f"评论区 — {rec.title[:30]}")
        win.geometry("620x760")
        win.minsize(520, 460)

        comments = list(getattr(rec, "comments", []) or [])
        # ★ v2.2.14：n 要含嵌套回复（粉丝互相对答），不能只数根评论
        try:
            from .parser import count_tree as _ct
            n = _ct(comments)
        except Exception:
            n = len(comments)
        total = int(getattr(rec, "comment_count", 0) or 0)

        # ① 最底部：按钮栏（必须先 pack，否则被中间区挤掉）
        bt = tk.Frame(win, bg="#ffffff", height=48)
        bt.pack(fill="x", side="bottom")
        bt.pack_propagate(False)
        tk.Frame(win, bg="#e5e7eb", height=1).pack(fill="x", side="bottom")

        # ② 顶部：标题 + 评论数
        head = tk.Frame(win, bg="#ffffff")
        head.pack(fill="x", side="top")
        Lbl(head, text=rec.title[:100], bg="#ffffff", fg="#111827",
                 font=("Microsoft YaHei UI", 10, "bold"),
                 wraplength=570, justify="left", anchor="w"
                 ).pack(fill="x", padx=14, pady=(12, 4))
        cnt_txt = f"{total} 条评论" if total > n else f"{n} 条评论"
        if total > n:
            cnt_txt += f"（已捕获 {n} 条，翻评论区可继续抓）"
        Lbl(head, text=cnt_txt, bg="#ffffff", fg="#6b7280",
                 font=("Microsoft YaHei UI", 9), anchor="w"
                 ).pack(fill="x", padx=14, pady=(0, 10))
        tk.Frame(win, bg="#e5e7eb", height=1).pack(fill="x", side="top")

        # ③ 中间：评论列表（最后 pack，吃掉剩余空间）
        body = tk.Frame(win, bg="#f7f8fa")
        body.pack(fill="both", expand=True, side="top")

        canvas = tk.Canvas(body, bg="#f7f8fa", highlightthickness=0,
                           height=520)          # 显式高度，保证有绘画空间
        sb = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        inner = tk.Frame(canvas, bg="#f7f8fa")
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def _sync(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            try:
                canvas.itemconfigure(win_id, width=canvas.winfo_width())
            except Exception:
                pass
        inner.bind("<Configure>", _sync)
        canvas.bind("<Configure>", _sync)

        def _on_wheel(e):
            try:
                canvas.yview_scroll(int(-e.delta / 120), "units")
            except Exception:
                pass
        canvas.bind("<MouseWheel>", _on_wheel)

        if not comments:
            Lbl(inner,
                     text="还没有抓到这条视频的评论。\n\n"
                          "在微信视频号里点开这条视频的评论区、往上翻几页，\n"
                          "评论会自动出现在这里（不需要下载视频）。",
                     bg="#f7f8fa", fg="#9ca3af",
                     font=("Microsoft YaHei UI", 10), justify="left"
                     ).pack(anchor="w", padx=20, pady=24)
        else:
            def _render_comment(parent, c, depth=0):
                """递归渲染一条评论及其嵌套回复（粉丝互相对答）。

                ★ v2.2.14：视频号评论区里常见「A 回复 B：…」的串，
                  这些在数据里是嵌套列表。之前只渲染平铺，回复全看不到。
                  现在按层级缩进 + 左侧竖线，对齐视频号的视觉层次。
                """
                # 缩进：每层 22px；回复用浅灰背景区分
                pad_left = 10 + depth * 22
                bg = "#ffffff" if depth == 0 else "#fafbfc"
                row = tk.Frame(parent, bg=bg)
                row.pack(fill="x", padx=(pad_left, 10), pady=(2, 3))
                if depth > 0:
                    # 左侧竖线（视觉上表示"这是回复"）
                    tk.Frame(row, bg="#e5e7eb", width=2).pack(
                        side="left", fill="y", padx=(0, 8))
                top = tk.Frame(row, bg=bg)
                top.pack(fill="x", padx=8, pady=(7, 1))
                # 回复的头像小一号、颜色浅一点
                av_bg = "#07c160" if depth == 0 else "#95de64"
                Lbl(top, text=(c.get("nick") or "?")[:1],
                         bg=av_bg, fg="#ffffff",
                         font=("Microsoft YaHei UI", 8 if depth else 9, "bold"),
                         width=2).pack(side="left", padx=(0, 7))
                nk = tk.Frame(top, bg=bg)
                nk.pack(side="left")
                Lbl(nk, text=c.get("nick", ""), bg=bg,
                         fg="#576b95",
                         font=("Microsoft YaHei UI", 9),
                         anchor="w").pack(anchor="w")
                if depth > 0:
                    Lbl(nk, text=f"回复 · 第{depth}层", bg=bg,
                             fg="#a0aec0",
                             font=("Microsoft YaHei UI", 7),
                             anchor="w").pack(anchor="w")
                Lbl(row, text=c.get("content", ""), bg=bg,
                         fg="#111827",
                         font=("Microsoft YaHei UI", 10 if depth == 0 else 9),
                         wraplength=520 - depth * 22, justify="left", anchor="w"
                         ).pack(fill="x", padx=(8 if depth == 0 else 16), pady=(2, 3))
                foot = tk.Frame(row, bg=bg)
                foot.pack(fill="x", padx=(8 if depth == 0 else 16), pady=(0, 6))
                tm = c.get("time") or ""
                if tm:
                    Lbl(foot, text=str(tm)[:19], bg=bg,
                             fg="#c0c4cc", font=("Microsoft YaHei UI", 8)
                             ).pack(side="left")
                likes = int(c.get("likes") or 0)
                if likes:
                    Lbl(foot, text=f"👍 {likes}", bg=bg,
                             fg="#9ca3af", font=("Microsoft YaHei UI", 8)
                             ).pack(side="right")
                # 递归渲染回复
                for rc_ in (c.get("replies") or []):
                    if isinstance(rc_, dict):
                        _render_comment(parent, rc_, depth + 1)

            for c in comments:
                _render_comment(inner, c, 0)

        # ④ 按钮回调
        def _copy_all():
            lines = [rec.title, f"共 {total} 条评论（已捕获 {n} 条）", ""]
            lines.extend(_flatten(comments))
            try:
                win.clipboard_clear()
                win.clipboard_append("\n".join(lines))
                mb.showinfo("已复制", f"已复制 {n} 条评论到剪贴板",
                                    parent=win)
            except Exception as e:                  # noqa: BLE001
                mb.showerror("复制失败", str(e), parent=win)

        # ★ v2.2.15：复用模块级 _flatten_comments，保证「查看/复制/下载」三处格式一致
        _flatten = _flatten_comments

        def _export():
            """导出评论到文件：.txt（给人看）+ .json（给程序用）。"""
            from tkinter import filedialog
            base = rec.title[:40].replace("/", "_").replace("\\", "_")
            path = filedialog.asksaveasfilename(
                parent=win, title="导出评论",
                defaultextension=".txt",
                initialfile=f"{base}_评论.txt",
                filetypes=[("文本文件", "*.txt"), ("JSON 文件", "*.json")])
            if not path:
                return
            try:
                if path.lower().endswith(".json"):
                    import json as _j
                    data = {
                        "video_title": rec.title,
                        "video_url": rec.url,
                        "comment_total": total,
                        "captured": n,
                        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "comments": comments,
                    }
                    Path(path).write_text(
                        _j.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
                else:
                    lines = [f"视频：{rec.title}",
                             f"评论总数：{total}（已捕获 {n} 条）",
                             f"导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
                             "-" * 50, ""]
                    lines.extend(_flatten(comments))
                    Path(path).write_text("\n".join(lines), encoding="utf-8")
                mb.showinfo("已导出", f"评论已保存到：\n{path}", parent=win)
            except Exception as e:                  # noqa: BLE001
                mb.showerror("导出失败", str(e), parent=win)

        ttk.Button(bt, text="💾 导出评论", command=_export
                   ).pack(side="left", padx=(10, 4), pady=9)
        ttk.Button(bt, text="📋 复制全部评论", command=_copy_all
                   ).pack(side="left", padx=4, pady=9)
        ttk.Button(bt, text="关闭", command=win.destroy
                   ).pack(side="right", padx=10, pady=9)
        return win

    def push_log(self, level, msg):
        # ★ v3.4.19：日志区也是 Tk Text，`**` 会原样显示成星号。
        #   日志是最该干净的地方（客户截图发客服），一处收口全去掉。
        msg = no_md(msg)
        self.log_q.put((level, msg))
        logger.log_file(level, msg)  # 同步落盘，进程消失也能查到全过程

    def _on_log(self, level, msg):
        self.log_q.put((level, no_md(msg)))

    def _on_capture(self, vd, source):
        """（解析工作线程调用）投递捕获事件。

        返回 False = 列表已满 → 本次捕获被拒收（不再加载后续视频）。
        addon 收到 False 会把该视频从「已见」集合里撤回，这样用户调高
        档位后重新拉取还能再次捕获到它（不会被永久判重挡掉）。

        ★ v2.2.1：可选把原始 object_desc 落盘（诊断开关）。
          用途：确认视频号订阅流里是否带「位置序号 / 发布时间」字段，
                为实现「下载顺序 = 视频号顺序」提供依据。
          开关：在程序目录建一个空文件 `开启原始数据记录.txt` 即生效，
                抓几条后看 `diag_object_desc/*.json`，发回样本即可。
        """
        try:
            if self._diag_raw_enabled():
                self._dump_raw_desc(vd)
        except Exception:
            pass

        # ★ v2.5.0：统计字段命中诊断（只打一次，方便确认真实字段名）
        try:
            if not getattr(self, "_stat_key_logged", False):
                from .parser import last_stat_keys
                k = last_stat_keys()
                if k:
                    self._stat_key_logged = True
                    self.push_log(
                        "info",
                        "📊 统计字段已识别：" + "、".join(
                            f"{v}={kk}" for kk, v in k.items()))
                elif getattr(vd, "like_count", 0) == 0:
                    self._stat_key_logged = True
                    self.push_log(
                        "warn",
                        "⚠ 这个视频没解析到点赞/转发数（微信字段名可能变了）"
                        "——如需要请反馈，我按真实字段名对齐")
                    # ★ v2.5.1：把真实存在的「像统计数」的字段路径打进日志，
                    #   一眼就能看出该补哪个名字（不用再让客户抓包）
                    try:
                        from .parser import stat_schema_report
                        rep = stat_schema_report(getattr(vd, "raw", None))
                        if rep:
                            self.push_log(
                                "info",
                                "🔍 发现这些可能的统计字段（前 12 个）："
                                + " ｜ ".join(rep[:12]))
                            Path(BASE_DIR, "stat_schema.txt").write_text(
                                "\n".join(rep), encoding="utf-8")
                        else:
                            self.push_log(
                                "info",
                                "🔍 objectDesc 里没有任何像统计数的字段"
                                "（点赞数可能来自另一个接口）")
                    except Exception:
                        pass
        except Exception:
            pass

        # ★ v2.2.12：把「刚捕获的视频」记为当前播放视频，
        #   后续到达的评论 payload 会挂到它身上。
        try:
            self.addon.set_current_video(vd.video_id or vd.url or "")
        except Exception:
            pass

        if self._capture_full():
            self._rejected_count += 1
            if not self._full_event_pending:
                # 满档提示/自动停批量都要动 tkinter → 只能在主线程做，
                # 这里只投一个轻量事件（每次满档只投一次，防刷屏）
                self._full_event_pending = True
                self.push_event(("full",))
            return False
        self._pending_slots += 1       # 占位：防并发投递穿透上限
        self.push_event(("capture", vd, source))
        return True

    def _capture_full(self) -> bool:
        """是否已满（把「已投递未处理」的捕获一起算上，避免并发超额）。

        v2.0.17 定稿：无「不限量」档，max_records 恒为正数。
        """
        n = self.store.max_records
        if n <= 0:
            return False
        return len(self.store.order) + self._pending_slots >= n

    # ---------------- v3.4.4 别名去重（与 addon 共用 dedup.py 口径） ----------------
    def _register_aliases(self, rid, obj):
        """把一条视频的全部别名（oid/md5/nonce/url）登记到记录 id。"""
        for a in aliases_of(obj):
            self._alias_to_rid[a] = rid

    def _release_aliases(self, rid):
        """删记录时把该记录的所有别名一起清掉（含 url 前缀形式）。"""
        for a in [a for a, r in self._alias_to_rid.items() if r == rid]:
            self._alias_to_rid.pop(a, None)

    def _alias_owner(self, aliases):
        """任一别名命中 → 返回记录 id；无命中返回 None。"""
        for a in aliases:
            rid = self._alias_to_rid.get(a)
            if rid and rid in self.store.items:
                return rid
        return None

    def _on_duplicate(self, vd, owner=None):
        """（解析线程调用）addon 判重命中 → 只投事件，主线程刷新统计。"""
        try:
            self.push_event(("duplicate", vd))
        except Exception:
            pass

    def _refresh_duplicate(self, vd):
        """同一条视频再次捕获：不插新行，累计数按 max 刷新，别名补全。

        ★ v3.4.4：客户实拍 3 行同名、点赞 4/20/7。旧版 addon 判重后直接
          return，GUI 永远停在第一次抓到的旧快照；现在重复也刷新到最新值。
        ★ 绝不做「按标题合并」：同名但对象 ID 不同是**不同帖子**，
          合并会把别人真实存在的多条内容吃掉。
        """
        rid = self._alias_owner(aliases_of(vd))
        if rid is None:
            return
        rec = self.store.items.get(rid)
        if rec is None:
            return
        stats = max_stats(rec, vd)
        changed = {}
        for f, v in stats.items():
            try:
                old = int(getattr(rec, f, 0) or 0)
            except Exception:
                old = 0
            if v != old:
                changed[f] = (old, v)
                setattr(rec, f, v)
        self._register_aliases(rid, vd)     # 换清晰度带来的新别名也认得出
        if changed:
            self._dirty = True
            self._update_row(rid)
            if rid not in self._known_logged:
                self._known_logged.add(rid)
                if "like_count" in changed:
                    a, b = changed["like_count"]
                    detail = f"点赞 {a}→{b}"
                else:
                    detail = "统计数已更新"
                self.push_log(
                    "info",
                    f"♻ 同一条视频再次捕获（oid={short_id(getattr(vd, 'object_id', ''))} "
                    f"md5={short_id(getattr(vd, 'video_id', ''))}）：不新增行，{detail}")

    def _note_same_title(self, rec):
        """同名但对象 ID 不同 → 明确告诉用户这是两条独立帖子，不是抓重了。

        ★ 客户 2026-11-13 实拍：3 行标题一模一样、点赞 4/20/7。
          可能是同一条视频被解析成 3 路转码（应合并），也可能是博主连发
          3 条同标题（不该合并）。有了 object_id 就能明确区分，绝不按标题硬合。
        """
        try:
            title = (rec.title or "").strip()
            if not title:
                return
            for rid in self.store.order[:200]:
                if rid == rec.id:
                    continue
                r = self.store.items.get(rid)
                if r is None or (r.title or "").strip() != title:
                    continue
                oid_new = getattr(rec, "object_id", "") or ""
                oid_old = getattr(r, "object_id", "") or ""
                key = (title[:40], oid_old, oid_new)
                if key in self._same_title_logged:
                    return
                self._same_title_logged.add(key)
                if oid_new and oid_old and oid_new != oid_old:
                    self.push_log(
                        "info",
                        f"ℹ 同名不同条：标题相同但对象 ID 不同（{short_id(oid_old)} / "
                        f"{short_id(oid_new)}）→ 是两条独立视频，均保留；"
                        f"发布时间 {pub_text(getattr(r, 'publish_ts', 0))} / "
                        f"{pub_text(getattr(rec, 'publish_ts', 0))}，"
                        "点赞数不同属正常，不是抓重了。")
                elif not oid_new or not oid_old:
                    self.push_log(
                        "info",
                        "ℹ 检测到同名记录，但至少一条缺少对象 ID（旧版本抓的）。"
                        "删掉旧记录后重新播放，新版会按对象 ID 自动合并。")
                return
        except Exception:
            pass

    def _is_known_video(self, vd) -> bool:
        """跨会话去重判断（供 addon 在自动下载提交前调用，v2.0.5）：
        同一视频（对象 ID / 内容哈希 / URL 任一命中）已在列表 → True。"""
        if self._alias_owner(aliases_of(vd)) is not None:
            return True
        if vd.video_id and vd.video_id in self._vid_index:
            return True
        return vd.url in self._url_to_rid

    def _on_pipeline_event(self, event, vd, *args):
        self.push_event((event, vd, *args))

    # ---------------- 窗口与控件 ----------------
    def _build_root(self):
        self.root = tk.Tk()
        _ed_sfx = ""
        if self.cfg.locked_max_records is not None:
            _ed_sfx = "·" + config.label_of(self.cfg.locked_max_records)
        self.root.title(f"{config.APP_NAME}  sphdl v{__version__}{_ed_sfx}")
        # ★ v3.1.3：窗口高度随屏幕自适应（下限 780 保持原样）。
        #   客户日常主要在「视频列表」里看清单，1080p 屏上多给 100px
        #   ≈ 多显示 4 行；小屏（如 768/840）仍按 780 开，不会顶到屏幕外。
        try:
            _sh = self.root.winfo_screenheight()
            _h = min(880, max(780, int(_sh) - 120))
        except Exception as e:
            logger.warn(f"读屏幕高度失败，窗口用默认 780：{type(e).__name__}: {e}")
            _h = 780
        self.root.geometry(f"1240x{_h}")
        self.root.minsize(1080, 660)
        try:
            from tkinter import font as tkfont
            f = tkfont.nametofont("TkDefaultFont")
            f.configure(family="Microsoft YaHei UI", size=9)
            f2 = tkfont.nametofont("TkTextFont")
            f2.configure(family="Microsoft YaHei UI", size=9)
        except Exception:
            pass

    def _tt(self, widget, text):
        """给控件挂悬停提示：鼠标停留 2 秒显示用法与注意点（v2.0.11）。"""
        ToolTip(widget, text, delay_ms=2000)

    def _open_guide(self):
        """打开内置「用户使用说明」窗口（首次启动自动弹出，也可点按钮查看）。"""
        if getattr(self, "_guide_win", None) is not None:
            try:
                if self._guide_win.winfo_exists():
                    self._guide_win.lift()
                    return
            except Exception:
                pass
        win = tk.Toplevel(self.root)
        win.title("用户使用说明")
        win.geometry("620x540")
        win.minsize(540, 440)
        win.transient(self.root)
        self._guide_win = win

        frm = ttk.Frame(win, padding=10)
        frm.pack(fill="both", expand=True)
        txt = tk.Text(frm, wrap="word", font=("Microsoft YaHei UI", 10),
                      bg="#f8fafc", fg="#111827", relief="flat",
                      padx=12, pady=10, state="normal")
        # ★ v3.4.19：`**……**` 要变成**真粗体**（Text 支持 tag），
        #   不再把星号原样甩给用户。
        insert_md(txt, GUIDE_TEXT)
        txt.config(state="disabled")
        sb = ttk.Scrollbar(frm, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.guide_dont_var = tk.BooleanVar(value=True)

        def _on_close():
            self.cfg.guide_auto_shown = bool(self.guide_dont_var.get())
            self.cfg.save()
            win.destroy()

        bar = ttk.Frame(win, padding=(10, 4, 10, 8))
        bar.pack(fill="x")
        # ★ v3.4.18：微信 4.2 的视频号改成了 liteapp 本地渲染（页面不走网络），
        #   本工具需要把微信这个开关关掉才能继续抓。入口放在这里而不是工具栏：
        #   工具栏那一行已经挤满，再加按钮会挤掉「状态」「用户使用说明」。
        self.btn_wx42 = ttk.Button(bar, text="🔧 微信 4.2 兼容",
                                  command=self._open_wx42_dialog)
        self.btn_wx42.pack(side="left", padx=(12, 0))
        ttk.Checkbutton(bar, text="下次启动不再自动显示",
                        variable=self.guide_dont_var).pack(side="left")
        ttk.Button(bar, text="知道了", width=10,
                   command=_on_close).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", _on_close)

    def _build_watermark_bar(self, parent):
        """防盗声明横幅（v2.0.19）。

        设计要点：
          · 放在最顶部、整行铺满，视觉上第一眼就能看到
          · 深蓝底 + 浅色字：与界面其它灰色区域区分，像"正式声明"而非普通标签
          · 右侧显示**本机设备码**：截图流传出去时，凭设备码能查到是谁
          · 授权状态不同 → 文案不同（已授权 / 未授权）

        ⚠️ 诚实说明它的作用边界：
          界面文字**拦不住**有技术的人（改代码/截图裁掉即可）。它的价值是
          ① 让普通买家知道"这软件有登记设备" → 降低购买二手的意愿
          ② 让转卖者截图时带上设备码 → 你能反查来源
          真正的溯源靠激活上报 + 台账（ledger track）。
        """
        bar = tk.Frame(parent, bg="#1e3a5f", height=30)
        bar.pack(fill="x")
        bar.pack_propagate(False)

        # 左侧：防盗声明（常驻）
        self.wm_left = Lbl(
            bar,
            text="🔒  正版授权软件 · 每份授权绑定设备并登记备案 · 严禁转售/破解",
            bg="#1e3a5f", fg="#e8f0f8",
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w")
        self.wm_left.pack(side="left", padx=(10, 0))

        # 右侧：授权归属 + 设备码（随授权状态刷新）
        self.wm_right = Lbl(
            bar, text="未授权 · 请点「🔑 授权管理」激活",
            bg="#1e3a5f", fg="#ffd54f",
            font=("Microsoft YaHei UI", 9), anchor="e")
        self.wm_right.pack(side="right", padx=(0, 10))

        self._refresh_watermark()

        # 悬停说明：讲清"为什么显示设备码"，避免客户以为是监控
        self._tt(bar, "【关于这行声明】\n"
                      "本软件为正版授权软件，每次激活会登记授权码与本机设备码，\n"
                      "用于授权管理与售后支持（如换机、重装）。\n\n"
                      "· 不会上传您的视频、文件、浏览记录或微信信息\n"
                      "· 不联网校验、不限制使用，软件可离线工作\n"
                      "· 详细的收集范围见「用户使用说明 → 隐私说明」")

    def _refresh_watermark(self):
        """刷新防盗声明右侧的授权状态文案（v2.0.19）。"""
        lbl = getattr(self, "wm_right", None)
        if lbl is None:
            return
        try:
            vc = self._license_info(lic.PRODUCT_VIDEO)
            mp = self._license_info(lic.PRODUCT_MP_ARTICLE)
            parts = []
            if vc and not self._license_expired():
                if vc.get("days"):
                    left = lic.days_left(
                        vc["days"], self.cfg.activated_at_of(lic.PRODUCT_VIDEO))
                    parts.append(f"视频号 {left}天")
                else:
                    parts.append("视频号 永久")
            if mp:
                parts.append("公众号 永久" if not mp.get("days")
                             else f"公众号 {mp['days']}天")
            # ★ v3.3.0：抖音 / B 站同样是独立产品线，买了就必须在这里体现
            #   —— 否则只买 B 站码的客户，顶部一直写「未授权」，
            #   他会以为码没激活成功（截图为证，确实如此）。
            for _p, _short in ((lic.PRODUCT_DOUYIN, "抖音"),
                               (lic.PRODUCT_BILIBILI, "B 站"),
                               (lic.PRODUCT_XIAOE, "小鹅通")):
                _i = self._license_info(_p)
                if _i:
                    parts.append(_short + (" 永久" if not _i.get("days")
                                           else f" {_i['days']}天"))
            _vc_ok = bool(vc) and not self._license_expired()
            if parts:
                txt = "✅ 已授权：" + " ｜ ".join(parts)
                # 视频号没开通时要说清：上面列的是别的产品，别让人误以为能抓视频号
                if not _vc_ok:
                    txt += "（视频号未授权）"
                fg = "#a5f3a0"
            else:
                txt = "未授权 · 请点「🔑 授权管理」激活"
                fg = "#ffd54f"
            # 附本机设备码（截图流传时可反查来源）
            # ★ v2.0.19 性能：只读缓存，不触发采集（否则启动卡 1~2 秒）
            try:
                from . import telemetry as _t
                comps = _t.cached_components()
                dev = ""
                if comps:
                    import hashlib as _h
                    dev = _t.device_display(
                        _h.sha256("|".join(comps).encode()).hexdigest())
                if dev:
                    txt += f"   ｜  设备 {dev}"
            except Exception:
                pass
            lbl.config(text=txt + "  ", fg=fg)
        except Exception:
            pass

    def _init_overlay_watermark(self, anchor):
        """创建浮层水印窗口（v2.0.19）。

        anchor: 要覆盖的容器（这里是视频列表 LabelFrame）。

        技术要点：
          · overrideredirect(True) → 无标题栏、无边框
          · -alpha 0.18 → 整体半透明（够淡，能读列表内容）
          · -transparentcolor 白色 → 除文字外全部透传鼠标
            这样用户点列表、拖滚动条都不受水印影响。
        """
        import random
        self._wm_rng = random.Random()

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        # ★ v2.0.19 关键修复：必须保持 topmost，否则主窗口一激活就把水印压在
        #   下面（用户"看不到水印"的直接原因）。overrideredirect 的 Toplevel
        #   虽然无边框，但仍参与 Z 序竞争。
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        # ★ 透明度策略（v2.0.19 三次调整，关键）：
        #   之前用窗口 -alpha 做半透明 → 整个窗口被整体淡化，
        #   文字边缘一起发虚，中文小字糊成一团（实测"看不清、变形严重"）。
        #   改为 **-alpha 1.0（不透明）+ 靠文字颜色本身取浅色**：
        #   Canvas 的抗锯齿只作用于字形，笔画边缘锐利清晰，
        #   视觉上同样是"半透明水印"，但可读性完全不同。
        try:
            win.attributes("-alpha", 1.0)
        except Exception:
            pass
        # 让画布背景色成为"透明色"→ 只有文字可见、可点击穿透
        KEY = "#ff00ff"          # 洋红作键控色（很少与水印文字撞）
        try:
            win.configure(bg=KEY)
            win.attributes("-transparentcolor", KEY)
        except Exception:
            KEY = "white"
            try:
                win.configure(bg=KEY)
                win.attributes("-transparentcolor", KEY)
            except Exception:
                pass

        cv = tk.Canvas(win, bg=KEY, highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)
        win.withdraw()
        self._wm_win = win
        self._wm_cv = cv
        self._wm_key = KEY
        # 启动水印主循环（唯一 tick，60ms 一次，平滑飘动）
        self._wm_state = None
        self._wm_visible = False      # 当前是否处于显示状态（topmost 需要显式管理）
        self._wm_behind = False       # 主窗口是否在后台（缓存，每 400ms 刷新）
        self._wm_fg_ts = 0            # 上次前台检查的时间戳（ms）
        self._wm_after_id = self.root.after(800, self._wm_tick)

    def _device_text_for_watermark(self) -> str:
        """水印文字：优先"设备码"，取不到则用版本号。

        ★ v2.0.19 性能：设备码由后台线程预热（telemetry.warm_up_async），
        这里只读缓存 —— 如果后台还没采完，先用版本号占位，
        由 _wm_tick 检测到就绪后自动补上（不阻塞、不卡启动）。
        """
        try:
            from . import telemetry as _t
            comps = _t.cached_components()
            if comps:
                fp = __import__("hashlib").sha256(
                    "|".join(comps).encode()).hexdigest()
                d = _t.device_display(fp)
                if d:
                    return d
        except Exception:
            pass
        try:
            from sphdl import __version__ as v
            return f"v{v}"
        except Exception:
            return "sphdl"

    def _main_window_obscured(self) -> bool:
        """主窗口是否被**别的程序**挡住（v2.1.3）。

        判断方法：Win32 WindowFromPoint 命中测试。
          取主窗口中心点 → 问系统"这个点上最顶层是谁"
            · 返回的窗口属于本进程（主窗口或其子控件）→ 没被挡
            · 返回的是别的程序的窗口 → 被挡住

        ★ 为什么用这个而不是"前台窗口"：
          前台窗口判定会把"窗口打开了但没点它"也算成后台（实测水印一直
          不显示）。而命中测试问的是"用户眼睛能不能看到这个窗口"，
          和真实观感一致。

        返回 True = 被遮挡 / 最小化 / 不可见 → 水印应隐藏。
        """
        try:
            import ctypes
            import ctypes.wintypes as wt
            u = ctypes.windll.user32
            # ① 最小化 / 不可见
            if self.root.state() == "iconic":
                return True
            if not self.root.winfo_viewable():
                return True
            top = self.root.winfo_id()
            for _ in range(8):
                p = _win32_parent(top)
                if not p:
                    break
                top = p
            if u.IsIconic(int(top)):
                return True
            # ② 命中测试：窗口中心点上最顶层的是谁
            rect = wt.RECT()
            u.GetWindowRect(int(top), ctypes.byref(rect))
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            hit = int(u.WindowFromPoint(wt.POINT(cx, cy)))
            if not hit:
                return False          # 取不到 → 当作没被挡（宁可显示）
            # ③ hit 是否属于本进程（含子控件）
            pid = ctypes.c_ulong(0)
            u.GetWindowThreadProcessId(hit, ctypes.byref(pid))
            if int(pid.value) == os.getpid():
                return False
            return True               # 别的程序的窗口 → 被挡住
        except Exception:
            return False              # 任何异常都不隐藏（宁可显示）

    def _wm_tick(self):
        """水印主循环（v2.0.19 重写：平滑飘动 + 永不消失 + 不闪烁）。

        ★ 为什么重写（原实现两个致命问题）：
          ① **界面卡死**：_draw_watermark 里有 6 处提前 return，每处都调用
             _schedule_watermark 重新排任务。而 after 任务里再排任务时，
             旧的 after_cancel 未必生效 → 定时器指数增殖，最终界面无响应。
             现在改为**唯一 tick 循环**：只在函数末尾排下一次，其他分支直接
             return（由末尾统一续命）。
          ② **闪烁 + 可被抓拍**：原实现每 2.5~5.5 秒"消失→在新位置出现"，
             中间有 withdraw/deiconify 空档，用户截图正好能抓到无水印的瞬间。
             现在改为**每 60ms 平移 1~2 像素**，窗口从不隐藏、文字从不重绘，
             只有位置在动 → 视觉上是缓慢飘动，任何时刻截图都带水印。
        """
        win = getattr(self, "_wm_win", None)
        if win is None:
            return                       # 没有水印窗（初始化失败）→ 不续命
        try:
            if not self.root.winfo_exists() or not win.winfo_exists():
                return                   # 窗口已销毁 → 停止循环
        except Exception:
            return

        # ★ v2.1.3：水印只在**主窗口真正可见（没被别的程序盖住）**时显示。
        #
        #   历史教训（三次反复，写清楚免得再改错）：
        #   ① topmost=False → 被主窗口盖住，用户看不到水印。
        #   ② topmost=True  → 切到后台后水印浮在桌面最上层，挡住别的软件。
        #   ③ 用"前台窗口"判定 → 太严：窗口没被点击激活时也判为后台，
        #      水印一直不显示。
        #
        #   最终方案：用 Win32 **WindowFromPoint 命中测试**。
        #     取主窗口中心点，问系统"这个点上最顶层的是哪个窗口"：
        #       · 是本程序（或其子窗口）→ 可见，显示水印
        #       · 是别的程序 → 被遮挡，隐藏水印
        #     这个判断和"用户眼睛看到的"一致：别的程序挡在前面就隐藏，
        #     主窗口露出来就显示。不依赖焦点，也不会误判。
        #   另外仍然处理最小化（iconic / IsIconic）。
        # ★ v2.1.3 关键修复：先完成初始化（画文字），再判断要不要显示。
        #
        #   原逻辑：被遮挡时直接 return，导致 _wm_state 一直是 None
        #   → 水印文字从未被绘制 → 用户解除遮挡后也永远看不到水印
        #   （实测：item 数 0，块尺寸乱）。
        #   现在：首次 tick 一定把文字画好（窗口先 withdraw），
        #   之后只管理"显示/隐藏"，恢复可见时立刻就有文字。
        if getattr(self, "_wm_state", None) is None:
            try:
                was_visible = self._wm_visible
                self._wm_visible = False
                self._wm_step()          # 画文字 + 设定初始位置
                if not was_visible and win.winfo_exists():
                    win.withdraw()       # 画好先藏起来，等下面判断再决定显示
                self._wm_visible = False
            except Exception:
                pass

        try:
            now_ms = int(time.time() * 1000)
            if now_ms - getattr(self, "_wm_fg_ts", 0) >= 300:
                self._wm_fg_ts = now_ms
                self._wm_behind = self._main_window_obscured()
            behind = getattr(self, "_wm_behind", False)
            if behind:
                if self._wm_visible:
                    win.withdraw()
                    self._wm_visible = False
                self._wm_after_id = self.root.after(200, self._wm_tick)
                return
            if not self._wm_visible and self._wm_state is not None:
                win.deiconify()
                win.attributes("-topmost", True)
                self._wm_visible = True
        except Exception:
            pass

        try:
            self._wm_step()
        except Exception:
            pass                      # 任何异常都不让循环断掉

        # ★ 设备码就绪后回填（v2.0.19）：启动时水印先用版本号占位，
        #   后台采集完成后（约 1~2 秒）把文字换成设备码，只换一次。
        try:
            from . import telemetry as _t
            if not getattr(self, "_wm_dev_filled", False) and _t.is_device_ready():
                self._wm_dev_filled = True
                dev = self._device_text_for_watermark()
                cv = getattr(self, "_wm_cv", None)
                if cv is not None:
                    for it in cv.find_all():
                        if cv.type(it) == "text":
                            cv.itemconfigure(it, text=f"正版授权 {dev}")
                # 横幅也刷新一下，补上"｜ 设备 xxxx"
                try:
                    self._refresh_watermark()
                except Exception:
                    pass
        except Exception:
            pass

        # ★ 唯一的续命点：整个循环只有这一处 after
        try:
            self._wm_after_id = self.root.after(60, self._wm_tick)
        except Exception:
            self._wm_after_id = None

    def _wm_step(self):
        """移动一次水印（约 60ms 一次）。首次调用时完成初始化+绘制文字。"""
        win = self._wm_win
        anchor = self._wm_anchor
        if anchor is None:
            return
        ax = anchor.winfo_rootx()
        ay = anchor.winfo_rooty()
        aw = anchor.winfo_width()
        ah = anchor.winfo_height()
        if aw < 200 or ah < 120:
            return                      # 列表区还没布局好

        rng = self._wm_rng
        st = getattr(self, "_wm_state", None)
        # ★ v2.1.3：一行水印 → 块做成长条（320×36），不再占半个列表区
        bw, bh = min(340, aw - 16), 36
        if bw < 120 or ah < 80:
            return

        if st is None:
            # ---------- 首次：画文字 + 放在中央偏上，并给一个随机方向 ----------
            self._wm_cv.delete("all")
            self._wm_cv.configure(width=bw, height=bh)
            dev = self._device_text_for_watermark()
            # ★ v2.1.3：水印改为**一行**（按用户要求）
            #   原来 3×2 六行铺得满屏都是，太抢眼；一行足够"截图必带"，
            #   又不打扰看列表。文字仍然只画这一次，之后只移动窗口。
            line = f"正版授权 {dev}"
            self._wm_cv.create_text(
                16, bh // 2, text=line, anchor="w",
                fill="#8fa0b0",
                font=("Microsoft YaHei UI", 11))
            # 初始位置：居中
            x = ax + max(0, (aw - bw) // 2)
            y = ay + max(0, (ah - bh) // 2)
            # 速度：每 tick 移动 1~2 px，60ms 一次 → 约 25~35 px/秒，很慢
            vx = rng.choice([-2, -1, 1, 2])
            vy = rng.choice([-1, 0, 1])
            if vy == 0:
                vy = rng.choice([-1, 1])
            self._wm_state = {"x": x, "y": y, "vx": vx, "vy": vy,
                              "bw": bw, "bh": bh}
            try:
                win.geometry(f"{bw}x{bh}+{x}+{y}")
                win.deiconify()          # 只在首次显示一次
                win.attributes("-topmost", True)   # 确保浮在最上层
                win.lift()
                self._wm_visible = True
            except Exception:
                pass
            return

        # ---------- 后续：只平移，不重绘文字 ----------
        if st["bw"] != bw or st["bh"] != bh:
            st["bw"], st["bh"] = bw, bh
            try:
                self._wm_cv.configure(width=bw, height=bh)
                win.geometry(f"{bw}x{bh}+{st['x']}+{st['y']}")
            except Exception:
                pass

        minx, maxx = ax, max(ax, ax + aw - bw)
        miny, maxy = ay, max(ay, ay + ah - bh)
        x = st["x"] + st["vx"]
        y = st["y"] + st["vy"]
        # 撞到边界 → 随机换一个方向（仍然平滑，不瞬移）
        if x < minx or x > maxx:
            st["vx"] = -st["vx"]
            x = min(max(x, minx), maxx)
        if y < miny or y > maxy:
            st["vy"] = -st["vy"]
            y = min(max(y, miny), maxy)
        # 极小概率微调速度方向，让轨迹不呆板（但不瞬移）
        if rng.random() < 0.01:
            st["vx"] = rng.choice([-2, -1, 1, 2])
            st["vy"] = rng.choice([-2, -1, 1, 2])

        st["x"], st["y"] = x, y
        try:
            win.geometry(f"{bw}x{bh}+{x}+{y}")
        except Exception:
            pass

    # ══════════════════ 视觉主题（v3.1.2）══════════════════
    # 只改「颜色 / 边框 / 字体 / 行高 / 间距」，**不动任何控件、命令、变量**。
    #
    # 改什么：原来整界面是 clam 默认的灰底 + 凹陷刻线边框（像 2005 年的软件）。
    #   现在统一成「浅灰画布 + 白色卡片 + 1px 细边」：
    #     画布  #f4f6f9  ← 只有最外层，让白色区块浮起来
    #     卡片  #ffffff  ← 每个 LabelFrame 是一张卡片
    #     边线  #e3e8ef
    #   区块标题加粗深色（原来和正文一样灰），表格表头加粗 + 行高 25px，
    #   滚动条收细，输入框统一内边距。
    #
    # 为什么这样改能"零功能风险"：
    #   · 全部走 ttk.Style，不碰 widget 的 command / variable / 事件绑定
    #   · 唯一的结构性改动是 main 换 Page.TFrame 样式（同一控件、同一 pack）
    C_PAGE = "#f4f6f9"      # 画布
    C_CARD = "#ffffff"      # 卡片
    C_BORDER = "#e3e8ef"    # 描边
    C_TITLE = "#0f172a"     # 区块标题
    C_TEXT = "#374151"      # 正文

    # ---- v3.1.3：视频列表 / 日志 之间可拖拽分隔条 ----
    #   为什么不用 ttk.Panedwindow：clam 主题下分隔条的厚度/配色不可控
    #   （element_options 为空，实测调样式不生效），客户抓不住那条缝。
    #   自己画一条 16px 的握把，尺寸/配色/吸附范围全部可控。
    SPLIT_H = 16            # 分隔条厚度（含上下留白，16px 才好抓）
    LOG_PANE_DEFAULT = 156  # 日志默认高度（原 236 → 让 3 行给视频列表）
    LOG_PANE_MIN = 96       # 日志最小高度（约 3 行日志）
    LIST_PANE_MIN = 240     # 列表最小高度（工具栏 + 2~3 行）

    def _setup_theme(self):
        """统一 ttk 主题（v3.1.2）。失败必须 logger.warn，不许静默。"""
        ui = "Microsoft YaHei UI"
        try:
            st = ttk.Style()
            cur = st.theme_use()
            if cur in ("vista", "xpnative", "winnative"):
                st.theme_use("clam")
                st = ttk.Style()          # 切主题会重置配置（PITFALLS P35）
                logger.debug(f"ttk 主题 {cur} → clam（已重新获取 Style）")

            try:
                self.root.configure(bg=self.C_PAGE)
            except Exception as _e:       # noqa: BLE001
                logger.warn(f"根窗口底色设置失败: {_e}")

            # 容器：画布 / 卡片
            st.configure("Page.TFrame", background=self.C_PAGE)
            st.configure("TFrame", background=self.C_CARD)

            # 卡片：白底 + 1px 细边（clam 用 lightcolor/darkcolor 画立体边，
            # 三个颜色设成一样就是干净的 1px 线）
            st.configure("TLabelframe", background=self.C_CARD,
                         bordercolor=self.C_BORDER,
                         lightcolor=self.C_BORDER, darkcolor=self.C_BORDER,
                         relief="solid", borderwidth=1)
            st.configure("TLabelframe.Label", background=self.C_CARD,
                         foreground=self.C_TITLE, font=(ui, 9, "bold"))
            st.configure("TLabel", background=self.C_CARD,
                         foreground=self.C_TEXT)
            st.configure("Muted.TLabel", background=self.C_CARD,
                         foreground="#6b7280")
            st.configure("TCheckbutton", background=self.C_CARD,
                         foreground=self.C_TEXT, font=(ui, 9))
            st.map("TCheckbutton", background=[("active", self.C_CARD)])

            # 输入框：白底细边（原来凹进去一圈，看着像按钮）
            st.configure("TEntry", fieldbackground="#ffffff",
                         bordercolor="#cbd5e1", lightcolor="#e6ebf2",
                         darkcolor="#e6ebf2", padding=(6, 3),
                         foreground="#111827")
            st.map("TEntry", bordercolor=[("focus", "#93c5fd")])

            st.configure("TSeparator", background=self.C_BORDER)

            # 按钮：白底 + 细边（原来 clam 默认是灰凸块，跟白卡片冲突）
            # ★ padding 与 v3.1.0 一致（高度不变），只是把边框和底色统一
            st.configure("TButton", padding=(8, 4), background="#ffffff",
                         foreground="#1f2937", bordercolor="#cbd5e1",
                         lightcolor="#ffffff", darkcolor="#cbd5e1",
                         relief="flat", focusthickness=0)
            st.map("TButton",
                   background=[("disabled", "#f1f5f9"),
                               ("pressed", "#e2e8f0"),
                               ("active", "#eef2f7")],
                   foreground=[("disabled", "#9ca3af")],
                   bordercolor=[("active", "#94a3b8")])

            # 表格：行高 25 + 表头加粗浅底（原来 20px、表头灰得看不清）
            st.configure("Treeview", background="#ffffff",
                         fieldbackground="#ffffff", foreground="#1f2937",
                         rowheight=25, borderwidth=0, font=(ui, 9))
            st.configure("Treeview.Heading", background="#eef2f7",
                         foreground="#334155", relief="flat", borderwidth=0,
                         padding=(6, 6), font=(ui, 9, "bold"))
            st.map("Treeview.Heading", background=[("active", "#e2e8f0")])
            # ★ v3.1.4：单元格左右各留 6px。
            #   clam 默认 0 内边距 —— 标题被列宽硬切时最后一字直接顶到
            #   下一列（来源/捕获方式）上，看着像两列糊在一起。
            #   注意：这是改 Treeview.Item 的 padding 元素，不是列宽，
            #   所以不会挤占其它列的可用宽度。
            try:
                st.configure("Treeview.Item", padding=(6, 1))
            except Exception as _e:                  # noqa: BLE001
                logger.warn(f"表格单元格内边距设置失败（只影响观感）: {_e}")
            st.map("Treeview", background=[("selected", "#dbeafe")],
                   foreground=[("selected", "#0f172a")])

            # 滚动条：收细（clam 默认很粗，很占地方）
            for _o in ("Vertical", "Horizontal"):
                st.configure(f"{_o}.TScrollbar", background="#cbd5e1",
                             troughcolor="#f4f6f9", bordercolor="#f4f6f9",
                             arrowcolor="#64748b", borderwidth=0, arrowsize=12)
                st.map(f"{_o}.TScrollbar",
                       background=[("active", "#94a3b8")])

            # 状态栏：浅灰条 + 深灰字（原来 sunken 凹陷 + 系统默认色）
            st.configure("Status.TLabel", background="#eef2f7",
                         foreground="#475569", padding=(10, 4),
                         font=(ui, 9))
        except Exception as _e:              # noqa: BLE001
            # ★ 绝不允许 except: pass —— 样式失败会让整个界面退化成灰白一片，
            #   客户只会说"界面难看"，根本看不出是配置崩了（PITFALLS P34）
            logger.warn(f"界面主题配置失败（将退化为 clam 默认样式）: {_e}")

    def _build_ui(self):
        root = self.root
        self._setup_theme()
        # ★ v2.2.3：main 必须 side="top"。
        #
        #   踩过的坑：原来只写 pack(fill="both", expand=True)（默认 side="top"），
        #   但它先于底部元素 pack，expand 会把整个 root 吃掉，
        #   之后创建的 filter_bar / status_bar 即使 side="bottom" 也只剩 1px 高
        #   （实测 winfo_height() == 1，屏幕上完全看不见）。
        #
        #   显式 side="top" 让 pack 管理器先给底部元素留位，main 只占剩余空间。
        # ★★★ v2.2.3 关键顺序：底部元素必须**先 pack**，main 后 pack。
        #
        #   Tk 的 pack 是"按调用顺序分配空间"：
        #     main 先 pack(expand=True) → 吃掉整个 root
        #     → 之后 side="bottom" 的控件只剩 1px（实测 h=1，完全看不见）
        #   把底部先 pack，它们先占住自己的高度，main 再拿剩下的。
        #   （踩了两次：第一次只改 side="top" 不够，顺序才是根因）
        # ===== ⑥ 来源筛选横幅（v2.2.3）=====
        #   ★ 客户报障（2026-10-23）：
        #     「点击『在主清单中查看』后，找不到回到之前列的视频号视频清单了」
        #
        #   根因：_goto_main("公众号") 会把清单筛成「只显示公众号」，
        #   而旧版取消筛选的入口只有「双击来源列」和「状态栏文字提示」，
        #   客户根本发现不了 → 以为视频号记录丢了（其实一条没少）。
        #   更糟的是：旧提示写着「点状态栏『显示全部』」，但那个按钮从来不存在。
        #
        #   修法：有筛选时在状态栏上方显示一条**醒目的可点击横幅**，
        #   上面直接放「显示全部」按钮。
        self.filter_bar = tk.Frame(root, bg="#fff7ed")
        self.lbl_filter = Lbl(
            self.filter_bar, text="", bg="#fff7ed", fg="#92400e",
            font=("Microsoft YaHei UI", 10, "bold"), anchor="w")
        self.lbl_filter.pack(side="left", padx=(10, 6), pady=6)
        self.btn_filter_all = ttk.Button(
            self.filter_bar, text="显示全部", width=10,
            command=lambda: self._filter_by_platform(""))
        self.btn_filter_all.pack(side="left", padx=(0, 6), pady=6)
        self.btn_filter_video = ttk.Button(
            self.filter_bar, text="只看视频号", width=12,
            command=lambda: self._filter_by_platform("视频号"))
        self.btn_filter_video.pack(side="left", padx=(0, 10), pady=6)
        self._tt(self.btn_filter_all,
                 "取消来源筛选，显示全部记录（视频号 + 公众号）")
        self._tt(self.btn_filter_video,
                 "只显示「视频号」来源的记录（公众号记录只是被隐藏，不删除）")

        # ===== ⑦ 状态栏 =====
        # ★ v3.1.2：改用 Status.TLabel（浅灰底 + 深灰字 + 左右内边距），
        #   去掉 relief="sunken"（凹陷感是老式 Windows 风格）。
        self.status_bar = ttk.Label(root, text="", style="Status.TLabel",
                                    anchor="w")
        self.status_bar.pack(fill="x", side="bottom")

        main = ttk.Frame(root, padding=8, style="Page.TFrame")
        main.pack(side="top", fill="both", expand=True)


        # ===== ⓿ 防盗声明横幅（v2.0.19）=====
        # 目的：让客户一眼看到这是"有授权追溯的正版"，同时让转卖者有所顾忌。
        # 内容随授权状态变化：已授权显示授权归属，未授权提示需授权。
        # ⚠ 注意：这只是界面层提示，能被截图/改代码规避；真正的溯源靠
        #   「激活上报 + 台账」（见 docs/发码台账使用说明.md 的 track 命令）。
        self._build_watermark_bar(main)

        # ===== ① 引擎控制区 =====
        eng = ttk.LabelFrame(main, text=" 嗅探引擎 ", padding=(8, 3))
        eng.pack(fill="x")

        self.btn_engine = ttk.Button(eng, text="▶  启动嗅探", width=14,
                                     command=self._toggle_engine)
        self.btn_engine.pack(side="left")
        self._tt(self.btn_engine,
                 "启动/停止嗅探引擎（本地代理）。\n"
                 "启动后打开微信视频号播放视频即可捕获。\n"
                 "注意：首次使用请先装好 CA 证书；停止时自动恢复系统代理。")

        ttk.Label(eng, text="代理端口").pack(side="left", padx=(16, 2))
        self.port_var = tk.StringVar(value=str(self.cfg.port))
        self.ent_port = ttk.Entry(eng, textvariable=self.port_var, width=7)
        self.ent_port.pack(side="left")
        self._tt(self.ent_port,
                 "本地代理端口，默认 8899。\n"
                 "一般无需修改；若被占用，改端口后重启嗅探。")

        self.auto_var = tk.BooleanVar(value=self.cfg.auto_proxy)
        self.auto_proxy_chk = ttk.Checkbutton(eng, text="自动设置系统代理",
                                              variable=self.auto_var)
        self.auto_proxy_chk.pack(side="left", padx=14)
        self._tt(self.auto_proxy_chk,
                 "勾选：启动嗅探时自动接管系统代理，停止时自动还原。\n"
                 "不勾选：需手动把系统代理设为 127.0.0.1:端口。")

        # 应急按钮：把系统代理恢复到本工具接管前的状态（快照在 config 目录的
        # proxy_backup.json；无快照时兜底关闭代理）。引擎运行中点它会先确认。
        self.btn_restore_proxy = ttk.Button(eng, text="↩  恢复网络代理", width=13,
                                            command=self._on_restore_proxy)
        self.btn_restore_proxy.pack(side="left", padx=14)
        self._tt(self.btn_restore_proxy,
                 "应急：把系统代理恢复到本工具接管前的状态（会同时停止嗅探）。\n"
                 "网络突然打不开时优先点它。")

        # ★ v3.4.18：微信 4.2「视频号 liteapp 渲染」开关放在「用户使用说明」窗口里
        #   —— 引擎那一行已经有 启动/端口/自动代理/恢复代理/证书/状态/说明，
        #   再塞一个按钮会把「状态」「用户使用说明」挤出去（v3.1.2 踩过 1px 的老账）。
        #   主入口仍是「抓不到视频」弹窗里的【一键兼容 4.2】。

        ttk.Label(eng, text="CA证书:").pack(side="left", padx=(18, 2))
        self.ca_label = ttk.Label(eng, text="检测中…", foreground="#d97706")
        self.ca_label.pack(side="left")
        self.btn_cert = ttk.Button(eng, text="安装/检测", width=10,
                                   command=self._on_cert_btn)
        self.btn_cert.pack(side="left", padx=8)
        self._tt(self.btn_cert,
                 "检测并安装 mitmproxy CA 证书。\n"
                 "首次使用必须安装，否则 HTTPS 解密失败、无法捕获。")

        self.eng_label = ttk.Label(eng, text="状态: 已停止", foreground="#6b7280")
        self.eng_label.pack(side="right")
        self.btn_guide = ttk.Button(eng, text="❓ 用户使用说明", width=13,
                                    command=self._open_guide)
        self.btn_guide.pack(side="right", padx=(0, 10))
        self._tt(self.btn_guide,
                 "打开内置「用户使用说明」：开头是三步 SOP，后面是小技巧与\n抓不到视频的排查（含微信 4.2 专项）。\n"
                 "首次启动会自动弹出一次；鼠标悬停任意按钮 2 秒"
                 "也有单按钮说明。")

        # ===== ② 捕获设置（捕获后的行为） =====
        capf = ttk.LabelFrame(main, text=" 捕获与下载 ", padding=(8, 4))
        # ★ v3.1.2：区块之间留 8px 呼吸（原来 3px，卡片贴在一起像一块）
        capf.pack(fill="x", pady=(8, 0))

        # ★★★ v3.1.2：本区块现在明确分成两行 ★★★
        #   第 1 行 = 捕获选项 + 功能入口（_row1）
        #   第 2 行 = 列表上限 + 下载目录（_info_row）
        #   为什么必须显式建行容器：pack 的 side="left" 会吃掉横向空间，
        #   后面再 side="top" 只能拿到**剩下的那点空隙**（实测 665px），
        #   于是「下载目录 / 授权管理」被压成 1×1 像素（完全看不见）。
        _row1 = ttk.Frame(capf)
        _row1.pack(fill="x")
        # ★ v3.4.0：平台入口单独占一行。
        #   原来 4 个平台按钮挤在 _row1 右侧，加第 5 个（小鹅通）时
        #   pack 直接把新按钮挤出窗口 —— **不报错、就是看不见**
        #   （真跑 exe 截图才发现，代码层面完全正常）。
        #   拆行后语义也更清楚：上面一行是「抓取选项」，下面一行是「功能入口」。
        _row_plat = ttk.Frame(capf)
        _row_plat.pack(fill="x", pady=(4, 0))

        # 自动下载开关（v1.2.5）：开 = 新捕获立即自动入队下载；
        # 关（默认）= 捕获只进列表，用户选中后手动下载（原行为）
        self.auto_dl_var = tk.BooleanVar(value=self.cfg.auto_download)
        self.auto_dl_chk = ttk.Checkbutton(_row1, text="⚙ 自动下载（捕获即入队）",
                                           variable=self.auto_dl_var,
                                           command=self._on_auto_dl_toggle)
        self.auto_dl_chk.pack(side="left", padx=(2, 16))
        self._tt(self.auto_dl_chk,
                 "勾选：新捕获的视频立即自动加入下载队列。\n"
                 "不勾（默认）：只进列表，选中后手动下载。\n"
                 "注意：只对勾选之后新捕获的视频生效。")

        # 「🖼 下载图片」开关（v2.0.4 引入，v2.0.19 起**默认不勾**）：
        # 勾选 = 图片显示在列表并可下载；
        # 不勾（默认）= 列表不显示图片、新捕获的图片直接跳过、下载操作跳过图片。
        self.images_var = tk.BooleanVar(value=self.cfg.download_images)
        self.images_chk = ttk.Checkbutton(_row1, text="🖼 下载图片",
                                          variable=self.images_var,
                                          command=self._on_images_toggle)
        self.images_chk.pack(side="left", padx=16)
        self._tt(self.images_chk,
                 "勾选：图片帖也会进列表并可下载。\n"
                 "不勾（默认）：只处理视频，图片不进列表、不下载。\n"
                 "说明：本工具主打下载视频；图片混进列表会干扰挑选与批量操作，\n"
                 "因此默认关闭。需要时随时勾上（只影响勾选之后新捕获的内容）。")

        # 「🎯 自然捕获」开关（v2.0.7）：开（默认）= 播放到哪条才捕获哪条；
        # 关 = 整页列表捕获（v2.0.6 行为）
        self.natural_var = tk.BooleanVar(value=self.cfg.natural_capture)
        self.natural_chk = ttk.Checkbutton(_row1, text="🎯 自然捕获",
                                           variable=self.natural_var,
                                           command=self._on_natural_toggle)
        self.natural_chk.pack(side="left", padx=16)
        self._tt(self.natural_chk,
                 "勾选（默认）：只捕获当前播放的视频 + 随后几条缓存，不整页入库。\n"
                 "不勾：整页列表捕获（v2.0.6 行为）。")

        # 「⚡ 批量拉取」按钮（v2.0.8）：整页入库 + 页面自动滚动拉取整个视频号
        self.btn_batch = ttk.Button(_row1, text="⚡ 批量拉取", width=10,
                                    command=self._on_batch_toggle)
        self.btn_batch.pack(side="left", padx=(16, 2))
        self._tt(self.btn_batch,
                 "批量拉取整个视频号／直播回放：整页入库，并让当前选中的"
                 "视频号窗口自动滚动加载全部内容。\n"
                 "★ 短视频和直播回放都用这一个按钮，自动识别，不用分开点。\n"
                 "★ 只滚「当前聚焦」的窗口，不会把它顶到最前、不抢焦点。\n"
                 "拉到底自动停止；再点一次提前停止。\n"
                 "注意：被其他窗口遮挡时仍持续滚动；切换拉取对象需"
                 "点击目标视频号窗口。")

        # 当前模式提示（随开关实时变化）
        self.mode_label = ttk.Label(_row1, foreground="#6b7280")
        self.mode_label.pack(side="right", padx=4)

        # ===== ②-a2 「📄 公众号视频」按钮（v2.0.19 附加模块） =====
        # 默认不可用；仅当授权码含 FLAG_MP_ARTICLE_VIDEO 时才能真正解析下载。
        # 未授权时按钮仍在（客户能看到有这个功能、知道要加钱解锁），
        # 点击后弹出说明并引导去「🔑 授权管理」——比藏起来更利于成交。
        # ★ v2.0.19：公众号入口做成**独立配色**，让用户一眼找到。
        #   ttk.Button 不支持 bg 参数，必须走 Style 定义。
        #   选暖橙底 + 深色字：与整界面的灰/蓝区分开，又不刺眼；
        #   未授权时换成浅灰底（暗示需解锁），但**不禁用**（仍可点，给引导）。
        try:
            st = ttk.Style()
            # ★★★ v2.9.1 关键修复（客户报障：抖音按钮文字看不见）★★★
            #   Windows 默认主题是 vista/xpnative（原生主题），
            #   它们**完全忽略 ttk.Button 的 background/foreground** ——
            #   实测：配了青绿底白字，渲染出来是系统浅蓝底、文字还没画出来。
            #   实测对比（st.lookup 都返回配置值，但只有自绘主题真的用）：
            #     winnative/clam/alt/default/classic  → ✅ 生效
            #     vista/xpnative                      → ❌ 忽略
            #   所以切到 clam（Tk 自带自绘主题，跨平台一致、支持配色）。
            try:
                _cur = st.theme_use()
                if _cur in ("vista", "xpnative", "winnative"):
                    st.theme_use("clam")
                    # ★★ v3.0.0 关键：切主题后**必须重新取 Style 实例** ★★
                    #   实测：切换前拿到的 st 对象上 configure 的自定义样式，
                    #   在 clam 主题下 lookup 仍是默认灰 #dcdad5 ——
                    #   配置被主题重置了。重新 ttk.Style() 再 configure 才生效。
                    st = ttk.Style()
                    logger.debug(f"ttk 主题 {_cur} → clam（已重新获取 Style）")
            except Exception as _e:
                logger.debug(f"ttk 主题切换失败: {_e}")
            st.configure("Mp.TButton", background="#ffe0b2",
                         foreground="#8a4b00")
            st.map("Mp.TButton",
                   background=[("active", "#ffcc80"),
                               ("pressed", "#ffb74d")])
            st.configure("MpLocked.TButton", background="#eceff1",
                         foreground="#78909c")
            st.map("MpLocked.TButton",
                   background=[("active", "#e0e4e7")])
            # ★ v2.6.0：抖音按钮专属底色（深青，与公众号橙色区分开）
            # ★★ v3.0.0 视觉层级（UI 重构）★★
            #   原来 15 个按钮全是灰白，主操作（下载选中）和删除类
            #   看起来一样重，客户扫一眼不知道点哪个。
            #   现在给三档：
            #     Primary  绿底白字 = 主操作（下载选中）
            #     Danger   浅红底红字 = 破坏性（删除类）
            #     (默认)   灰底 = 次级操作
            # ★ v3.1.0：全局压缩 ttk.Button 的内边距（clam 默认偏大）
            #   客户要求「按钮高度小一些」，这样两行按钮能省 ~16px
            # ★ v3.1.2：横向放松到 8px（文字不再贴着边框），纵向仍保持 4px
            #   —— 高度不变，只是左右留白变匀。
            st.configure("TButton", padding=(8, 4))
            st.configure("Primary.TButton", background="#16a34a",
                         foreground="#ffffff")
            st.map("Primary.TButton",
                   background=[("active", "#15803d"), ("pressed", "#166534")])
            st.configure("Danger.TButton", background="#fee2e2",
                         foreground="#b91c1c")
            st.map("Danger.TButton",
                   background=[("active", "#fecaca"), ("pressed", "#fca5a5")])
            st.configure("Dy.TButton", background="#26a69a",
                         foreground="#ffffff")
            st.map("Dy.TButton",
                   background=[("active", "#4db6ac"),
                               ("pressed", "#00897b")])
            st.configure("DyLocked.TButton", background="#eceff1",
                         foreground="#78909c")
            st.map("DyLocked.TButton",
                   background=[("active", "#e0e4e7")])
            # ★ v3.2.0：B 站入口。用品牌粉（#fb7299 的白底变体），
            #   与「绿=主操作 / 青=抖音 / 橙=公众号 / 琥珀=授权」都区分得开，
            #   白卡片上一眼能找到，又不会抢掉主操作按钮的位置。
            st.configure("Bili.TButton", background="#fb7299",
                         foreground="#ffffff")
            st.map("Bili.TButton",
                   background=[("active", "#fc8bab"),
                               ("pressed", "#e45c84")])
            st.configure("BiliLocked.TButton", background="#eceff1",
                         foreground="#78909c")
            st.map("BiliLocked.TButton",
                   background=[("active", "#e0e4e7")])
            # ★ v3.4.0：小鹅通入口。品牌橙（比公众号的暖橙更深），
            #   与「绿=主操作 / 青=抖音 / 粉=B 站 / 橙黄=授权」区分。
            #   ⚠️ 必须**单独 configure 底色和字色**：上面那个 bordercolor
            #   循环只改描边，不设 background/foreground —— 漏了这一步的
            #   后果是「深橙描边 + 默认灰底 + 深灰字」，真跑 exe 截图才发现
            #   （代码层面完全正常，不报错）。
            st.configure("Xiaoe.TButton", background="#c2410c",
                         foreground="#ffffff")
            st.map("Xiaoe.TButton",
                   background=[("active", "#ea580c"),
                               ("pressed", "#9a3412")])
            st.configure("XiaoeLocked.TButton", background="#eceff1",
                         foreground="#78909c")
            st.map("XiaoeLocked.TButton",
                   background=[("active", "#e0e4e7")])
            # ★ v3.4.6：小程序短剧（绿泡泡）入口。紫色，跟绿/青/粉/橙都分得开。
            st.configure("Mini.TButton", background="#7c3aed",
                         foreground="#ffffff")
            st.map("Mini.TButton",
                   background=[("active", "#8b5cf6"),
                               ("pressed", "#6d28d9")])
            st.configure("MiniLocked.TButton", background="#eceff1",
                         foreground="#78909c")
            st.map("MiniLocked.TButton",
                   background=[("active", "#e0e4e7")])
            # ★ v3.1.4 两个"要找得到"的按钮（客户：授权管理 / 打开文件夹
            #   太不起眼，一眼扫过去以为是普通文字）
            #   · 授权管理 = 权益/解锁路径 → 琥珀色（暖、亮，但避开绿色的
            #     主操作和青/橙两个产品入口）
            #   · 打开文件夹 = "去我电脑里看结果" → 蓝色（导航语义）
            #   两者都加粗 + 描边同色系，白卡片上一眼能挑出来。
            st.configure("License.TButton", background="#fde68a",
                         foreground="#7c2d12",
                         font=("Microsoft YaHei UI", 9, "bold"),
                         padding=(10, 4))
            st.map("License.TButton",
                   background=[("active", "#fcd34d"), ("pressed", "#fbbf24")])
            st.configure("Folder.TButton", background="#dbeafe",
                         foreground="#1d4ed8",
                         font=("Microsoft YaHei UI", 9, "bold"),
                         padding=(10, 4))

            st.map("Folder.TButton",
                   background=[("active", "#bfdbfe"), ("pressed", "#93c5fd")])
            # ★ v3.1.2：彩色按钮统一"同色描边 + 扁平"
            #   （原来它们继承 TButton 的灰边，彩色底配灰边看着脏）
            for _name, _bd in (("Mp.TButton", "#e8a85c"),
                               ("MpLocked.TButton", "#d3dae0"),
                               ("Primary.TButton", "#15803d"),
                               ("Danger.TButton", "#f3b6b6"),
                               ("Dy.TButton", "#00897b"),
                               ("DyLocked.TButton", "#d3dae0"),
                               ("Bili.TButton", "#e45c84"),
                               ("BiliLocked.TButton", "#d3dae0"),
                               ("Xiaoe.TButton", "#c2410c"),
                               ("XiaoeLocked.TButton", "#d3dae0"),
                               ("Mini.TButton", "#6d28d9"),
                               ("MiniLocked.TButton", "#d3dae0"),
                               ("License.TButton", "#f59e0b"),
                               ("Folder.TButton", "#93c5fd")):
                try:
                    st.configure(_name, bordercolor=_bd, relief="flat",
                                 lightcolor=_bd, darkcolor=_bd)
                except Exception as _e:          # noqa: BLE001
                    logger.warn(f"按钮样式 {_name} 描边设置失败: {_e}")
        except Exception as _style_err:
            # ★ v3.0.0：不再静默！样式配置失败会导致「按钮全是灰的」，
            #   客户报障时完全看不出原因（本次 FONT 未定义就是这样被吞的）。
            logger.warn(f"按钮样式配置失败（界面配色将退化为默认灰）: "
                        f"{_style_err}")
        self.btn_mp = ttk.Button(_row_plat, text="📄 公众号视频", width=16,
                                 style="MpLocked.TButton",
                                 command=self._on_mp_article)
        self.btn_mp.pack(side="left", padx=(2, 2))
        # ★ v2.4.0：抖音批量下载（方案 A：粘贴链接）
        # 抖音按钮：未授权显示 🔒（仍可点 → 给购买引导）
        self.btn_dy = ttk.Button(_row_plat, text="🎵 抖音批量下载 🔒", width=17,
                                 style="DyLocked.TButton",
                                 command=self._on_douyin)
        self.btn_dy.pack(side="left", padx=(6, 2))
        self._tt(self.btn_dy,
                 "【抖音批量下载】**独立产品**，需专用授权码（与视频号/公众号分开）。\n"
                 "未授权时点它会提示购买方式。\n\n"
                 "特点：\n"
                 "  · 不需要安装证书（用自己的浏览器读页面数据）\n"
                 "  · 支持多个链接一次粘贴，也可粘整段分享文案\n"
                 "  · 下载的是 1080P 音视频合一的 MP4\n\n"
                 "用法：粘贴链接 → 解析 → 勾选 → 下载\n"
                 "（每条之间自动间隔 2~5 秒，避免抖音限流）")
        # ★ v3.2.0 新增 / v3.3.0 改独立授权：B 站下载（单条 + 多P）
        self.btn_bili = ttk.Button(_row_plat, text="🎬 B 站下载 🔒", width=13,
                                   style="BiliLocked.TButton",
                                   command=self._on_bilibili)
        self.btn_bili.pack(side="left", padx=(6, 2))
        self._tt(self.btn_bili,
                 "【B 站视频下载】**独立产品**，需专用授权码。\n"
                 "未授权时点它会提示购买方式。\n\n"
                 "特点：\n"
                 "  · 不需要装证书（B 站接口直连，不走代理）\n"
                 "  · 单条链接 + 多P 合集，按分P 各列一行，勾哪个下哪个\n"
                 "  · 断点续传：下到一半关掉，下次接着下\n"
                 "  · 免登录最高 720P；1080P+/4K 需登录态（本版没做）\n\n"
                 "用法：粘贴链接（BV 号 / 链接 / b23.tv 短链）→ 解析 → 勾选 → 下载")
        # ★ v3.4.0 新增：小鹅通课程下载（独立授权，与其它平台并列）
        self.btn_xiaoe = ttk.Button(_row_plat, text="🎓 小鹅通课程 🔒", width=14,
                                    style="XiaoeLocked.TButton",
                                    command=self._on_xiaoe)
        self.btn_xiaoe.pack(side="left", padx=(6, 2))
        self._tt(self.btn_xiaoe,
                 "【小鹅通课程下载】**独立产品**，需专用授权码。\n"
                 "未授权时点它会提示购买方式。\n\n"
                 "特点：\n"
                 "  · 免费/公开课**不用登录**，粘贴链接就能下\n"
                 "  · 付费课填一次网页版 Cookie 即可（不用装证书）\n"
                 "  · 多节课程一次粘贴，8 路并发下载，实测 5~6 MB/s\n"
                 "  · 分片级断点续传，关掉工具下次接着下\n"
                 "  · 自动解密 AES-128 并转成 MP4\n\n"
                 "用法：粘贴课程视频链接 → 解析 → 勾选 → 下载")
        # ★ v3.4.6 新增：小程序短剧（客户口语「绿泡泡短剧」）独立授权
        self.btn_mini = ttk.Button(_row_plat, text="🧩 绿泡泡短剧 🔒", width=15,
                                   style="MiniLocked.TButton",
                                   command=self._on_miniapp)
        self.btn_mini.pack(side="left", padx=(6, 2))
        self._tt(self.btn_mini,
                 "【小程序短剧（绿泡泡）】**独立产品**，需专用授权码。\n"
                 "未授权时点它会提示购买方式。\n\n"
                 "⚠ 它和别的平台不一样：**没有窗口、不用粘链接**。\n"
                 "打开嗅探后，在微信里进小程序播放短剧，播到哪存到哪。\n\n"
                 "特点：\n"
                 "  · 边播边存（播放器的流经代理时直接落盘）\n"
                 "  · 一集播完自动跳下一集 → 挂着就连续抓\n"
                 "  · 文件存到 <下载目录>\\小程序短剧\\第NN集_xxxx.mp4\n"
                 "  · 不能一键下整季（小程序本身的技术限制）\n\n"
                 "用法：开嗅探 → 微信里打开小程序 → 播放 → 自动落盘")
        self._tt(self.btn_mp,
                 "【公众号文章视频】下载公众号文章里的视频（附加功能）。\n"
                 "\n"
                 "用法：粘贴公众号文章链接（形如 https://mp.weixin.qq.com/s/xxx）\n"
                 "→ 自动解析出文章内全部视频 → 选清晰度下载。\n"
                 "\n"
                 "⚠ 与「视频号」是两个不同入口：\n"
                 "  · 视频号：微信→发现→视频号（用嗅探抓）\n"
                 "  · 公众号：文章页里的视频（粘贴链接解析）\n"
                 "\n"
                 "此功能需专用授权码开启；未授权时点它会提示如何解锁。")
        self._refresh_mp_button()
        self._refresh_dy_button()
        self._refresh_bili_button()
        self._refresh_xiaoe_button()
        self._refresh_mini_button()
        self._refresh_mini_button()
        self._like_stats_ok = self._has_like_stats()
        self._refresh_like_column()

        # ===== ②-b 列表上限档位（v2.0.17：档位由发布方掌控，客户端不可自配） =====
        # ★ v3.1.0 布局重构：上限 + 目录直接放进「捕获与下载」区块内，
        #   不再单独占一行（省掉一个 LabelFrame 的标题栏 + 上下边距 ≈ 30px）
        #
        # ★★★ v3.1.2 修复（真实端到端验收抓出来的）★★★
        #   上面那些复选框/按钮都是用 side="left" pack 进 capf 的，
        #   pack 会**吃掉同一行的横向空间**。下面这行 side="top" 因此只拿到
        #   那一行剩下的空隙（实测 156px），于是：
        #     · 「下载目录:」+ 输入框 + 更改… + 打开文件夹 → 全部 1×1 像素（隐形）
        #     · 「🔑 授权管理」按钮 → 1×1（客户根本点不到）
        #     · 「列表上限」提示被截成「未授权（可捕获，」
        #   实测数据（tests/probe_layout_geom.py）：TLabel 下载目录 855,134 1x1。
        #   修法：用 before=self.mode_label 把它插到那一行**之前**，
        #   让它真正独占一行；行内先 pack 右边的目录组（占位优先），
        #   左边的上限组再吃掉剩余宽度 —— 这样按钮不会被挤没。
        _info_row = ttk.Frame(capf)
        _info_row.pack(fill="x", pady=(6, 0))
        limf = ttk.Frame(_info_row)
        ttk.Label(limf, text="列表上限:").pack(side="left")
        self.limit_value_lbl = ttk.Label(
            limf, text="", font=("Microsoft YaHei UI", 9, "bold"),
            foreground="#0f766e")
        self.limit_value_lbl.pack(side="left", padx=(6, 2))
        # ★ v3.1.4：改成琥珀色加粗按钮（原来灰白小按钮混在提示文字里，
        #   客户根本注意不到；不指定 width，让 ttk 按文字自动撑开，
        #   避免"🔑 授权管理"被 width 截半截）
        self.btn_license = ttk.Button(limf, text="🔑 授权管理",
                                      style="License.TButton",
                                      command=self._on_license_input)
        if self.cfg.locked_max_records is None:
            self.btn_license.pack(side="left", padx=6)
        self._tt(self.btn_license,
                 "查看/更换授权码，解锁对应的列表上限档位：\n"
                 "轻量（500 条）/ 标准（1000 条）/ 旗舰（2000 条）/\n"
                 "至尊（2 万条）。\n"
                 "授权码与档位绑定，输入后立即生效并永久记住（config.json）。\n"
                 "换码随时可换：把新码粘进弹窗点「激活」即可，"
                 "降档会裁掉超出记录（磁盘文件保留）。\n"
                 "本版本档位由发布方预置时，无需也不能自行修改。")
        self.limit_hint = ttk.Label(limf, foreground="#6b7280")
        self.limit_hint.pack(side="left", padx=6)
        # 注：状态栏首次刷新要等 self.addon 建好（_update_status_bar 会读它），
        # 故不在此处调用，见 App.__init__ 末尾的 _refresh_limit_display()

        # ===== ③ 下载目录 =====
        # ★ v3.1.2：目录组先 pack 到右边（先占位），左边上限组再吃剩余宽度
        #   —— 反过来会让「更改…/打开文件夹」被挤成 1×1（原来就是这样）。
        dirf = ttk.Frame(_info_row)
        dirf.pack(side="right")
        ttk.Label(dirf, text="下载目录:").pack(side="left")
        self.dir_var = tk.StringVar(value=self.cfg.download_dir)
        # 宽度 52 → 34：52 字符会把整行撑爆，26 是量出来的结果
        self.dir_entry = ttk.Entry(dirf, textvariable=self.dir_var, width=26)
        self.dir_entry.pack(side="left", padx=6)
        self._tt(self.dir_entry,
                 "视频保存目录。\n点『更改…』可修改，点『打开文件夹』直达。")
        self.btn_choose_dir = ttk.Button(dirf, text="更改…", width=8,
                                         command=self._choose_dir)
        self.btn_choose_dir.pack(side="left")
        self._tt(self.btn_choose_dir, "选择新的下载目录，修改后立即生效。")
        # ★ v3.1.4：蓝色加粗（"下完了去磁盘看文件"是高频动作，原来是
        #   跟「更改…」同级的灰白按钮，客户反馈找不到）
        self.btn_open_dir = ttk.Button(dirf, text="📂 打开文件夹",
                                       style="Folder.TButton",
                                       command=self._open_download_dir)
        self.btn_open_dir.pack(side="left", padx=(6, 0))
        self._tt(self.btn_open_dir, "打开当前下载目录。")

        # 上限组最后 pack：拿剩下的宽度（提示文字可被压缩，按钮不会）
        limf.pack(side="left", fill="x", expand=True, padx=(0, 10))

        # ===== ③ 下载列表 =====
        # 标题随「⚙ 自动下载」开关联动（v1.2.5）
        self.list_frame = ttk.LabelFrame(
            main,
            text=" 视频列表（自动下载已开启：捕获即入队下载） "
            if self.cfg.auto_download
            else " 视频列表（捕获不会自动下载：选中后点『下载』或双击行） ",
            padding=4)
        # ★ v3.1.3：列表底部不再留 pady —— 下面紧跟可拖拽分隔条（见日志区前）
        self.list_frame.pack(fill="both", expand=True, pady=(4, 0))
        listf = self.list_frame

        # 工具栏分两行：先 pack 管理行（最底），再 pack 下载行（其上）
        btns2 = ttk.Frame(listf)   # 文件与记录管理（破坏性操作）
        btns2.pack(side="bottom", fill="x", pady=(0, 0))
        # ★ v3.0.0：两行按钮之间加细线分隔（视觉上区分「下载」与「清理」）
        # ★ v3.1.0：按钮区纵向压缩（客户要求减少高度占用）
        ttk.Separator(listf, orient="horizontal").pack(
            side="bottom", fill="x", pady=(1, 0))
        btns1 = ttk.Frame(listf)   # 下载操作（主要操作）
        btns1.pack(side="bottom", fill="x", pady=(2, 0))

        # ★ v2.1.9：多选操作说明常驻条（客户反馈"不知道怎么多选"）
        #   放在下载按钮行下面（视觉上属于"操作提示"，跟按钮一起读）。
        #
        #   为什么不用 tooltip：客户根本不会去悬停按钮找说明。
        #
        #   视觉迭代（实测截图两轮才达标）：
        #     ① 纯蓝字小字号 → 被按钮群淹没，读不到
        #     ② 加浅底色框 + font=(...,9,"bold") → 底色有了，但**bold 没生效**
        #        （Windows 上 "Microsoft YaHei UI" 没有独立 bold 字重，
        #         Tk 会静默回退常规体 → 看起来还是不粗）
        #     ③ 字号提到 10pt + tkinter.font 显式 weight="bold"（程序化验证生效）
        #     ④ 客户要"明显"，10pt 与按钮 9pt 差得不够 → 提到 11pt + 加大内边距
        import tkinter.font as _tkfont
        # ★ v3.1.2：11pt → 10pt。11pt 比正文大 2 号，整条横幅像"警告"，
        #   抢了表格的注意力；10pt + 粗体 + 浅蓝底仍然明显，但不再喧宾夺主。
        _hint_font = _tkfont.Font(family="Microsoft YaHei UI", size=10,
                                  weight="bold")
        self.hint_bar = tk.Frame(listf, bg="#dce9fa", bd=0,
                                 highlightthickness=1,
                                 highlightbackground="#9dbfe8")
        self.hint_bar.pack(side="bottom", fill="x", pady=(5, 5))
        self.lbl_hint = Lbl(
            self.hint_bar,
            text=("💡 点一行＝选中　│　Ctrl+点＝加选　│　"
                  "Shift+点＝连选　│　Ctrl+A＝全选　│　"
                  "「反选」＝选中反转　│　点「序号」表头＝按抓取顺序排序"),
            bg="#dce9fa", fg="#0d2d5c",
            font=_hint_font,
            anchor="w", justify="left", padx=10, pady=4)
        self.lbl_hint.pack(side="left", fill="x", expand=True)
        # 窗口窄时提示文字会截断 → 允许换行显示（宽度绑定父容器）
        self.hint_bar.bind(
            "<Configure>",
            lambda e: self.lbl_hint.configure(wraplength=max(300, e.width - 30)))

        # v2.0.19：新增「来源」列（platform）用于区分 视频号/公众号。
        # 列宽按实际内容调过：状态列要容下「下载中 100%」，文件列要容下
        # 常见中文文件名（原来太窄会被窗口右边缘截断）。
        # ★ v2.2.0：新增「序号」列（客户需求）
        #   用途：有些客户想"只下前 20 个"，有连续序号才好按数选。
        #   ★ 序号是**当前显示顺序**的编号（1,2,3...），
        #     排序/筛选变化后要重新编号 —— 见 _renumber_rows()。
        #     不做固定 id：客户要的是"第几个"，不是"哪一条"。
        # ★ v2.2.18：**「序号」列不再显示**（客户明确要求隐藏）
        #
        #   保留 seq 字段和排序能力（清空重置、按序下载仍在用），
        #   只是不在界面上占一列 —— 少一列后标题列能宽 52px。
        #
        #   ★ 隐藏方式：column(..., width=0, minwidth=0, stretch=False)
        #     配合 heading 文本置空。不能用 `displaycolumns`，
        #     因为那会让 _col_index() 算出来的索引与实际 values 错位
        #     （_row_values 仍按 8 个字段返回，索引必须一一对应）。
        # ★ v2.5.0：新增「点赞」列（客户需求：先只显示点赞，转发/推荐暂不上）
        #   点表头可按点赞排序（沿用原有 _on_tree_sort 机制）。
        #   转发/推荐/收藏/评论数**照常解析并存进 records.json**，
        #   只是不占界面 —— 以后要展示时把 "forward"/"recommend"
        #   加回 cols + heads + _row_values 三处即可。
        cols = ("no", "status", "title", "platform", "size", "source",
                "like", "time", "pub", "file")
        # ★ v3.1.6 修复（P56）：这里原来写死 `_like_stats_ok = False`，
        #   把 _build_ui 前面刚算好的授权状态**覆盖成未授权**。
        #   后果：新捕获的行（走 _on_capture 会重算一次）有数字，
        #   但**启动时从 records.json 恢复的历史行全是「—」** ——
        #   客户买了点赞包，重启工具却像没买。
        self._like_stats_ok = self._has_like_stats()
        self.tree = ttk.Treeview(listf, columns=cols, show="headings", height=16,
                                 selectmode="extended")
        # ★ v2.2.20：「大小」列也不再显示（客户要求）
        #
        #   原因：客户看到「待下载 ≈183MB」但下载后只有 18MB，反复纠结
        #   「为什么变小了」。本质是微信元数据给的是最高画质值，
        #   实际下的是当时播放档位，两者天然不同 —— 解释了也难接受。
        #   直接隐藏这一列，避免这个无解的争议。
        #   （数据仍保留在 Record.size 里，内部逻辑照常使用）
        # ★ v3.1.0 列宽重新分配（客户：标题被挤、状态列太宽浪费）
        #   状态列 115→96（"已完成""下载中 100%" 够放）
        #   标题列 330→420（长标题是主要阅读内容，优先给空间）
        #   捕获方式 110→88、时间 85→76、文件 200→180
        # ★ v3.1.4：**只有标题列可拉伸**（stretch=True），其余固定。
        #   原来 6 列全是 stretch=True，Tk 把窗口变宽多出来的像素**平均**
        #   分给 6 列 → 标题只多几十像素，长标题照样被切。
        #   现在窗口变宽全部给标题（1080 宽时标题约 460px，1240 宽时约 620px）。
        #   固定列合计 592px + 标题最小 240px = 832px < 最小窗口 1080px，
        #   不会出现"右列被窗口边缘吃掉"的溢出。
        heads = {"no": ("", 0),
                 "status": ("状态", 96), "title": ("标题", 480),
                 "platform": ("来源", 80), "size": ("", 0),
                 "source": ("捕获方式", 88),
                 "like": ("👍 点赞", 72),
                 "time": ("时间", 76),
                 # ★ v3.4.5：新增「发布」列。
                 #   客户 2026-11-13 看到 3 行同名、点赞不同以为抓重了；
                 #   实际是同一博主拿同一套文案连发的 3 条视频。
                 #   发布时间不同 = 三条不同视频，一眼可辨（比 oid 好懂）。
                 "pub": ("发布", 86),
                 "file": ("文件", 180)}
        self._head_text = {c: heads[c][0] for c in cols}
        for c in cols:
            # ★ v3.1.4：表头对齐跟数据对齐一致（原来表头一律居中、数据
            #   一律左对齐 → 「标题」「状态」表头飘在列中间，看着散）
            self.tree.heading(c, text=heads[c][0], anchor=(
                "center" if c in ("like", "no", "size") else "w"),
                command=lambda col=c: self._on_tree_sort(col))
            if c in ("no", "size"):
                # 宽度 0 + 不拉伸 + 不可拖宽 = 彻底看不见
                self.tree.column(c, width=0, minwidth=0, stretch=False)
            elif c == "like":
                # ★ v2.9.4（客户要求：各列宽度允许拖拽）：
                #   原来 minwidth == width 且 stretch=False，虽然理论上能拖，
                #   但拖动空间为 0；且 stretch=False 时 Tk 会让用户拖不动。
                #   现在给 minwidth 一个小的下限（40），用户可自由拖动加宽。
                self.tree.column(c, width=heads[c][1], minwidth=40,
                                 stretch=False, anchor="center")
            elif c == "title":
                # 唯一可拉伸列：窗口变宽的收益全部给标题
                self.tree.column(c, width=heads[c][1], minwidth=240,
                                 stretch=True)
            else:
                # ★ v2.9.4：所有可见列都允许拖拽调整宽度
                self.tree.column(c, width=heads[c][1], minwidth=40,
                                 stretch=False)
        self._seq_col_hidden = True
        self._size_col_hidden = True
        vsb = ttk.Scrollbar(listf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        # ===== 随机浮层水印（v2.0.19 防盗）=====
        # 用一个**无边框、半透明、鼠标穿透**的 Toplevel 叠在列表区上方，
        # 定时在随机位置绘制斜排水印（含本机设备码）。
        #
        # 为什么用 Toplevel 而不是 Canvas：
        #   Canvas 盖在 Treeview 上会吃掉鼠标事件（没法点列表），
        #   而 Toplevel + -transparentcolor 只让文字可见、其余像素透传，
        #   鼠标点击照常落到下面的列表上。
        #
        # 效果：
        #   · 转卖者截图时水印必被截进去
        #   · 位置每次随机 → 无法靠"裁掉固定区域"规避
        #   · 半透明浅灰 → 不干扰阅读
        # ⚠ 它拦不住会改代码的人；价值是让流转的截图带上身份。
        self._wm_win = None
        self._wm_after_id = None
        self._wm_seed = ""
        self._wm_anchor = None       # 水印窗口锚在哪个 frame 上
        try:
            self._wm_anchor = listf
            self._init_overlay_watermark(listf)
            # ★ v2.0.19 诊断：把创建结果打进日志，避免"静默失败"查不到原因
            w = getattr(self, "_wm_win", None)
            if w is not None:
                self.push_log("info", "🔒 水印层已创建（列表区浮层，缓慢飘动）")
            else:
                self.push_log("warn", "⚠ 水印层未创建（窗口无浮层，"
                                      "不影响其它功能）")
        except Exception as _e:                             # noqa: BLE001
            self._wm_win = None
            # ★ 关键：以前这里静默吞异常，导致"看不到水印"无法定位。
            #   现在明确记日志（含异常类型），便于排查。
            self.push_log("warn", f"⚠ 水印层创建失败：{type(_e).__name__}: "
                                  f"{_e}（不影响软件正常使用）")
        self.tree.tag_configure("tag_done", foreground="#15803d")
        self.tree.tag_configure("tag_failed", foreground="#dc2626")
        self.tree.tag_configure("tag_downloading", foreground="#2563eb")
        self.tree.tag_configure("tag_decrypting", foreground="#d97706")
        self.tree.tag_configure("tag_pending", foreground="#6b7280")
        self.tree.tag_configure("tag_waiting", foreground="#0f766e")
        self.tree.tag_configure("tag_stopped", foreground="#9ca3af")
        self.tree.bind("<Double-1>", self._on_tree_dclick)
        # ★ v2.2.12：右键菜单（查看评论 / 下载 / 复制标题）
        try:
            self._row_menu = tk.Menu(self.root, tearoff=0)
            self._row_menu.add_command(label="💬 查看评论",
                                       command=self._menu_show_comments)
            self._row_menu.add_separator()
            self._row_menu.add_command(label="⬇ 下载选中",
                                       command=self._download_selected)
            self._row_menu.add_command(label="📋 复制标题",
                                       command=self._menu_copy_title)
            self.tree.bind("<Button-3>", self._on_tree_right_click)
        except Exception:
            self._row_menu = None
        self.tree.bind("<Control-a>", lambda e: self._select_all())
        # v2.0.19：鼠标移到「来源」列表头时提示「双击可筛选」（见 _on_tree_motion）
        self.tree.bind("<Motion>", self._on_tree_motion)

        # ★ v3.1.4：标题被列宽硬切时，悬停 0.35s 显示全文（客户报"显示不完整"）
        #   失败必须 logger.warn —— 不许 except: pass（PITFALLS P34/P47）
        self._tip_font = None
        self._row_tip = None
        try:
            self._tip_font = tkfont.Font(font=("Microsoft YaHei UI", 9))
            self._row_tip = RowTip(self.tree, self._tip_text_for_cell)
        except Exception as _e:                      # noqa: BLE001
            logger.warn(f"标题悬停提示初始化失败（不影响列表其它功能）: {_e}")

        # ---- 工具栏 A：下载操作 ----
        self.btn_download = ttk.Button(btns1, text="⬇ 下载选中", width=12,
                                       style="Primary.TButton",
                                       command=lambda: self._download_selected())
        self.btn_download.pack(side="left")
        self._tt(self.btn_download,
                 "把选中的「待下载/失败/已停止」记录加入下载队列。\n"
                 "支持 Ctrl/Shift 多选；双击待下载行也可下载。\n"
                 "多个一起下：先 Ctrl+A 全选或 Shift 连选，再点这里。")

        # ★ v2.1.9：全选 / 反选（客户反馈不知道 Ctrl+A，给可见按钮）
        self.btn_sel_all = ttk.Button(btns1, text="全选", width=5,
                                      command=self._select_all)
        self.btn_sel_all.pack(side="left", padx=(4, 0))
        self._tt(self.btn_sel_all,
                 "选中列表里所有记录（等同 Ctrl+A）。\n"
                 "选完点『下载选中』即可批量下载。")
        self.btn_sel_inv = ttk.Button(btns1, text="反选", width=5,
                                      command=self._invert_selection)
        self.btn_sel_inv.pack(side="left", padx=2)
        self._tt(self.btn_sel_inv,
                 "把选中的变成不选、没选的变成选中。\n"
                 "常用于：先全选 → 反选 → 只下没下过的。")

        self.btn_stop = ttk.Button(btns1, text="停止下载", width=9,
                                   command=lambda: self._stop_selected())
        self.btn_stop.pack(side="left", padx=4)
        self._tt(self.btn_stop, "停止选中的「排队中/下载中/解密中」任务。")
        self.btn_stop_all = ttk.Button(btns1, text="停止所有下载", width=13,
                                       command=self._stop_all_downloads)
        self.btn_stop_all.pack(side="left", padx=4)
        # ★ v2.2.12：查看评论（客户需求：像视频号一样的评论区）
        self.btn_comments = ttk.Button(btns1, text="💬 查看评论", width=12,
                                       command=self._show_comments)
        self.btn_comments.pack(side="left", padx=(8, 4))
        # ★ v2.2.15：下载评论（支持批量，选中多条即可）
        self.btn_dl_comments = ttk.Button(
            btns1, text="⬇ 下载评论", width=11,
            command=self._download_comments)
        self.btn_dl_comments.pack(side="left", padx=(0, 4))
        self._tt(self.btn_dl_comments,
                 "把选中视频的评论保存成文件（.txt 给人看 + .json 给程序用）。\n"
                 "支持批量：Ctrl/Shift 多选后点这里，一次导出多个视频的评论。\n"
                 "保存位置：下载目录下的「评论」文件夹。")
        self._tt(self.btn_comments,
                 "查看选中视频的评论（和视频号评论区一样的展示）。\n"
                 "评论会在你于微信里点开该视频评论区时自动抓取，\n"
                 "不需要下载视频。")
        self._tt(self.btn_stop_all,
                 "一键停止所有「排队中/下载中/解密中」的任务。\n"
                 "注意：已完成的保留；停止后可对选中项点『重试失败』重新下载。")
        self.btn_dl_all = ttk.Button(btns1, text="下载全部待下载", width=15,
                                     command=lambda: self._download_all_waiting())
        self.btn_dl_all.pack(side="left", padx=4)
        self._tt(self.btn_dl_all,
                 "把列表里所有「待下载」记录一次性入队。\n"
                 "注意：数量多时按队列依次下载，速度受 CDN 限制。")
        self.btn_cancel_queued = ttk.Button(btns1, text="取消所有排队", width=13,
                                            command=self._cancel_all_queued)
        self.btn_cancel_queued.pack(side="left", padx=4)
        self._tt(self.btn_cancel_queued,
                 "把所有「排队中」的任务恢复成「待下载」状态。\n"
                 "「待下载」任务尚未入队，无需取消；\n"
                 "正在下载中的不会中断；之后可重新点『下载选中』或"
                 "『下载全部待下载』。")
        self.btn_retry = ttk.Button(btns1, text="重试失败", width=9,
                                    command=lambda: self._retry())
        self.btn_retry.pack(side="left", padx=4)
        self._tt(self.btn_retry,
                 "把选中的「失败/已停止」记录重新入队。\n"
                 "注意：链接可能已过期，仍失败需重新嗅探。")
        self.btn_redl = ttk.Button(btns1, text="↻ 重新下载", width=12,
                                   command=lambda: self._redownload_selected())
        self.btn_redl.pack(side="left", padx=4)
        self._tt(self.btn_redl,
                 "对「已完成/失败/已停止」记录重新下载，成功后覆盖旧文件。\n"
                 "文件打不开/播放不了时用它。")
        # ---- 工具栏 B：文件与记录管理 ----
        self.btn_open_file = ttk.Button(btns2, text="打开文件", width=9,
                                        command=lambda: self._open_file())
        self.btn_open_file.pack(side="left", padx=4)
        self._tt(self.btn_open_file,
                 "用系统默认播放器打开选中记录的已下载文件。")
        self.btn_open_folder = ttk.Button(btns2, text="打开文件夹", width=11,
                                          command=lambda: self._open_folder())
        self.btn_open_folder.pack(side="left")
        self._tt(self.btn_open_folder,
                 "打开选中记录所在文件夹；未选中时打开下载目录。")
        ttk.Separator(btns2, orient="vertical").pack(side="left", fill="y", padx=6)
        self.btn_del_rec = ttk.Button(btns2, text="删除记录", width=9,
                                      style="Danger.TButton",
                                      command=lambda: self._del_record())
        self.btn_del_rec.pack(side="left", padx=4)
        self._tt(self.btn_del_rec,
                 "删除选中的 N 条记录（视频文件保留）。\n"
                 "支持 Ctrl/Shift 多选。")
        self.btn_del_file = ttk.Button(btns2, text="删除文件+记录", width=14,
                                       style="Danger.TButton",
                                       command=lambda: self._del_file())
        self.btn_del_file.pack(side="left")
        self._tt(self.btn_del_file,
                 "删除选中的 N 条记录及其已下载文件。\n"
                 "注意：文件删除后不可恢复，谨慎操作。")
        ttk.Separator(btns2, orient="vertical").pack(side="left", fill="y", padx=6)
        self.btn_clr_done = ttk.Button(btns2, text="清空已完成", width=11,
                                       style="Danger.TButton",
                                       command=lambda: self._clear_done())
        self.btn_clr_done.pack(side="left", padx=4)
        self._tt(self.btn_clr_done, "删除所有「已完成」记录（文件保留）。")
        self.btn_clr_fail = ttk.Button(btns2, text="清空失败", width=9,
                                       style="Danger.TButton",
                                       command=lambda: self._clear_failed())
        self.btn_clr_fail.pack(side="left")
        self._tt(self.btn_clr_fail, "删除所有「失败」记录（文件保留）。")
        self.btn_del_all = ttk.Button(btns2, text="删除全部记录", width=13,
                                      command=self._del_all_records)
        self.btn_del_all.pack(side="left", padx=(8, 0))
        self._tt(self.btn_del_all,
                 "清空整个视频清单（所有状态）。\n"
                 "只删记录，已下载的文件保留在磁盘。")

        # ===== ④ 日志区 =====
        # ★★ v2.9.6 布局修复（客户报障：日志区看不见）★★
        #   原代码 `fill="both"` 但**没有 expand**，而上面的视频列表区
        #   `expand=True` 会吃掉全部剩余空间 → 日志区被压成 0 高度。
        #   修法：加 expand=True，让两个区域按比例分配剩余空间。
        # ★★★ v2.9.9 根治（客户三次反馈：日志框太小/看不见）★★★
        #   前面试过 pack 双 expand、side=bottom、grid weight，都压不住：
        #   因为 main 里还堆着引擎区/捕获设置/上限/目录等一堆 pack 控件，
        #   Tk 给 expand 兄弟分空间时，日志区总是抢不过列表区（列表里有
        #   Treeview + 2 行按钮 + 多选提示条，本身也全用 expand）。
        #
        #   最终解法：给日志区套一个**固定高度的容器**（height=320px，
        #   pack_propagate(False) 禁止子控件撑大/缩小它），日志区再填满它。
        #   这样无论窗口怎么变、列表区多贪，日志区都稳占 320px。
        # ★ v3.1.2：210 → 236。日志控件从右侧竖排改到顶部一行（见下），
        #   多出的 26px 用来补回那一行，文本可见行数不变。
        # ★ v3.1.3：236 → 用户可拖拽（默认 156，把高度让给视频列表）。
        #   高度值来自 self._log_h（配置项 log_pane 有记忆值就用记忆值）。
        self._log_h = self._split_default_h()
        _log_holder = tk.Frame(main, height=self._log_h, bg=self.C_PAGE)
        # ★★ v2.9.9 关键：必须用 before=self.list_frame ★★
        #   Tk 的 pack 按调用顺序分配空间：
        #   list_frame 在 2994 行就先 pack 了（expand=True，抢走全部剩余），
        #   等 3295 行才 pack 日志区时已经没空间可分了 → 只剩 30px。
        #   before= 强制把日志区插到列表区**之前**的分配顺序里，
        #   这样日志区先拿到固定高度，列表区再吃剩下的。
        _log_holder.pack(side="bottom", fill="x", expand=False,
                         pady=(0, 0), before=self.list_frame)
        _log_holder.pack_propagate(False)      # ★ 锁死高度，不让子控件改变它
        self._log_holder = _log_holder

        # ---- v3.1.3：列表 / 日志 之间的可拖拽分隔条 ----
        #   pack 顺序很关键（P41 的教训：别人吃剩的空间不靠谱）：
        #     ① 日志区先 pack(side="bottom", before=list_frame)  → 独占底部
        #     ② 分隔条随后 pack(side="bottom", before=list_frame) → 落在日志区之上
        #     ③ 列表区 expand=True 吃掉剩下的全部 → 拖分隔条时列表自动让位
        #   三者都用 before=list_frame，保证在"列表抢空间"之前就分好。
        # ★ 为什么用 Canvas 而不是「一个 Frame + 三个 Frame 小横杠」：
        #   实测（exe + 真实鼠标）：压在 2px 高的子横杠上拖**不动**，
        #   按在横杠旁边的空白处才能拖。子控件是独立窗口，在 200% 缩放下
        #   这种 4 物理像素高的窗口命中极不稳定，而用户偏偏就爱点那三条杠。
        #   改成一个 Canvas 铺满整条，三条杠用 canvas item 画 —— 命中区
        #   就是一整块，点哪儿都能拖。
        self.split_grip = tk.Canvas(main, height=self.SPLIT_H, bg=self.C_PAGE,
                                    bd=0, highlightthickness=0,
                                    cursor="sb_v_double_arrow", takefocus=0)
        self.split_grip.pack(side="bottom", fill="x", before=self.list_frame)
        self._grip_items = [
            self.split_grip.create_rectangle(0, 0, 46, 2,
                                             fill="#aab8cc", outline="")
            for _ in range(3)
        ]
        self.split_grip.bind("<Configure>", self._draw_grip)
        self.split_grip.bind("<Enter>", lambda e: self._split_hover(True), add="+")
        self.split_grip.bind("<Leave>", lambda e: self._split_hover(False), add="+")
        self.split_grip.bind("<Button-1>", self._on_split_press)
        self.split_grip.bind("<B1-Motion>", self._on_split_drag)
        self.split_grip.bind("<ButtonRelease-1>", self._on_split_release)
        # 双击复位到默认高度（客户拖乱了能一键还原）
        self.split_grip.bind("<Double-Button-1>", self._on_split_reset)
        self._tt(self.split_grip,
                 "按住这条横条上下拖动，可调整「视频列表」与「日志」的高度。\n"
                 "双击 = 恢复默认高度。拖动后的高度会自动记住。")

        logf = ttk.LabelFrame(_log_holder, text=" 日志 ", padding=4)
        # ★ v3.1.3：上方留 4px，别让「日志」标题贴住拖拽把手
        logf.pack(fill="both", expand=True, pady=(4, 0))

        # ★ v3.1.2：控件从「右侧竖排」改到「顶部一行」。
        #   原来 checkbox 在右上、两个按钮在右下，属于同一个容器却分居两端，
        #   把日志文本挤窄、右侧留一条空白竖带 —— 看着很乱。
        #   控件本身、command、变量**一字未改**，只换了父容器和 pack 方向。
        _logbar = ttk.Frame(logf)
        _logbar.pack(side="top", fill="x", pady=(0, 4))
        self.auto_scroll_var = tk.BooleanVar(value=True)
        self.auto_scroll_chk = ttk.Checkbutton(_logbar, text="自动滚动",
                                               variable=self.auto_scroll_var)
        self.auto_scroll_chk.pack(side="left", padx=(2, 0))
        self._tt(self.auto_scroll_chk,
                 "日志自动滚动到最新；取消勾选可回看历史日志。")
        self.btn_clear_log = ttk.Button(_logbar, text="清空", width=6,
                                        command=self._clear_log)
        self.btn_clear_log.pack(side="right")
        self._tt(self.btn_clear_log,
                 "清空日志区显示（不影响落盘的完整日志）。")
        self.btn_copy_log = ttk.Button(_logbar, text="📋 复制日志", width=10,
                                       command=self._copy_log)
        self.btn_copy_log.pack(side="right", padx=(0, 4))
        self._tt(self.btn_copy_log,
                 "把日志区内容（含版本/时间/引擎状态）复制到剪贴板，\n"
                 "方便粘贴给开发者排查问题。")

        self.log_text = tk.Text(logf, height=12, bg="#0b1020", fg="#d1d5db",
                                insertbackground="#d1d5db", relief="flat",
                                font=("Consolas", 9), wrap="word", state="disabled",
                                padx=8, pady=6)
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=lsb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        for tag, color in (("info", "#7dd3fc"), ("ok", "#86efac"),
                           ("warn", "#fde047"), ("error", "#fca5a5"), ("dim", "#9ca3af")):
            self.log_text.tag_configure(tag, foreground=color)


        self._refresh_tree_all()
        self._update_capture_hint()
        # 首次启动自动弹出「用户使用说明」（v2.0.16）
        if not self.cfg.guide_auto_shown:
            self.root.after(300, self._open_guide)

    # ---------------- 列表 / 日志 高度拖拽（v3.1.3） ----------------
    def _split_default_h(self) -> int:
        """日志区初始高度：配置有记忆值就用，否则出厂默认。"""
        h = 0
        try:
            h = int(getattr(self.cfg, "log_pane", 0) or 0)
        except Exception as e:          # 配置项被手改成非数字
            logger.warn(f"读取日志区高度配置失败，改用默认值：{type(e).__name__}: {e}")
            h = 0
        if h <= 0:
            h = self.LOG_PANE_DEFAULT
        # 防御：手改配置文件写了个离谱值（负数/9999）也不能把界面挤没
        return max(self.LOG_PANE_MIN, min(h, 600))

    def _apply_log_h(self, want: int):
        """把日志区高度设为 want，自动夹在 [LOG_MIN, 可用总高-LIST_MIN]。

        ★ 关键（实测踩过）：「可用总高」必须用**按下那一刻**冻结的值。
          拖动中每次 configure() 后几何要等 idle 才更新，如果这里现读
          list_frame.winfo_height()，拿到的是上一帧的旧值 → 连续移动时
          上限会一级级累加（实测日志被拖到 544px，列表本该兜底却也跟着涨）。
          冻结 span = 列表高 + 日志高（窗口不变时是不变量）就没这问题。
        """
        span = int(getattr(self, "_split_span", 0) or 0)
        if span <= 0:                       # 非拖动场景（如双击复位）
            try:
                span = (self.list_frame.winfo_height()
                        + self._log_holder.winfo_height())
            except Exception:
                span = 0
        hi = (span - self.LIST_PANE_MIN) if span > 0 else 900
        hi = max(self.LOG_PANE_MIN, min(hi, 900))
        h = max(self.LOG_PANE_MIN, min(int(want), hi))
        if h == self._log_h:
            return
        self._log_h = h
        try:
            self._log_holder.configure(height=h)
        except Exception as e:          # 窗口正在销毁
            logger.warn(f"调整日志区高度失败：{type(e).__name__}: {e}")

    def _on_split_press(self, _ev=None):
        # 拖动开始：冻结两个不变量（可用总高 / 日志底边），全程只用它们
        try:
            self._split_span = (self.list_frame.winfo_height()
                                + self._log_holder.winfo_height())
            holder = self._log_holder
            self._split_bottom = holder.winfo_rooty() + holder.winfo_height()
            # 启动瞬间布局还没结算时两个值可能还是 1/0，这种"假不变量"
            # 会把日志直接夹到最小值 —— 干脆不用它，退回现读几何
            if self._split_span < self.LOG_PANE_MIN + self.LIST_PANE_MIN:
                self._split_span = 0
        except Exception as e:
            logger.warn(f"读取分隔条起始位置失败：{type(e).__name__}: {e}")
            self._split_span, self._split_bottom = 0, 0
        self._split_hover(True)

    def _on_split_drag(self, ev):
        """拖动分隔条：日志高度 = 冻结的日志底边 - 鼠标 y。"""
        try:
            bottom = int(getattr(self, "_split_bottom", 0) or 0)
            if bottom <= 0:
                bottom = (self._log_holder.winfo_rooty()
                          + self._log_holder.winfo_height())
            self._apply_log_h(bottom - ev.y_root)
        except Exception as e:
            logger.warn(f"拖动分隔条失败：{type(e).__name__}: {e}")

    def _on_split_release(self, _ev=None):
        self._split_hover(False)
        self._split_span = 0                # 松开后恢复"现读几何"模式
        self._split_bottom = 0
        # 记住高度（写配置文件；值没变就不写，避免频繁落盘）
        try:
            if int(getattr(self.cfg, "log_pane", 0) or 0) != int(self._log_h):
                self.cfg.log_pane = int(self._log_h)
                self.cfg.save()
        except Exception as e:
            logger.warn(f"保存日志区高度失败：{type(e).__name__}: {e}")

    def _on_split_reset(self, _ev=None):
        """双击分隔条 = 回到默认高度。"""
        try:
            self._split_span = 0            # 先用现读几何算准，再应用
            self._apply_log_h(self.LOG_PANE_DEFAULT)
            self.cfg.log_pane = int(self._log_h)
            self.cfg.save()
            self._append_log("info",
                             f"界面：视频列表/日志高度已恢复默认（日志 {self._log_h}px）")
        except Exception as e:
            logger.warn(f"重置分隔条失败：{type(e).__name__}: {e}")

    def _split_hover(self, on: bool):
        """悬停高亮：让客户看得出这条横杠可以拖。"""
        try:
            for item in self._grip_items:
                self.split_grip.itemconfigure(
                    item, fill="#5b7291" if on else "#aab8cc")
            self.split_grip.configure(bg="#e9eef6" if on else self.C_PAGE)
        except Exception:
            pass

    def _draw_grip(self, _ev=None):
        """三条短杠画在握把正中（窗口变宽时跟着重画）。"""
        try:
            w = self.split_grip.winfo_width() or 1200
            h = self.split_grip.winfo_height() or self.SPLIT_H
            cx, cy = w // 2, h // 2
            for i, item in enumerate(self._grip_items):
                y = cy - 6 + i * 6
                self.split_grip.coords(item, cx - 23, y - 1, cx + 23, y + 1)
        except Exception as e:
            logger.warn(f"绘制分隔条握把失败：{type(e).__name__}: {e}")

    # ---------------- 引擎控制 ----------------
    def _on_restore_proxy(self):
        """应急：恢复网络代理 + 同步重置引擎状态。
        恢复代理后流量不再经过本工具 → 嗅探必然失效，所以若引擎在运行
        就一并停止（按钮回到「启动嗅探」），避免界面状态与实际能力不符。
        代理恢复：有快照 → 按快照恢复（原 Clash/VPN 端口 or 原无代理）；
        无快照 → 兜底关闭系统代理。"""
        if self.engine.running and not mb.askyesno(
                "恢复网络代理",
                "嗅探引擎正在运行。点击后将：\n"
                "  1) 停止嗅探引擎\n"
                "  2) 把系统代理恢复到本工具接管前的状态\n"
                "（进行中的下载不受影响）\n\n继续？"):
            return

        def _job():
            # 先停引擎：stop() 内部会恢复代理、释放端口，
            # 并推送 engine_state → 按钮自动回到「▶ 启动嗅探」
            if self.engine.running:
                self.engine.stop()
            # 再以持久快照为准做一次兜底恢复（文件快照 = 接管前状态）
            ok, desc = restore_proxy(config.PROXY_BACKUP_FILE)
            self.push_log("ok" if ok else "error", f"网络代理：{desc}")
            if ok:
                self._update_status_bar()

        threading.Thread(target=_job, daemon=True).start()

    def _on_auto_dl_toggle(self):
        """「⚙ 自动下载」开关（v1.2.5）：开 = 新捕获立即自动入队下载；
        关（默认）= 捕获只进列表，用户选中后手动下载。
        状态持久化到 config.json；列表框标题随开关联动。
        注意：只对开关打开后新捕获的视频生效，已在列表的
        「待下载」条目不会自动补下（手动点选即可）。"""
        on = bool(self.auto_dl_var.get())
        self.addon.auto_download = on
        self.cfg.auto_download = on
        self.cfg.save()
        self.list_frame.config(
            text=" 视频列表（自动下载已开启：捕获即入队下载） " if on
            else " 视频列表（捕获不会自动下载：选中后点『下载』或双击行） ")
        self.push_log("info",
            "自动下载：开 —— 新捕获的视频将立即自动加入下载队列" if on
            else "自动下载：关 —— 请在列表选中视频后点「⬇ 下载选中」")
        self._update_capture_hint()

    def _on_images_toggle(self):
        """「🖼 下载图片」开关（v2.0.4）：
        勾选（默认）= 图片显示在列表并可下载；
        取消 = 列表不显示图片、新捕获的图片直接跳过、下载操作跳过图片。"""
        on = bool(self.images_var.get())
        self.cfg.download_images = on
        self.addon.allow_images = on
        self.cfg.save()
        if on:
            self.push_log("ok", "🖼 下载图片：开 —— 图片会显示在列表并可下载")
        else:
            dropped = 0
            for rid in [r.id for r in self.store.items.values() if r.is_image]:
                self._remove_row(rid)  # 同步清树行 / store / url 映射
                dropped += 1
            self.push_log("warn",
                f"🖼 下载图片：关 —— 已从列表移除 {dropped} 条图片记录，"
                "之后的图片捕获将直接跳过（已下载的图片文件保留在磁盘，"
                "重新开启后需重新捕获）" if dropped else
                "🖼 下载图片：关 —— 之后的图片捕获将被跳过，不再显示/下载")
        self._dirty = True
        self._update_status_bar()
        self._update_capture_hint()

    def _on_natural_toggle(self):
        """「🎯 自然捕获」开关（v2.0.7）：
        开（默认）= 列表数据先缓存为候选，播放到哪条才捕获哪条
        （加上紧随其后的几条缓存），不会整页一次性入库；
        关 = 恢复整页列表捕获（v2.0.6 行为）。"""
        on = bool(self.natural_var.get())
        self.cfg.natural_capture = on
        self.addon.natural_capture = on
        self.cfg.save()
        self.push_log("ok",
            "🎯 自然捕获：开 —— 只捕获当前播放的视频 + 随后几条缓存，"
            "不会整页入库" if on else
            "🎯 自然捕获：关 —— 列表数据将整页捕获（v2.0.6 行为）")
        self._update_capture_hint()

    def _on_batch_toggle(self):
        """「⚡ 批量拉取」按钮（v2.0.8）：开/关一次。"""
        self._set_batch(not self.addon.batch_mode)

    # ────────── 网络探测（v2.7.3）──────────
    @staticmethod
    def _net_ok(timeout: float = 2.0) -> bool:
        """粗判当前有没有外网（断网时不该继续空转滚动）。"""
        import socket
        for host, port in (("www.qq.com", 443), ("channels.weixin.qq.com", 443)):
            try:
                socket.create_connection((host, port), timeout=timeout).close()
                return True
            except Exception:
                continue
        return False

    # ────────── 批量拉取的滚轮兜底（v2.7.2）──────────
    def _start_batch_wheel_fallback(self):
        """批量拉取期间的滚轮翻页（页面脚本不可用时的唯一推进手段）。

        ★ 为什么必须有（2026-10-29）
          批量翻页原本靠页面内 JS（`el.scrollTop = scrollHeight`）。
          微信 4.2 把视频号改成原生渲染后，页面没有可注入的 HTML
          （心跳里「页面注入 0 次」「批量 无」），JS 翻页器根本不运行 ——
          此时滚轮兜底不是"补充"，而是唯一能让列表往下走的机制。

        ★ v3.4.22 修三个真问题（客户实测「点了 1 分钟才翻」「翻着又停了」）

          ① 崩：`_stop_batch_wheel_fallback()` 会把 `self._bw_stop` 置 None，
             而循环每轮都读 `self._bw_stop.is_set()` →
             `AttributeError: 'NoneType' object has no attribute 'is_set'`
             （实测日志 22:36:58）。线程一死翻页永久停止，界面却仍是
             「停止批量」，客户只看到"不动了"。
             → 线程内持有局部 Event，`self._bw_stop` 只作对外开关。

          ② 慢：原来第一次滚动要求「连续 12 秒没有新捕获」。批量一开就把
             整屏几十条列表数据入库，捕获一直在涨 → 计时被反复刷新 →
             拖到 1 分钟才滚第一下。
             → 开启后立刻按固定节拍滚（3 秒预热 + 4 秒一拍），
             捕获多少与翻页节拍无关。

          ③ 误判到底：判"还滚得动吗"读 `addon.scroll_height`，而它只由
             页面内 JS 轮询上报。4.2 原生渲染下恒为 0 →
             `pos_after != pos_before` 永远为假 → 8 轮（约 40 秒）就
             「判定已拉到底，自动停止」。这就是"翻着又停了"。
             → 有 JS 信号时仍按高度判（准）；没有时改按"连续多久没有新增"
             判，耐心放大到 60 秒，措辞不武断。

        ★ 为什么不抢焦点
          只用 PostMessage(WM_MOUSEWHEEL) 投递给窗口，不 SetForegroundWindow、
          不移动光标 —— 客户要求「翻动时不要把回放窗口顶到最前」。
        """
        if getattr(self, "_bw_stop", None) is not None:
            return
        import threading as _th
        stop_ev = _th.Event()        # ★ 局部持有：线程只看它，永不为 None
        self._bw_stop = stop_ev

        # 参数可被实例属性覆盖 —— 单测要把它压到毫秒级，生产用默认值。
        WARMUP = float(getattr(self, "_bw_warmup", 3.0))    # 稳定 3 秒即翻第一屏
        TICK = float(getattr(self, "_bw_tick", 4.0))        # 之后每拍（与捕获无关）
        SETTLE = float(getattr(self, "_bw_settle", 0.8))    # 滚后等页面响应
        IDLE_JS = int(getattr(self, "_bw_idle_js", 8))      # 有高度信号：8 轮不变→到底
        IDLE_NOJS_ROUNDS = int(getattr(self, "_bw_idle_nojs", 15))  # 无信号：约 60 秒

        def _loop():
            last_count = self.addon.capture_count
            last_grow = time.time()
            idle_rounds = 0
            js_alive = False
            warned_nojs = False
            grew_once = False
            first_tick = True
            ticks = 0
            no_win_warned = 0.0     # 「没找到窗口」的提示节流（每 60 秒最多一条）
            try:
                while not stop_ev.is_set():
                    # ② 固定节拍：第一拍只等 3 秒，之后恒定 4 秒
                    stop_ev.wait(WARMUP if first_tick else TICK)
                    first_tick = False
                    if stop_ev.is_set():
                        break
                    if not getattr(self.addon, "batch_mode", False):
                        break
                    # 页面 JS 已判到底 → 兜底立刻收手（v2.7.5）
                    if getattr(self.addon, "batch_done_at", 0):
                        self.push_log(
                            "ok",
                            f"⚡ 页面已报告滚动到底"
                            f"（本次共抓 {getattr(self.addon, 'batch_count', 0)} 条），"
                            "兜底停止")
                        return

                    n = self.addon.capture_count
                    if n != last_count:
                        last_count = n
                        last_grow = time.time()
                        idle_rounds = 0
                        grew_once = True

                    h = getattr(self.addon, "scroll_height", 0) or 0
                    if h > 0:
                        js_alive = True
                    elif not warned_nojs:
                        # 说一次就够，这也是排查时最需要的一句话
                        warned_nojs = True
                        self.push_log(
                            "info",
                            "⚡ 当前微信为原生渲染，页面内翻页器不可用，"
                            "已改用滚轮逐屏推进（不抢窗口焦点）")

                    # ③ 网络探测每 3 拍一次（每次最多 4 秒，太频繁会拖慢节拍）
                    ticks += 1
                    if ticks % 3 == 1 and not self._net_ok():
                        self.push_log(
                            "warn",
                            f"⚠ 网络已断开（或视频号页面连不上），"
                            f"已自动停止批量拉取。当前已抓 "
                            f"{getattr(self.addon, 'batch_count', 0)} 条，"
                            "恢复网络后重新点『⚡ 批量拉取』可继续"
                            "（已抓过的不会重复）")
                        self.ui_q.put(("batch_autostop", "网断"))
                        return

                    from .autopage import find_video_window, post_wheel
                    hwnd, rect = find_video_window()
                    if not hwnd or not rect:
                        # ★ 节流（v3.4.23）：这条每拍（4 秒）都会触发，实测一次
                        #   运行 210 行日志里 190 行是同一句，真正有用的信息全被
                        #   埋掉了；而且窗口最小化时 GetWindowRect 是任务栏按钮
                        #   坐标（157x25），永远找不到 —— 必须提示"别最小化"。
                        _now = time.time()
                        if _now - no_win_warned >= 60:
                            no_win_warned = _now
                            self.push_log(
                                "warn",
                                "⚠ 没找到视频号窗口，翻页暂停 —— 请把"
                                "「微信 → 视频号」窗口打开并显示列表"
                                "（窗口**不要最小化**；最小化时无法滚动）")
                        continue

                    pos_before = h
                    cx = (rect[0] + rect[2]) // 2
                    cy = (rect[1] + rect[3]) // 2
                    post_wheel(hwnd, -120 * 6, cx, cy)      # 一次 6 格
                    try:
                        time.sleep(SETTLE)
                    except Exception:
                        pass
                    pos_after = getattr(self.addon, "scroll_height", 0) or 0

                    if js_alive:
                        # ③-有信号：高度还在变 = 还有内容（沿用原判据，准确）
                        if pos_after != pos_before:
                            idle_rounds = 0
                            grew_once = True
                        else:
                            idle_rounds += 1
                        need = IDLE_JS + (3 if grew_once else 0)
                        if idle_rounds >= need:
                            self.push_log(
                                "ok",
                                f"⚡ 连续 {need} 次滚动页面高度都没变化，"
                                f"判定已拉到底，自动停止。本次共抓 "
                                f"{getattr(self.addon, 'batch_count', 0)} 条")
                            self.ui_q.put(("batch_autostop", "到底"))
                            return
                    else:
                        # ③-无信号（4.2 原生渲染）：只能按「多久没有新增」判。
                        #   耐心放到约 60 秒，措辞不武断 —— 宁可多滚几下，
                        #   也不要像以前 40 秒就宣布到底（客户手动一看还有）。
                        flat = time.time() - last_grow
                        if flat >= IDLE_NOJS_ROUNDS * TICK:
                            self.push_log(
                                "ok",
                                f"⚡ 已连续 {int(flat)} 秒没有新内容进来，"
                                f"判为拉到底并停止。本次共抓 "
                                f"{getattr(self.addon, 'batch_count', 0)} 条。"
                                "若你看到列表下面还有内容，请再点一次"
                                "『⚡ 批量拉取』（已抓过的不会重复）")
                            self.ui_q.put(("batch_autostop", "到底"))
                            return

                    # 进度日志：只在 1/2/4/8… 拍打一次，避免刷屏
                    if ticks in (1, 2, 4, 8, 16, 32, 64, 128, 256):
                        if js_alive:
                            self.push_log(
                                "info",
                                f"⚡ 已翻 {ticks} 屏（页面高度 {pos_after}，"
                                f"已抓 {getattr(self.addon, 'batch_count', 0)} 条）")
                        else:
                            self.push_log(
                                "info",
                                f"⚡ 已翻 {ticks} 屏（最近一次新增 "
                                f"{int(time.time() - last_grow)} 秒前，"
                                f"已抓 {getattr(self.addon, 'batch_count', 0)} 条）")
            except Exception as e:                       # noqa: BLE001
                # ★ 绝不静默退出：以前 except: continue 会把崩溃吞掉，
                #   客户只看到"不翻了"，日志里什么都没有。
                self.push_log(
                    "err",
                    f"❌ 滚轮翻页线程异常退出：{type(e).__name__}: {e}\n"
                    "批量拉取已失效，请重新点『⚡ 批量拉取』；"
                    "若反复出现请把日志发回")
            finally:
                # 线程正常/异常结束都清掉对外开关，允许下次重新启动
                if getattr(self, "_bw_stop", None) is stop_ev:
                    self._bw_stop = None

        self._bw_thread = _th.Thread(target=_loop, daemon=True)
        self._bw_thread.start()

    def _stop_batch_wheel_fallback(self):
        ev = getattr(self, "_bw_stop", None)
        if ev is not None:
            try:
                ev.set()
            except Exception:
                pass
            self._bw_stop = None

    def _set_batch(self, on: bool, auto: str = ""):
        """批量拉取开关（v2.0.8；v2.0.17 抽出以便「满档自动停止」复用）。

        auto 非空时用于区分自动停止（满档）与用户手动停止的日志文案。
        """
        if on == self.addon.batch_mode and not auto:
            return
        self.addon.batch_mode = on
        self.addon.batch_count = 0
        self.addon._batch_seen_count = self.addon.capture_count  # 续跑信号基线（v2.0.18）
        if on:
            # 批量模式：列表数据全部入列（与「🎯 自然捕获」互斥）
            self.addon.natural_capture = False
            self.natural_var.set(False)
            self.addon._batch_active = True
            self.btn_batch.config(text="■ 停止批量")
            self._start_batch_wheel_fallback()
            self.push_log("ok",
                "⚡ 批量拉取已开启：列表数据将整页入库。\n"
                "【短视频】和【直播回放】都用这一个按钮，会自动识别：\n"
                "  · 短视频：整页入库 + 逐屏往下滚\n"
                "  · 直播回放（≥10 分钟）：整页全部入库 + 滚到底\n"
                "滚动不会把窗口顶到最前、不抢焦点；被其他窗口遮挡也继续滚。\n"
                "拉到底或点『停止批量』才停；若中途停下还有内容，再点一次即可"
                "（已抓过的不会重复）。")
        else:
            self.addon.natural_capture = self.cfg.natural_capture
            self.natural_var.set(self.cfg.natural_capture)
            self.addon._batch_active = False
            self.btn_batch.config(text="⚡ 批量拉取")
            self._stop_batch_wheel_fallback()
            if auto == "网断":
                pass          # 提示已由兜底线程给出
            elif auto == "到底":
                pass          # 同上
            elif auto:
                pass          # 满档，由调用方给出
            else:
                self.push_log("info",
                    f"⚡ 批量拉取已停止（本次新增 {self.addon.batch_count} 条，"
                    "已恢复自然捕获）")
        self._update_status_bar()
        self._update_capture_hint()

    def _update_capture_hint(self):
        """捕获设置区的实时模式提示（v2.0.9 UI 布局）。"""
        if not hasattr(self, "mode_label"):
            return
        parts = ["自动下载: 开" if self.cfg.auto_download else "自动下载: 关",
                 "图片: 开" if self.cfg.download_images else "图片: 关"]
        if getattr(getattr(self, "addon", None), "batch_mode", False):
            parts.append("⚡ 批量拉取中")
        else:
            parts.append("🎯 自然捕获" if self.cfg.natural_capture else "整页捕获")
        self.mode_label.config(text=" | ".join(parts))

    def _cleanup_stale_tmp(self):
        """启动时清理超期断点文件（v2.2.0 / v3.1.5 扩到 .part 子目录）。

        ★ 背景：为了让"停止下载/网络中断/关掉工具"后能接着下，
          下载失败时会**保留**断点文件。但攒多了会占磁盘。
          规则：只删 **7 天以上未修改** 的断点。
          （正在用的不可能 7 天没动过，安全）

        ★ v3.1.5：临时文件改为 `下载目录/.part/<key>.part`（稳定命名，
          重启也能续），所以除了老的 `*.tmp` 还要扫这个子目录。
        """
        try:
            d = Path(self.cfg.download_dir)
            if not d.exists():
                return
            cutoff = time.time() - 7 * 86400
            removed = 0
            freed = 0
            targets = list(d.glob("*.tmp"))
            part_dir = d / ".part"
            if part_dir.is_dir():
                targets += list(part_dir.glob("*"))
            for f in targets:
                try:
                    if not f.is_file():
                        continue
                    st = f.stat()
                    if st.st_mtime < cutoff:
                        freed += st.st_size
                        f.unlink()
                        removed += 1
                except Exception:
                    continue
            if removed:
                self.push_log(
                    "info",
                    f"🧹 已清理 {removed} 个过期断点文件"
                    f"（{freed / 1024 / 1024:.1f} MB，超过 7 天未使用）")
        except Exception:
            pass

    def _check_pending_stop(self):
        """等待下载完成后停止嗅探（v2.2.0）。

        用户点「停止嗅探」时选了【是】→ 设 _pending_stop_after_downloads，
        这里每 800ms 查一次；没有下载任务了就真正停。

        ★ 为什么需要这个：
          下载流量经 mitmproxy（requests 走系统代理），
          停嗅探会断掉下载网络。客户往往"清单抓够了想收工"，
          但这时可能还有视频在下 —— 直接停会把下载全废掉。
        """
        if not getattr(self, "_pending_stop_after_downloads", False):
            return
        if not getattr(self, "_stop_timer_armed", False):
            self._stop_timer_armed = True

        def _tick():
            self._stop_timer_armed = False
            if not getattr(self, "_pending_stop_after_downloads", False):
                return
            busy = [r for r in self.store.items.values()
                    if r.status in ("downloading", "decrypting", "pending")]
            if busy:
                # 还有任务 → 800ms 后再查（不阻塞 UI）
                self.root.after(800, self._check_pending_stop)
                return
            # 队列空了 → 真正停止
            self._pending_stop_after_downloads = False
            self.push_log("ok", "✅ 下载任务已全部结束，正在停止嗅探…")
            try:
                self.btn_engine.config(state="normal", text="■  停止嗅探")
            except Exception:
                pass
            self._start_pending = False
            self.btn_engine.config(state="disabled")
            threading.Thread(target=self._stop_engine_job,
                             daemon=True).start()

        self.root.after(800, _tick)

    def _toggle_engine(self):
        if self.engine.running:
            # ★ v2.2.0：停止嗅探前先检查有没有下载任务（客户实测反馈）
            #
            #   根因：下载器用 requests（trust_env=True）→ **走系统代理**，
            #   也就是所有下载流量都经 mitmproxy 转发。
            #   「停止嗅探」= mitmproxy 退出 + 系统代理恢复，
            #   → 正在进行的下载连接被 RST → 失败。
            #   （旧版还会删掉 .tmp，导致已下载部分全丢，客户体验"下载停了"）
            #
            #   三种处理，按任务状态给不同选项：
            #     有「下载中」 → 问「一起停 / 等它下完再停 / 取消」
            #     只有「排队中」→ 问「取消排队一起停 / 取消」
            #     没有任务   → 直接停
            busy = [r for r in self.store.items.values()
                    if r.status in ("downloading", "decrypting")]
            queued = [r for r in self.store.items.values()
                      if r.status == "pending"]

            if busy:
                n_dl = len(busy)
                n_q = len(queued)
                msg = (f"现在还有 {n_dl} 个视频正在下载"
                       + (f"、{n_q} 个在排队" if n_q else "") + "。\n\n"
                       "停止嗅探会断开下载用的网络通道，"
                       "正在下载的会中断。\n\n"
                       "【是】= 先等它们下完，自动停止嗅探\n"
                       "【否】= 立刻停止（已下载的部分会保留，之后可续传）\n"
                       "【取消】= 不停嗅探")
                ans = mb.askyesnocancel("还有下载任务", msg,
                                                parent=self.root)
                if ans is None:
                    return                       # 取消 → 什么都不做
                if ans:
                    # 是 → 挂起停止，等队列空了再停
                    self._pending_stop_after_downloads = True
                    self.btn_engine.config(state="disabled",
                                           text="等待下载完成后停止…")
                    self.push_log("info",
                                  f"⏳ 将在 {n_dl} 个下载任务完成后自动停止嗅探")
                    self._check_pending_stop()
                    return
                # 否 → 立刻停（.tmp 已由 downloader 保留，可续传）
                self.push_log("warn",
                              "⚠ 立即停止嗅探：正在下载的任务会中断，"
                              "已下载的部分已保留，之后点「重试失败」可续传")

            self.btn_engine.config(state="disabled")
            self._start_pending = False   # 用户主动停止 → 不算启动失败，别弹窗
            threading.Thread(target=self._stop_engine_job, daemon=True).start()
            return
        # ★ v2.1.1：点下去立刻给反馈（原先"点了没反应"，用户以为按钮坏了）
        #   启动流程要等端口监听（最长 30 秒），期间必须有可见状态。
        try:
            self.btn_engine.config(state="disabled", text="启动中…")
            self.push_log("info", "▶ 正在启动嗅探引擎…（首次启动需 3~10 秒，"
                                  "杀毒软件扫描可能更慢）")
            self.root.update_idletasks()
        except Exception:
            pass
        # ★ v3.4.18：启动前先看一眼「微信 4.2 是不是又用 liteapp 渲染视频号了」。
        #   这一步只需读一个 json，毫秒级；命中就在日志里明说该怎么修，
        #   免得客户播了半小时、靠「抓不到」弹窗才发现根因。
        # ★ v3.4.19：现在 4.2 有**两条路**，命中时把两条都说清 ——
        #   ① 自动：注入 LiteApp 运行时（不改微信配置，登录/重启都不用）
        #   ② 兜底：一键把 handleFinder 关掉（回落网页渲染）
        #   只提 ① 会让人以为万事大吉；只提 ② 会让人白白改配置。
        try:
            from . import wx42fix as _w42
            _st42 = {}
            try:
                _st42 = _w42.status()
            except Exception:
                _st42 = {}
            _line = _w42.summary_line()
            if _line:
                self.push_log("warn", _line)
                if _st42.get("liteapp"):
                    self.push_log(
                        "info",
                        "🛰️ 已同时开启 LiteApp 自动钩子：本次嗅探会尝试直接"
                        "抓（不改微信配置）。若日志没有出现「🛰️ LiteApp 钩子"
                        "已就绪」，再用上面的【🔧 微信 4.2 兼容】一键兜底。")
        except Exception:
            pass
        self._start_pending = True    # 标记：这次是用户发起的启动，失败要弹窗
        # 解析端口
        try:
            port = int(self.port_var.get())
            assert 1 <= port <= 65535
        except Exception:
            mb.showerror("端口无效", "请输入 1-65535 的端口号")
            try:
                self.btn_engine.config(state="normal", text="▶  启动嗅探")
            except Exception:
                pass
            return
        auto = bool(self.auto_var.get())
        # ★ v2.1.1：把 CA 状态打进日志，用户/售后一眼看到卡在哪
        try:
            _ca_file = self._ca_file_exists()
            self.push_log("info", f"ℹ CA 状态: {self.ca_state}｜证书文件: "
                                  f"{'已生成' if _ca_file else '未生成'}")
        except Exception:
            _ca_file = False
        # ★ CA 证书检查（2026-10-17 修死循环）
        #
        #   原逻辑：CA 未装 → 弹窗问"要装吗" → 用户点"是" → 拉起向导 + return
        #   → **嗅探没启动** → mitmproxy 不生成 CA → 向导找不到证书文件
        #   → 装不上 → 回来再点启动 → 又是未装 → 死循环。
        #   客户实测就卡在这里（看到空白命令行 + "未安装"）。
        #
        #   新逻辑：**先让嗅探启动**（它会在几秒内生成 CA），再提示去装。
        #   这样证书文件必然存在，向导一定能成功。
        if self.ca_state != "installed":
            if not _ca_file:
                # 证书还没生成 → 必须先启动嗅探
                self.push_log(
                    "info", "ℹ 首次使用：先启动嗅探生成证书，再点【安装/检测】安装")
                try:
                    mb.showinfo(
                        "首次使用：顺序很重要",
                        "第一次使用需要装一个证书，但证书要等嗅探启动后才会生成。\n\n"
                        "所以顺序是：\n"
                        "  1️⃣ 现在点【确定】→ 嗅探会自动启动\n"
                        "  2️⃣ 等 3~5 秒（证书在这时生成）\n"
                        "  3️⃣ 点【安装/检测】→ 按提示点【是】\n"
                        "  4️⃣ 装好后就能正常抓视频了\n\n"
                        "（放心：这一步只是生成本机证书，不影响其它网站。）",
                        parent=self.root)
                except Exception:
                    pass
            else:
                # 证书文件已存在但没装 → 可以现在就装（也可以先启动，都行）
                if mb.askyesno(
                        "CA 证书未安装",
                        "检测到 mitmproxy CA 证书还没安装。\n"
                        "不安装则 HTTPS 流量无法解密，嗅探大概率失败。\n\n"
                        "现在就安装吗？\n"
                        "（点「否」则先启动嗅探，稍后再点【安装/检测】）",
                        parent=self.root):
                    self._launch_cert_wizard()
                    # ★ 注意：这里**不再 return** —— 用户装完回来可以直接用，
                    #   但当前这次点击也让他继续启动，避免"装完还要再点一次"。
        self.btn_engine.config(state="disabled", text="启动中…")
        self.cfg.port, self.cfg.auto_proxy = port, auto
        self.cfg.save()
        threading.Thread(target=self._start_engine_job, args=(port, auto),
                         daemon=True).start()

    def _start_engine_job(self, port, auto):
        ok = self.engine.start(port, auto)
        self.push_event(("engine_state", ok))

    def _stop_engine_job(self):
        self.engine.stop()
        self.push_event(("engine_state", False))

    # ---------------- ★ v2.3.0 授权码吊销校验（方案 B） ----------------
    def _start_revoke_watch(self):
        """启动吊销名单校验：登录时一次 + 每 30 分钟一次。

        ★ 客户要求（2026-10-26）：「作废后要立刻停止」。
          工具本身就要联网（下视频必须联网），所以联网校验不增加门槛。

        兜底策略（不能误伤正版客户）：
          · 网络失败 → 用本地缓存（≤7 天）
          · 无缓存   → 放行
        """
        def _tick():
            try:
                self._check_revocations()
            except Exception:
                pass
            finally:
                try:
                    self.root.after(int(self.REVOKE_INTERVAL * 1000), _tick)
                except Exception:
                    pass

        # 首次稍等 5 秒（避免和启动自检抢资源）
        try:
            self.root.after(5000, _tick)
        except Exception:
            pass

    def _check_revocations(self):
        """（后台线程执行）拉吊销名单，命中则回主线程处理。"""
        import threading
        from . import revocation as rv

        codes = [c for c in (self.cfg.license_codes or {}).values() if c]
        if self.cfg.license_code:
            codes.append(self.cfg.license_code)
        # ★ v3.3.0：遍历改成「所有已知产品线」，别再手写 1/2 ——
        #   漏掉新加的产品就等于「B 站码被作废了但本地还在用」。
        for prod in lic.PRODUCT_LABELS:
            try:
                c = self.cfg.code_of(prod)
                if c:
                    codes.append(c)
            except Exception:
                pass
        codes = list(dict.fromkeys(codes))       # 去重保序
        if not codes:
            return

        self._revoke_checked_at = time.time()

        def _worker():
            try:
                hit, src = rv.fetch_revoked(codes)
            except Exception:
                hit, src = {}, "none"
            self.ui_q.put(("revoke_result", hit, src))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_revoke_result(self, hit: dict, src: str):
        """（主线程）处理吊销校验结果。

        src: net=联网成功 / cache=用缓存 / none=拿不到

        ★★ 客户红线（2026-10-26）：**只有能证明作废时才降档** ★★
          · 本次联网成功且服务器明确列出该码 → 降档
          · 断网但 6 小时内的成功响应里明确列出该码 → 降档
          · 其它一切情况（404/500/HTML/畸形/超时/无缓存/缓存过期）
            → **绝不降档**，也绝不改动现有档位
        """
        if not isinstance(hit, dict):
            hit = {}
        # ★ 双保险：来源不可信时，即使 hit 非空也不降档
        #   （防止上游逻辑变更导致误降——这里再判一次来源）
        if hit and src not in ("net", "cache"):
            self.push_log(
                "warn",
                f"⚠ 收到作废标记但来源不可信（{src}），为保护正版客户不降档")
            return
        if hit:
            # ★ 命中 → 立即降档 + 停下载 + 醒目提示
            codes = list(hit.keys())
            reason = next(iter(hit.values()), "授权码已作废")
            self._revoked_reason = reason
            self._revoked_codes = hit
            self.push_log("error",
                          f"🚫 授权码已被作废：{codes[0][:18]}…（{reason}）")
            self._apply_tier(self._resolve_tier(), reason="授权码已作废")
            self._stop_all_downloads(silent=True)
            try:
                self._refresh_mp_button()
                self._refresh_dy_button()
                self._refresh_bili_button()
                self._refresh_xiaoe_button()
                self._refresh_mini_button()
                self._like_stats_ok = self._has_like_stats()
                self._refresh_like_column()
                self._refresh_watermark()
            except Exception:
                pass
            self._warn_revoked(reason)
            return

        # 没命中：清掉作废标记（可能是「恢复授权」了）
        if self._revoked_reason:
            self._revoked_reason = ""
            self._revoked_codes = {}
            self.push_log("ok", "✅ 授权已恢复正常")
            self._apply_tier(self._resolve_tier(), reason="授权恢复")

    def _warn_revoked(self, reason: str):
        """授权码被作废时的醒目提示（自绘，红色大字）。"""
        win = tk.Toplevel(self.root)
        win.title("授权码已失效")
        win.transient(self.root)
        win.configure(bg="#ffffff")

        bar = tk.Frame(win, bg="#cf222e", height=44)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        Lbl(bar, text="  授权码已失效", bg="#cf222e", fg="#ffffff",
                 font=("Microsoft YaHei UI", 12, "bold"),
                 anchor="w").pack(side="left", fill="both")

        body = tk.Frame(win, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=26, pady=(18, 8))

        Lbl(body, text="⚠ 当前授权码已被作废",
                 bg="#ffffff", fg="#cf222e",
                 font=("Microsoft YaHei UI", 20, "bold"),
                 anchor="w").pack(fill="x")
        Lbl(body, text="下载功能已停止，正在进行的下载也已取消。",
                 bg="#ffffff", fg="#1f2328",
                 font=("Microsoft YaHei UI", 13),
                 wraplength=520, justify="left", anchor="w"
                 ).pack(fill="x", pady=(8, 0))

        tip = tk.Frame(body, bg="#fff8c5", highlightthickness=1,
                       highlightbackground="#d4a72c")
        tip.pack(fill="x", pady=(14, 0))
        Lbl(tip, text=f"原因：{reason}",
                 bg="#fff8c5", fg="#7a5c00",
                 font=("Microsoft YaHei UI", 12, "bold"),
                 anchor="w").pack(fill="x", padx=12, pady=8)

        detail = (
            "已下载的视频文件不受影响，仍在原来的下载目录里。\n\n"
            "如果你认为这是误操作，请把你的授权码发给发布方核实：\n"
            "  点【🔑 授权管理】可以查看当前授权码。\n\n"
            "发布方恢复授权后，重开本软件即可自动恢复（每 30 分钟校验一次）。"
        )
        txt = tk.Text(body, height=6, width=54, wrap="word",
                      bg="#f6f8fa", fg="#1f2328", relief="flat",
                      font=("Microsoft YaHei UI", 10), cursor="arrow")
        txt.insert("1.0", detail)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, pady=(12, 0))

        btns = tk.Frame(win, bg="#ffffff")
        btns.pack(fill="x", padx=26, pady=(10, 16))
        tk.Button(btns, text="我知道了", command=win.destroy,
                  bg="#0969da", fg="#ffffff", relief="flat",
                  font=("Microsoft YaHei UI", 12, "bold"),
                  activebackground="#0b5fca", activeforeground="#ffffff",
                  cursor="hand2", padx=20, pady=8).pack(side="right")

        win.update_idletasks()
        try:
            px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{max(0, px + (pw - w) // 2)}+"
                         f"{max(0, py + (ph - h) // 3)}")
            win.lift()
            win.focus_force()
        except Exception:
            pass

    def _start_capture_watchdog(self):
        """启动「抓不到」看门狗（v2.2.23）。

        ★ 客户痛点：「播放视频号视频发现抓取不到」且**没有任何提示**。
          静默失败最伤人 —— 客户不知道是自己操作错、证书没生效、
          还是软件坏了，只能退款。

        看门狗每 5 秒读一次 addon 的统计，按情况给结论：

        | 现象                               | 结论与提示                     |
        |------------------------------------|--------------------------------|
        | 微信页面有请求 + 抓到 0 个         | ① 微信没重启（装完证书必须重启）|
        |                                    | ② 视频号页面在启动嗅探前就开了  |
        | 微信域名 TLS 失败 > 0              | 证书没生效（重装 / 重启微信）   |
        | 完全没有微信流量                   | 没接管代理 / 没打开视频号       |

        只在嗅探运行中生效；判定一次后进入 3 分钟冷却，避免刷屏。
        """
        self._wd_last_warn = 0.0
        self._wd_started = time.time()
        # ★ v2.8.1（客户反馈 2026-10-30「这个弹窗不要反复弹，弹一个就行」）：
        #   原来用 180 秒冷却 → 3 分钟后又弹，客户被反复打扰。
        #   改成**每个嗅探会话只弹一次**；只有「抓到了视频」才重置，
        #   这样下次真出问题（重新开嗅探）还能提醒一次。
        if not hasattr(self, "_wd_popup_shown"):
            self._wd_popup_shown = False

        def _tick():
            try:
                if not self.engine_running:
                    return
                if time.time() - self._wd_started < 25:
                    return          # 刚启动，给客户 25 秒操作时间
                st = self.addon.sniff_diagnostics()
                hits = st.get("channels_hits", 0)
                page = st.get("channels_page_hits", 0)
                other = st.get("wx_other_hits", 0)
                peek = st.get("injected", 0)
                fail = st.get("tls_fail", 0)
                cap = st.get("captured", 0)
                age = st.get("last_hit_age", -1)

                # ★ 必须先判「抓到没」再判「弹过没」——
                #   v2.8.1 第一版把 `if _wd_popup_shown: return` 放在前面，
                #   抓到视频时直接 return，永远走不到重置分支 →
                #   之后真出问题也不再提醒（测试 P3 抓到的）。
                if cap > 0:
                    self._wd_popup_shown = False
                    return

                if self._wd_popup_shown:
                    return          # ★ 弹过了就不再弹

                if fail > 0:
                    self._wd_popup_shown = True
                    self._wd_last_warn = time.time()
                    self._warn_capture_failed("tls", fail, st)
                # ★ v3.4.9：**先判"没有视频号页面"**，再谈"页面开太早"。
                #   客户 2026-11-15 的日志就是这种：全程只有 mp.weixin.qq.com
                #   埋点和地图定位，channels.weixin.qq.com 一次都没有，
                #   却被告知"视频号在活动、页面开太早"，按提示重开微信三次也没用。
                elif page == 0 and other >= 3 and age >= 0 and age < 180:
                    self._wd_popup_shown = True
                    self._wd_last_warn = time.time()
                    # ★ v3.4.16：先分清「没打开视频号」和「微信 4.2 原生播放」。
                    #   后者是**结构变了**：视频号首页/播放页不再是 webview，
                    #   一个 channels.weixin.qq.com 的 HTML 都不请求，但视频流
                    #   （finder.video.qq.com 的 stodownload 分片）照样走代理。
                    #   这两者动作完全不同：前者去打开窗口，后者去用「转发→链接」。
                    _hosts = [h for h, _c in (st.get("wx_hosts") or [])]
                    _streaming = any("finder.video.qq.com" in h for h in _hosts)
                    self._warn_capture_failed("native" if _streaming else "nopage",
                                              other, st)
                # ★ v3.4.12（用户 2026-11-23：3.4.11 抓不到，v3.4.10 同一台机器能抓）：
                #   视频号**页面有请求**（page>0）但一次 HTML 都没收到 → 页面是
                #   从 webview 本地缓存加载的（有时连条件请求都不发），我们没有
                #   可改写的 HTML，钩子挂不上。表现与"页面开太早"一模一样，
                #   但处置完全不同：不用重启微信（缓存在），要关窗口重开。
                elif (page >= 1 and peek == 0
                        and st.get("bridge_html", 0) == 0
                        and age >= 0 and age < 300):
                    self._wd_popup_shown = True
                    self._wd_last_warn = time.time()
                    self._warn_capture_failed("nocache", page, st)
                elif hits >= 3 and age >= 0 and age < 120:
                    self._wd_popup_shown = True
                    self._wd_last_warn = time.time()
                    self._warn_capture_failed("nohook", page or hits, st)
            except Exception:
                pass
            finally:
                try:
                    self.root.after(5000, _tick)
                except Exception:
                    pass

        try:
            self.root.after(5000, _tick)
        except Exception:
            pass

    def _warn_capture_failed(self, kind: str, n: int, st: dict | None = None):
        """（主线程）抓不到视频时的诊断提示。

        kind:
          "tls"    微信域名 TLS 握手失败 → 证书没生效 / 微信没重启
          "nopage" 只有其它微信流量（公众号/埋点/定位），**没有视频号页面请求**
                   → 客户根本没在 PC 端打开「视频号」窗口（v3.4.9 新增）
          "nohook" 视频号页面确实在活动，但钩子没挂上（页面开太早 / 证书）
        """
        st = st or {}
        _top = st.get("wx_hosts") or []
        _hosts_txt = "、".join(f"{h}({c})" for h, c in _top[:4]) or "无"
        if kind == "tls":
            _log = f"⚠ 诊断：微信域名 TLS 握手失败 {n} 次（kind=tls）"
        elif kind == "nopage":
            _log = (f"⚠ 诊断：只看到微信的其它流量 {n} 次，"
                    f"**没有视频号页面请求**（kind=nopage）｜命中：{_hosts_txt}")
        elif kind == "native":
            _log = (f"⚠ 诊断：视频流在走代理（{n} 次流量）但**没有视频号页面**"
                    f"（kind=native）—— 微信 4.2 把视频号交给 liteapp 本地包渲染："
                    f"页面不走网络、没有 HTML 可注入（可用【一键兼容 4.2】切回"
                    f"网页渲染）｜命中：{_hosts_txt}")
        elif kind == "nocache":
            _log = (f"⚠ 诊断：视频号页面有请求 {n} 次，但**一次页面 HTML 都没收到**"
                    f"（kind=nocache）—— 页面没重新从网络加载：要么来自本地缓存，"
                    f"要么是在【启动嗅探】之前就加载好的（钩子还指向上一轮进程）｜"
                    f"命中：{_hosts_txt}")
        else:
            _log = (f"⚠ 诊断：视频号页面活动 {n} 次但没有抓到视频"
                    f"（kind={kind}）｜命中：{_hosts_txt}")
        self.push_log("warn", _log)

        # ★ v2.8.1：同一个诊断窗只允许存在一个（不管谁调用）
        try:
            old_win = getattr(self, "_capture_fail_win", None)
            if old_win is not None and old_win.winfo_exists():
                old_win.deiconify()
                old_win.lift()
                return
        except Exception:
            pass

        win = tk.Toplevel(self.root)
        self._capture_fail_win = win
        win.title("抓不到视频？")
        win.transient(self.root)
        win.configure(bg="#ffffff")

        bar = tk.Frame(win, bg="#cf222e", height=44)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        _bar_txt = {
            "tls": "  证书没生效：微信流量解不开",
            "nopage": "  没看到视频号页面：可能没打开 PC 端「视频号」",
            "native": "  微信 4.2 把视频号改成 liteapp 渲染：一键切回网页渲染",
            "nocache": "  视频号页面没重新加载：钩子挂不上",
            "nohook": "  视频号页面在活动，但钩子没挂上",
        }.get(kind, "  检测到视频号在活动，但没抓到视频")
        Lbl(bar, text=_bar_txt,
                 bg="#cf222e", fg="#ffffff",
                 font=("Microsoft YaHei UI", 11, "bold"),
                 anchor="w").pack(side="left", fill="both")

        body = tk.Frame(win, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=24, pady=(16, 6))

        if kind == "tls":
            head = "⚠ 证书没生效：微信域名连接失败"
            why = ("系统拒绝了本工具解密微信流量，通常是：\n"
                   "  · 证书装了但**微信没有重启**（最常见）\n"
                   "  · 证书没装进「受信任的根证书颁发机构」\n"
                   "  · 杀毒软件拦截了证书\n\n")
        elif kind == "nopage":
            head = "⚠ 只看到微信的其它流量，没有视频号页面"
            why = ("本工具没收到任何「视频号页面」的请求，说明视频号窗口没打开、"
                   "或者你看的不是 PC 端视频号：\n"
                   "  · **在电脑版微信里点左侧「视频号」，必须弹出单独的窗口**\n"
                   "  · 手机上看视频号抓不到（流量不经过电脑）\n"
                   "  · 公众号文章里的视频不等于视频号视频（那是另一个功能）\n\n")
        elif kind == "native":
            head = "⚠ 微信 4.2 换了视频号的显示方式，工具抓不到"
            why = ("视频是能看出你在播的，但抓不下来 —— 因为 4.2 起视频号\n"
                   "不再用网页方式显示。\n\n"
                   "这不是设置问题，也不是证书问题，不用重装、不用换网络。\n"
                   "下面这个按钮能切回网页方式，切完就能正常下载（已实测）。\n\n")
        elif kind == "nocache":
            head = "⚠ 视频号页面没有重新加载，钩子挂不上"
            why = ("视频号页面确实在活动，但它没有重新从网络加载 —— 我们改不到"
                   "那个已经加载好的页面，钩子自然挂不上：\n"
                   "  · 页面在【启动嗅探】之前就打开过（缓存已在）\n"
                   "  · 上次是用别的端口/上一次运行抓的：页面里的钩子还指向上"
                   "一轮的端口，本次一个字节都收不到\n"
                   "  · 同一窗口里反复刷新，缓存一直命中\n"
                   "  · 只重启微信不够：缓存在磁盘上，重开还是老页面\n\n")
        else:
            head = "⚠ 视频号页面在活动，但抓不到视频"
            why = ("页面已经打开了，但本工具的钩子没挂上，通常是：\n"
                   "  · **视频号页面是在【启动嗅探】之前打开的**（最常见）\n"
                   "  · 装完证书后微信没有重启\n"
                   "  · 当前播放的是直播（直播不支持抓取）\n\n")

        Lbl(body, text=head, bg="#ffffff", fg="#cf222e",
                 font=("Microsoft YaHei UI", 18, "bold"),
                 wraplength=560, justify="left", anchor="w"
                 ).pack(fill="x")

        # ★ v3.4.9：把"本次命中了哪些微信域名"摆在客户眼前 ——
        #   客户截图发客服，一眼能分清「在刷公众号」还是「视频号没走代理」。
        if _top:
            Lbl(body, text=f"本次命中的微信域名：{_hosts_txt}",
                     bg="#ffffff", fg="#6b7280",
                     font=("Microsoft YaHei UI", 9),
                     wraplength=560, justify="left", anchor="w"
                     ).pack(fill="x", pady=(6, 0))

        if kind == "nopage":
            _todo = ("按顺序检查（多数是第 1 步）：\n"
                     "  1. 电脑版微信左侧点「视频号」→ 必须**弹出单独的窗口**，\n"
                     "     在那个窗口里点开视频播放，不是看聊天/公众号\n"
                     "  2. 确认嗅探在「运行中」（顶部按钮显示「■ 停止嗅探」）\n"
                     "  3. 手机上的视频号抓不到：流量不经过电脑\n"
                     "  4. 只想下公众号文章里的视频：请用「📄 公众号视频」那个入口\n\n"
                     "说明：以上都做了还抓不到，请把「本次命中的微信域名」"
                     "连同日志一起发给客服。")
        elif kind == "native":
            _todo = ("点下面【一键兼容 4.2】→ 按提示**完全退出微信再重新登录**\n"
                     "（托盘图标右键 → 退出）→ 重新打开视频号播放，即可正常下载。\n\n"
                     "它会自动做两件事：\n"
                     "  · 把视频号切回网页方式（只改这一项，其余设置不碰）\n"
                     "  · 改之前自动备份，随时能点【还原为微信默认】恢复原样\n\n"
                     "说明：桌面版 4.2 的「转发」菜单里**没有**「复制链接」"
                     "（只有 转发给朋友 / 分享到朋友圈 / 收藏），别再去找它。")
        elif kind == "nocache":
            _todo = ("按顺序做，第 1 步基本就能解决：\n"
                     "  1. 把视频号窗口**整个关掉**（右上角 ×，不是最小化），\n"
                     "     再点微信左侧「视频号」重新打开，然后播放视频\n"
                     "  2. 还不行：点【■ 停止嗅探】→【▶ 启动嗅探】，\n"
                     "     再重新打开视频号窗口（新版会强制页面重新加载）\n"
                     "  3. 仍不行：完全退出微信（托盘右键 → 退出）后重新登录\n\n"
                     "说明：新版会自己把缓存页面改成重新加载，日志里会出现\n"
                     "「🧩 视频号页面命中本地缓存 → 已改为强制重新加载」，\n"
                     "看到这行说明已生效，回到视频号正常播放即可。")
        else:
            _todo = ("按顺序做一遍（1、2 步解决 90% 的情况）：\n"
                     "  1. 完全退出微信（托盘右键 → 退出），重新扫码登录\n"
                     "  2. 把视频号窗口整个关掉，重新打开视频号，再播放视频\n"
                     "  3. 仍不行：点【安装/检测】确认证书状态是「已安装」\n"
                     "  4. 仍不行：看压缩包里的 CA证书手动安装SOP.pdf 手动重装证书\n\n"
                     "说明：直播、以及部分「付费/私密」内容不提供可下载地址。")
        steps = why + _todo
        txt = tk.Text(body, height=9, width=56, wrap="word",
                      bg="#f6f8fa", fg="#1f2328", relief="flat",
                      font=("Microsoft YaHei UI", 10), cursor="arrow")
        txt.insert("1.0", steps)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, pady=(10, 0))

        btns = tk.Frame(win, bg="#ffffff")
        btns.pack(fill="x", padx=24, pady=(8, 14))

        def _kill_wechat():
            # ★ v3.4.18：统一走「先礼貌关闭 → 等 8 秒 → 顽固的才强杀」，
            #   这里原来是直接 taskkill /F（等于拔电源，可能丢用户正在打的草稿）。
            self._wx42_try_kill_wechat(win)
            win.destroy()

        # ★ v3.4.9：kind=nopage 是"视频号窗口压根没开"，重启微信基本没用，
        #   按钮文案别把人往错路上带。
        # ★ v3.4.12：even 更没必要退微信 —— nocache 的页面缓存在磁盘上，
        #   退微信重开还是同一份缓存。这类只留「我知道了」，避免客户白折腾。
        if kind == "native":
            tk.Button(btns, text="🔧 一键兼容 4.2", 
                      command=lambda: (win.destroy(),
                                       self._wx42_apply(parent=None,
                                                        ask_restart=True)),
                      bg="#1f883d", fg="#ffffff", relief="flat",
                      font=("Microsoft YaHei UI", 12, "bold"),
                      activebackground="#1a7f37", activeforeground="#ffffff",
                      cursor="hand2", padx=16, pady=8).pack(side="left",
                                                            padx=(0, 8))
        if kind != "nocache":
            tk.Button(btns,
                      text="重启微信（可选）" if kind == "nopage" else "帮我退出微信",
                      command=_kill_wechat,
                      bg="#cf222e", fg="#ffffff", relief="flat",
                      font=("Microsoft YaHei UI", 12, "bold"),
                      activebackground="#b01a26", activeforeground="#ffffff",
                      cursor="hand2", padx=16, pady=8).pack(side="left")
        tk.Button(btns, text="我知道了", command=win.destroy,
                  bg="#f0f2f4", fg="#1f2328", relief="flat",
                  font=("Microsoft YaHei UI", 11),
                  activebackground="#e2e5e9", cursor="hand2",
                  padx=16, pady=8).pack(side="right")

        win.update_idletasks()
        try:
            px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{max(0, px + (pw - w) // 2)}+"
                         f"{max(0, py + (ph - h) // 3)}")
            win.lift()
            win.focus_force()
        except Exception:
            pass

    # ---------------- 微信 4.2 兼容（liteapp → 网页渲染，v3.4.18） ----------------

    _WX_PROC_NAMES = ("WeChat.exe", "Weixin.exe",
                      "WeChatAppEx.exe", "WeChatAppEx_new.exe")

    def _proc_alive(self, name: str) -> bool:
        """某个进程名是否还在跑。

        ★ 不能加 text=True：中文 Windows 的 tasklist 输出是 GBK，
          按 UTF-8 解码会在读线程里抛 UnicodeDecodeError，静默变 False。
        """
        try:
            r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}"],
                               capture_output=True, timeout=8,
                               creationflags=getattr(
                                   subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:                            # noqa: BLE001
            return False
        out = (r.stdout or b"").decode("gbk", "replace").lower()
        return name.lower() in out

    def _wx42_try_kill_wechat(self, parent=None):
        """退出微信（4.2 兼容改完必须重启才生效）。返回被退出的进程名。

        ★ 先礼貌关闭再强杀（2026-11-24 复查时改）：直接 `taskkill /F` 等于
          拔电源，微信来不及落盘会话/草稿，用户可能丢正在打的消息。所以：
          ① 不带 /F 关（等同点右上角 ×）→ ② 最多等 8 秒 → ③ 还活着的才强制。
        """
        alive = [n for n in self._WX_PROC_NAMES if self._proc_alive(n)]
        if not alive:
            self.push_log("info", "没检测到运行中的微信")
            return []
        was_running = list(alive)

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for nm in alive:                             # ① 礼貌关闭
            try:
                subprocess.run(["taskkill", "/IM", nm],
                               capture_output=True, timeout=20,
                               creationflags=flags)
            except Exception:                        # noqa: BLE001
                pass

        for _ in range(16):                          # ② 最多等 8 秒
            alive = [n for n in alive if self._proc_alive(n)]
            if not alive:
                break
            time.sleep(0.5)

        forced = []
        for nm in alive:                             # ③ 顽固的才强杀
            try:
                if subprocess.run(["taskkill", "/IM", nm, "/F"],
                                  capture_output=True, timeout=20,
                                  creationflags=flags).returncode == 0:
                    forced.append(nm)
            except Exception:                        # noqa: BLE001
                pass

        # 收尾以「现在还在不在」为准（强杀也可能失败，不能凭 returncode 报功）
        done = [n for n in was_running if not self._proc_alive(n)]
        forced = [n for n in forced if n in done]
        if done:
            _txt = "、".join(done)
            self.push_log("ok", f"已退出微信：{_txt}"
                          + (f"（其中 {('、'.join(forced))} 是强制结束的，"
                             "可能有未发送的草稿没保存）" if forced else ""))
        else:
            self.push_log("warn", "微信没能自动退出，请手动在托盘右键 → 退出后重试")
        return done

    def _wx42_apply(self, parent=None, ask_restart=True) -> bool:
        """（主线程）关闭 4.2 的 liteapp 视频号渲染。成功返回 True。"""
        from . import wx42fix
        try:
            st = wx42fix.status()
        except Exception as e:                        # noqa: BLE001
            self.push_log("warn",
                          f"4.2 兼容检查失败：{type(e).__name__}: {e}")
            return False
        if not st["applies"]:
            self.push_log("info", st["note"])
            mb.showinfo("微信 4.2 兼容", st["note"], parent=parent)
            return False
        if not st["needed"]:
            self.push_log("ok", "✅ 视频号已经是网页渲染（handleFinder=false）。"
                                "若仍抓不到，请完全退出微信后重新登录再试。")
            if ask_restart and mb.askyesno(
                    "微信 4.2 兼容",
                    "配置已经是网页渲染了。\n\n"
                    "4.2 只有在**微信启动时**读这个开关，所以改完/确认后都需要"
                    "重启微信。现在帮你退出微信吗？", parent=parent):
                self._wx42_try_kill_wechat(parent)
            return True

        res = wx42fix.apply_fix()
        for err in res["errors"]:
            self.push_log("warn", f"4.2 兼容改写失败：{err}")
        if res["changed"]:
            for p in res["changed"]:
                self.push_log("ok", f"✅ 已切回网页渲染：{p}")
            if res["backups"]:
                self.push_log("info", f"原件已备份（随时可还原）：{res['backups'][0]}")
            self.push_log("info", "⚠ 需要**完全退出微信再重新登录**才生效。")
            if ask_restart:
                if mb.askyesno(
                        "微信 4.2 兼容",
                        "已把视频号切回网页渲染。\n\n"
                        "微信只在启动时读这个开关，现在需要重启微信。\n"
                        "现在帮你退出微信吗？（退出后请手动重新打开并扫码/确认登录）",
                        parent=parent):
                    self._wx42_try_kill_wechat(parent)
            return True
        if res["errors"]:
            mb.showwarning(
                "微信 4.2 兼容",
                "改写失败：\n\n" + "\n".join(res["errors"][:3]) +
                "\n\n如果是「文件被占用」，请先完全退出微信（托盘右键 → 退出）"
                "再试一次。", parent=parent)
            return False
        self.push_log("info", "配置本来就已是 false，无需改动。")
        return True

    def _wx42_revert(self, parent=None) -> bool:
        """（主线程）用备份把微信配置还原成用户原状。"""
        from . import wx42fix
        try:
            res = wx42fix.revert_fix()
        except Exception as e:                        # noqa: BLE001
            self.push_log("warn", f"4.2 还原失败：{type(e).__name__}: {e}")
            return False
        for err in res["errors"]:
            self.push_log("warn", f"4.2 还原失败：{err}")
        if res["reverted"]:
            for p in res["reverted"]:
                self.push_log("ok", f"✅ 已还原为微信默认：{p}")
            self.push_log("info", "重启微信后视频号会回到小程序渲染（本工具也就"
                                  "抓不到了，除非再次点【4.2 兼容】）。")
            return True
        if not res["errors"]:
            self.push_log("info", "没有找到备份，说明当前配置是微信原样，无需还原。")
        return False

    def _open_wx42_dialog(self):
        """「🔧 4.2 兼容」对话框：显示状态 + 一键关闭 / 还原。"""
        from . import wx42fix
        try:
            st = wx42fix.status()
        except Exception as e:                        # noqa: BLE001
            mb.showerror("微信 4.2 兼容",
                                 f"检查失败：{type(e).__name__}: {e}")
            return
        try:
            if getattr(self, "_wx42_win", None) is not None \
                    and self._wx42_win.winfo_exists():
                self._wx42_win.deiconify()
                self._wx42_win.lift()
                return
        except Exception:
            pass

        win = tk.Toplevel(self.root)
        self._wx42_win = win
        win.title("微信 4.2 兼容")
        win.transient(self.root)
        win.configure(bg="#ffffff")

        bar = tk.Frame(win, bg="#1f883d", height=42)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        Lbl(bar, text="  视频号渲染方式（微信 4.2）",
                 bg="#1f883d", fg="#ffffff",
                 font=("Microsoft YaHei UI", 11, "bold"),
                 anchor="w").pack(side="left", fill="both")

        body = tk.Frame(win, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=22, pady=(14, 6))

        # ★ v3.4.21：三态（unsupported / web / liteapp）。
        #   以前只看 liteapp 布尔：旧版微信恰好落在"网页渲染"分支，文案不算错，
        #   但下面两个 4.2 专属按钮照旧摆着，点下去只弹"没找到开关"。
        _mode = st.get("mode") or ("liteapp" if st["liteapp"] else "web")
        if _mode == "unsupported":
            state_txt = ("当前：**不用处理** —— 工具会自动适配你的微信版本，"
                         "直接用就行。")
            _state_fg = "#1f883d"
        elif _mode == "liteapp":
            state_txt = ("当前：**小程序渲染** —— 工具抓不到，"
                         "点下面的按钮切回网页方式。")
            _state_fg = "#cf222e"
        else:
            state_txt = ("当前：**网页方式** —— 可以正常抓取，"
                         "不需要再做什么。")
            _state_fg = "#1f883d"
        # 这里整行就是粗体字体，`**` 只是历史写法；Lbl() 会自动去掉标记。
        Lbl(body, text=state_txt,
                 bg="#ffffff", fg=_state_fg,
                 font=("Microsoft YaHei UI", 12, "bold"),
                 wraplength=560, justify="left", anchor="w").pack(fill="x")

        if st["configs"]:
            _p = st["configs"][0]["path"]
            _more = ""
            if len(st["configs"]) > 1:
                _more = (f"（共 {len(st['configs'])} 处配置需要处理 —— "
                         "多账号登录过 / 微信留着旧版本包目录，会全部一起改）")
            Lbl(body, text=f"配置文件：{_p}{_more}",
                     bg="#ffffff", fg="#6b7280",
                     font=("Microsoft YaHei UI", 8),
                     wraplength=560, justify="left", anchor="w"
                     ).pack(fill="x", pady=(6, 0))
            Lbl(body, text=f"备份：{_p}{wx42fix.BACKUP_SUFFIX}"
                                "（改前自动生成，还原时用）",
                     bg="#ffffff", fg="#6b7280",
                     font=("Microsoft YaHei UI", 8),
                     wraplength=560, justify="left", anchor="w"
                     ).pack(fill="x")

        if _mode == "unsupported":
            info = (
                "这一步你不用做任何事。\n\n"
                "工具已经自动适配了你机器上的微信，正常点「启动嗅探」"
                "→ 打开视频号播放即可。\n\n"
                "如果确实抓不到视频，回到「用户使用说明」文末"
                "【抓不到视频怎么查】，按顺序做一遍即可。"
            )
        elif _mode == "liteapp":
            info = (
                "微信 4.2 换了视频号的显示方式，工具默认抓不到。\n\n"
                "点【关闭小程序渲染】→ 按提示完全退出微信（托盘也要退）\n"
                "→ 重新登录 → 再进视频号播放。改前会自动备份，随时可还原。\n\n"
                "微信升级后可能把这个设置改回去；每次点「启动嗅探」，"
                "本工具都会自动检查，发现被改回会在日志里提示你。"
            )
        else:
            info = (
                "你的微信现在是网页方式，工具可以正常抓取，不需要再改什么。\n\n"
                "【还原为微信默认】只在曾经改过、想把微信恢复原样时才用 —— "
                "还原后工具将抓不到视频。"
            )
        txt = tk.Text(body, height=11, width=62, wrap="word",
                      bg="#f6f8fa", fg="#1f2328", relief="flat",
                      font=("Microsoft YaHei UI", 10), cursor="arrow")
        txt.insert("1.0", info)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, pady=(10, 0))

        btns = tk.Frame(win, bg="#ffffff")
        btns.pack(fill="x", padx=22, pady=(8, 14))

        def _do_apply():
            win.destroy()
            self._wx42_apply(parent=None, ask_restart=True)

        def _do_revert():
            if not mb.askyesno(
                    "还原为微信默认",
                    "还原后视频号会回到小程序渲染，本工具将**抓不到视频**"
                    "（除非以后再次点【4.2 兼容】）。\n\n确定还原吗？",
                    parent=win):
                return
            win.destroy()
            self._wx42_revert(parent=None)

        _has_bak = any(c.get("backup") for c in st["configs"])
        if _mode == "liteapp":
            tk.Button(btns, text="关闭小程序渲染（切回网页，需重启微信）",
                      command=_do_apply,
                      bg="#1f883d", fg="#ffffff", relief="flat",
                      font=("Microsoft YaHei UI", 11, "bold"),
                      activebackground="#1a7f37", activeforeground="#ffffff",
                      cursor="hand2", padx=14, pady=8).pack(side="left")
        if _mode != "unsupported" and _has_bak:
            tk.Button(btns, text="还原为微信默认", command=_do_revert,
                      bg="#f0f2f4", fg="#1f2328", relief="flat",
                      font=("Microsoft YaHei UI", 10),
                      activebackground="#e2e5e9", cursor="hand2",
                      padx=12, pady=8).pack(side="left", padx=(8, 0))
        tk.Button(btns, text="关闭", command=win.destroy,
                  bg="#f0f2f4", fg="#1f2328", relief="flat",
                  font=("Microsoft YaHei UI", 10),
                  activebackground="#e2e5e9", cursor="hand2",
                  padx=12, pady=8).pack(side="right")

        win.update_idletasks()
        try:
            px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{max(0, px + (pw - w) // 2)}+"
                         f"{max(0, py + (ph - h) // 3)}")
            win.lift()
            win.focus_force()
        except Exception:
            pass

    def _purge_wx_cache_async(self):
        """后台清理微信 4.x（xwechat）的网页缓存（v3.4.13）。

        ★ 为什么必须做：微信 4.2 的视频号窗口把页面 HTML/JS 写进
          `%APPDATA%\\Tencent\\xwechat\\radium\\web\\profiles\\webview_*\\Cache`，
          页面一旦缓存，**重开窗口/重启微信都从磁盘取，一个请求都不发**——
          代理看不到 `channels.weixin.qq.com`，bridge 钩子没有地方注入，
          客户看到的就是「有播放、有视频流、页面注入 0 次、捕获 0 个」
          （2026-11-23 实测：155.7MB 缓存最后写入停在 10-30）。

        只清 `Cache` / `Code Cache`（重命名为 .bak-时间戳，可回滚），
        不碰登录态相关目录。清一次之后 v3.4.12 的 `no-store` 会让页面
        不再被缓存 → 以后每次都走网络 → 一次清理即根治。

        没有旧缓存时**一个字都不打**，避免正常用户被噪音打扰。
        """
        def _work():
            try:
                from . import wxwebcache
                stale = [it for it in wxwebcache.scan() if it["stale"]]
                if not stale:
                    return
                mb = sum(it["bytes"] for it in stale) / 1048576
                self.push_log(
                    "info",
                    f"🧹 检测到视频号页面缓存 {mb:.0f}MB 已长时间未更新"
                    "——页面会直接读磁盘、不发网络请求，钩子没地方挂，正在清理…")
                res = wxwebcache.purge(stale)
                if res["purged"]:
                    self.push_log(
                        "ok",
                        f"🧹 已清理 {len(res['purged'])} 个缓存目录"
                        f"（备份保留，可回滚）。视频号窗口会被关闭，"
                        "请重新点开「视频号」播放视频 —— 这次页面会走网络，"
                        "钩子能挂上，之后不会再复发")
                if res["failed"]:
                    self.push_log(
                        "warn",
                        "🧹 缓存没清干净（微信正在占用）："
                        f"{res['failed'][0][1][:60]}。请完全退出微信，"
                        "再点一次「启动嗅探」")
            except Exception as e:                        # noqa: BLE001
                try:
                    self.push_log("dim", f"缓存清理跳过：{type(e).__name__}: {e}")
                except Exception:
                    pass

        try:
            import threading as _th
            _th.Thread(target=_work, name="sphdl-wxcache", daemon=True).start()
        except Exception:
            pass

    def _apply_engine_state(self, running: bool):
        # ★ v2.2.23：嗅探启动 → 开启「抓不到」看门狗
        if running:
            try:
                self.engine_running = True
                # ★ v3.4.9：每轮嗅探开始先清零诊断计数。
                #   不清零的话上一轮抓到过视频号页面 → page_hits 永远 >0，
                #   下一轮客户没打开视频号也会被告知"页面在活动、钩子没挂上"，
                #   与事实相反（客户 2026-11-15 的日志正是这样被误导的）。
                try:
                    self.addon.reset_sniff_stats()
                except Exception:
                    pass
                self._start_capture_watchdog()
                # ★ v3.4.13：清掉微信 4.x 的网页缓存（否则视频号页面从磁盘加载，
                #   一个请求都不发 → 钩子无处可挂 → 客户「有播放但捕获 0 个」）。
                #   后台线程做，绝不阻塞 UI（里面有 taskkill + 文件改名）。
                self._purge_wx_cache_async()
            except Exception:
                pass
        else:
            try:
                self.engine_running = False
            except Exception:
                pass
        self.btn_engine.config(state="normal",
                               text="■  停止嗅探" if running else "▶  启动嗅探")
        self.ent_port.config(state="disabled" if running else "normal")
        self.ca_label  # noqa
        self.eng_label.config(text=f"状态: {'运行中 (127.0.0.1:%d)' % self.engine.port if running else '已停止'}",
                              foreground="#15803d" if running else "#6b7280")
        # ★ v2.1.2：**启动失败必须弹窗**（客户实测"点了没反应"）
        #   以前失败只写日志，用户不看日志区就完全不知道发生了什么。
        #   用 _start_pending 标记"这次是我发起的启动"，只有这种才弹。
        if not running and getattr(self, "_start_pending", False):
            self._start_pending = False
            try:
                mb.showerror(
                    "启动嗅探失败",
                    "嗅探引擎没能启动起来。\n\n"
                    "常见原因和处理办法：\n\n"
                    "① 端口被占用（最常见）\n"
                    "   把端口改成 8898 或 9999 再试\n\n"
                    "② 杀毒软件拦截\n"
                    "   把本程序加入白名单，或临时关闭杀软后重试\n\n"
                    "③ 残留进程\n"
                    "   任务管理器里结束所有「多平台视频下载器」进程再重试\n\n"
                    "④ 首次解压被杀软扫描拖慢\n"
                    "   直接再点一次【启动嗅探】即可\n\n"
                    "如果都不行，请运行压缩包里的「诊断-双击我.bat」，\n"
                    "把弹出的窗口截图发给发布方。",
                    parent=self.root)
            except Exception:
                pass
        elif running:
            self._start_pending = False

    # ---------------- CA 证书 ----------------
    def _check_ca(self):
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-ChildItem Cert:\\CurrentUser\\Root, "
                 "Cert:\\LocalMachine\\Root -ErrorAction SilentlyContinue | "
                 "Where-Object { $_.Subject -like '*mitmproxy*' } | "
                 "Measure-Object).Count"],
                capture_output=True, text=True, timeout=25).stdout.strip()
            n = int(out.splitlines()[-1]) if out else -1
            self.ca_state = "installed" if n > 0 else "missing"
        except Exception:
            self.ca_state = "unknown"
        self.push_event(("ca_state", self.ca_state))

    def _apply_ca_state(self, state):
        self.ca_state = state
        txt, color = {"installed": ("已安装 ✓", "#15803d"),
                      "missing": ("未安装 ⚠", "#dc2626"),
                      "unknown": ("未知 ?", "#d97706"),
                      "checking": ("检测中…", "#d97706")}[state]
        self.ca_label.config(text=txt, foreground=color)
        self._update_status_bar()

    def _ca_file_exists(self) -> bool:
        """mitmproxy 的 CA 证书文件是否已生成。

        ★ 为什么需要先查这个（2026-10-17 客户实测踩坑）：
          mitmproxy 的 CA 是**第一次启动嗅探时**才生成到
          %USERPROFILE%\\.mitmproxy\\ 的。如果用户在启动嗅探前就点
          「安装/检测」，脚本找不到证书文件 → 弹出一个空白/报错的命令行，
          用户完全不知道为什么（只会看到"未安装"）。
          所以在拉起向导前先判断，没生成就直接给出**可操作的指引**。
        """
        try:
            base = Path.home() / ".mitmproxy"
            for nm in ("mitmproxy-ca-cert.pem", "mitmproxy-ca-cert.cer"):
                if (base / nm).exists():
                    return True
        except Exception:
            pass
        # 注意：**不再**回退查 BASE_DIR/ca.pem —— 项目里那个是开发时的样例
        # 文件，会被误判成"已有证书"，导致新用户点启动时不提示、装证书时
        # 又用到不对的文件。只认 mitmproxy 真正生成的路径。
        return False

    def _on_cert_btn(self):
        # 先检查证书文件是否已生成 —— 没有就别拉起必然失败的向导
        if not self._ca_file_exists():
            self.push_log(
                "warn", "⚠ 还没有 CA 证书文件 —— 请先点【▶ 启动嗅探】并等 3~5 秒，"
                        "证书会自动生成，然后回来点【安装/检测】")
            try:
                mb.showinfo(
                    "请先启动嗅探，再装证书",
                    "还没有生成 CA 证书文件。\n\n"
                    "这是正常现象：证书要等软件**第一次启动嗅探**时才会自动生成。\n\n"
                    "请按这个顺序操作：\n"
                    "  1️⃣ 点【▶ 启动嗅探】（就在这个按钮上面）\n"
                    "  2️⃣ 等 3~5 秒（此时会自动生成证书）\n"
                    "  3️⃣ 再回来点【安装/检测】\n\n"
                    "本机证书目录：\n"
                    f"{Path.home() / '.mitmproxy'}",
                    parent=self.root)
            except Exception:
                pass
            return                       # ★ 不拉导向导
        threading.Thread(target=self._check_ca, daemon=True).start()
        self._launch_cert_wizard()

    def _confirm_cert_install(self) -> bool:
        """安装证书前的确认框（自绘，不用 messagebox）。

        ★ 客户反馈（2026-10-25）：
          「『稍等 1~2 秒，Windows 会弹出安全警告，请点【是】』
            要显眼颜色，加粗，放大，不然大部分用户根本不看提示」

        messagebox 改不了字体/颜色，所以这里自绘一个：
          · 关键提示：红色 / 加粗 / 20pt / 独占一行
          · 辅助说明：灰色 / 11pt
          · 按钮也放大，避免误点
        """
        win = tk.Toplevel(self.root)
        win.title("安装证书")
        win.transient(self.root)
        win.resizable(False, False)
        win.configure(bg="#ffffff")

        result = {"ok": False}

        # ── 顶部标题条（蓝色，明确这是软件自己的提示）
        bar = tk.Frame(win, bg="#0969da", height=44)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        Lbl(bar, text="  安装证书", bg="#0969da", fg="#ffffff",
                 font=("Microsoft YaHei UI", 12, "bold"),
                 anchor="w").pack(side="left", fill="both")

        body = tk.Frame(win, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=26, pady=(20, 8))

        # ① 最关键的一句：红色 + 加粗 + 大字号 + 独占
        Lbl(body,
                 text="⚠ 稍等 1~2 秒",
                 bg="#ffffff", fg="#cf222e",
                 font=("Microsoft YaHei UI", 20, "bold"),
                 anchor="w").pack(fill="x")
        Lbl(body,
                 text="Windows 会弹出「安全警告」，请点【是】",
                 bg="#ffffff", fg="#cf222e",
                 font=("Microsoft YaHei UI", 17, "bold"),
                 wraplength=520, justify="left", anchor="w"
                 ).pack(fill="x", pady=(6, 0))

        # ② 强调条（黄底，把"点是"再钉一次）
        tip = tk.Frame(body, bg="#fff8c5", highlightthickness=1,
                       highlightbackground="#d4a72c")
        tip.pack(fill="x", pady=(14, 0))
        Lbl(tip, text="必须点【是】，点【否】就装不上",
                 bg="#fff8c5", fg="#7a5c00",
                 font=("Microsoft YaHei UI", 13, "bold"),
                 anchor="w").pack(fill="x", padx=12, pady=8)

        # ③ 辅助说明（灰色小字，解释来源，减少恐慌）
        Lbl(body,
                 text="这个警告是 Windows 系统弹出的，不是命令行窗口；"
                      "装完不会再出现。",
                 bg="#ffffff", fg="#6b7280",
                 font=("Microsoft YaHei UI", 10),
                 wraplength=520, justify="left", anchor="w"
                 ).pack(fill="x", pady=(14, 0))

        # ── 按钮区
        btns = tk.Frame(win, bg="#ffffff")
        btns.pack(fill="x", padx=26, pady=(14, 18))

        def _ok():
            result["ok"] = True
            win.destroy()

        def _cancel():
            result["ok"] = False
            win.destroy()

        ok_btn = tk.Button(btns, text="好的，开始安装", command=_ok,
                           bg="#0969da", fg="#ffffff", relief="flat",
                           font=("Microsoft YaHei UI", 12, "bold"),
                           activebackground="#0b5fca",
                           activeforeground="#ffffff",
                           cursor="hand2", padx=18, pady=8)
        ok_btn.pack(side="right")
        tk.Button(btns, text="取消", command=_cancel,
                  bg="#f0f2f4", fg="#1f2328", relief="flat",
                  font=("Microsoft YaHei UI", 11),
                  activebackground="#e2e5e9", cursor="hand2",
                  padx=16, pady=8).pack(side="right", padx=(0, 10))

        win.bind("<Return>", lambda e: _ok())
        win.bind("<Escape>", lambda e: _cancel())
        win.update_idletasks()
        # 居中到主窗口
        try:
            px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{max(0, px + (pw - w) // 2)}+"
                         f"{max(0, py + (ph - h) // 3)}")
        except Exception:
            pass
        # 置顶并阻塞（客户必须先处理这个框，避免被主窗口挡住忽略）
        try:
            win.grab_set()
            win.lift()
            win.focus_force()
        except Exception:
            pass
        ok_btn.focus_set()
        self.root.wait_window(win)
        return result["ok"]

    def _launch_cert_wizard(self):
        """装证书：零命令行窗口 + 引导客户点 Windows 的【安全警告】【是】。

        ★ 三次踩坑的最终结论（2026-10-25）：

        ① 用 .bat 向导 → 客户看到「命令窗口闪退」（LF 换行，0.03s 退出）
           3 个客户报障，2 个退款。

        ② 改成 `certutil -addstore -user Root`（CREATE_NO_WINDOW）→
           **实测返回 0x800704B7「操作已被用户取消」**，耗时 8 秒。
           因为写根证书库必须经过 Windows 的安全确认框，
           无窗口模式下框弹不出来 → 系统自动取消。

        ③ 再改 .NET X509Store → 同样卡住（等确认框，45 秒超时）。

        ★ 实测确认：那个确认框**确实会出现在桌面**
          （0.5 秒内，类名 #32770，标题「安全警告」）。
          它不是命令行窗口，客户点【是】是正常操作系统流程。

        所以最终方案：
          · 先用自己的对话框告诉客户「接下来会弹安全警告，请点【是】」
          · 后台进程写 Root（**不显示任何命令行窗口**）
          · 主动把「安全警告」框调到最前，避免被挡住显得没反应
          · 写入生效立即返回，成功后弹「安装成功」
          · 失败给真实原因 + 手动步骤（证书路径已复制到剪贴板）
        """
        from . import ca_install

        ca = ca_install.find_ca_file()
        if ca is None:
            self.push_log("warn", "还没生成证书文件，先启动嗅探")
            mb.showinfo(
                "先启动一次嗅探",
                "证书还没生成。\n\n"
                "证书会在第一次【启动嗅探】时自动生成，请：\n"
                "  1. 点【启动嗅探】\n"
                "  2. 等 3~5 秒\n"
                "  3. 再回来点【安装/检测】\n\n"
                f"如果已经启动过还是没有，请把这个文件夹截图发给发布方：\n"
                f"{Path.home() / '.mitmproxy'}",
                parent=self.root)
            return

        # 已经装好 → 直接提示，不必打扰
        try:
            if ca_install.is_installed():
                self.push_log("ok", "证书已安装，无需重复操作")
                mb.showinfo(
                    "证书已安装",
                    "检测到证书已经装好了，可以直接点【启动嗅探】使用。",
                    parent=self.root)
                threading.Thread(target=self._check_ca, daemon=True).start()
                return
        except Exception:
            pass

        # 安装前预告：自绘大字号红色提示（messagebox 改不了样式）
        if not self._confirm_cert_install():
            return

        # 后台安装（UI 不卡），结果用事件队列回主线程
        self.push_log("info", "正在安装证书…如果弹出「安全警告」请点【是】")

        def _worker():
            try:
                ok, msg, saw = ca_install.install_interactive(timeout=90)
            except Exception as e:               # noqa: BLE001
                ok, msg, saw = False, f"{type(e).__name__}: {e}", False
            self.ui_q.put(("ca_install_result", ok, msg, saw))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_ca_install_result(self, ok, msg, saw_dialog):
        """（主线程）处理证书安装结果。成功/失败都用自绘大字提示。"""
        if ok:
            self.push_log("ok", f"✅ {msg}")
            try:
                threading.Thread(target=self._check_ca, daemon=True).start()
            except Exception:
                pass
            self._ca_success_dialog()
            return

        self.push_log("error", f"证书安装失败：{msg}")
        ca = ""
        try:
            from . import ca_install
            f = ca_install.find_ca_file()
            ca = str(f) if f else ""
        except Exception:
            pass
        if ca:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(ca)
            except Exception:
                pass
        extra = (
            "手动安装（不需要任何命令行）：\n"
            "1. 按 Win+R，输入 certmgr.msc 回车\n"
            "2. 左侧展开「受信任的根证书颁发机构」→ 点「证书」\n"
            "3. 右侧空白处右键 → 所有任务 → 导入\n"
            "4. 选择这个文件（已复制到剪贴板，可直接 Ctrl+V）：\n"
            f"   {ca}\n"
            "5. 一路「下一步」，遇到安全警告点【是】\n"
            "6. 回来点【安装/检测】确认\n\n"
            "详细图文步骤见压缩包里的：CA证书手动安装SOP.pdf"
        )
        self._toast_dialog(
            "证书没装上", "⚠ 证书没装上",
            f"{msg}\n\n" + extra,
            headline_color="#cf222e", bar_color="#cf222e",
            sub_color="#6b7280")

    def _ca_success_dialog(self):
        """证书安装成功后：必须让客户看到「退出微信重新登录」。

        ★ 客户实测反馈（2026-10-25）：
          「刚才安装成功后，我播放视频号视频发现抓取不到。
            在证书安装成功后，你要提示用户退出微信，重新登录。」

        原因：微信在**进程启动时**读取系统的证书信任链。
        证书装好后，已在运行的微信进程不会重新读取 →
        视频号请求仍走原来的不信任路径 → 抓不到任何东西。
        必须**完全退出微信**（含托盘图标）再重新登录。

        messagebox 的字号淹没重点，所以自绘：绿色成功 + 红色大字重启要求。
        """
        win = tk.Toplevel(self.root)
        win.title("证书安装成功")
        win.transient(self.root)
        win.configure(bg="#ffffff")

        bar = tk.Frame(win, bg="#1a7f37", height=44)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        Lbl(bar, text="  证书安装成功", bg="#1a7f37", fg="#ffffff",
                 font=("Microsoft YaHei UI", 12, "bold"),
                 anchor="w").pack(side="left", fill="both")

        body = tk.Frame(win, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=26, pady=(18, 8))

        Lbl(body, text="✅ 第 1 步完成：证书已装好",
                 bg="#ffffff", fg="#1a7f37",
                 font=("Microsoft YaHei UI", 17, "bold"),
                 anchor="w").pack(fill="x")

        # ★ 最关键的动作，红色大字
        tk.Frame(body, bg="#e5e7eb", height=1).pack(fill="x", pady=(14, 0))
        Lbl(body, text="⚠ 还必须做第 2 步",
                 bg="#ffffff", fg="#cf222e",
                 font=("Microsoft YaHei UI", 19, "bold"),
                 anchor="w").pack(fill="x", pady=(14, 0))
        Lbl(body, text="完全退出微信，再重新登录",
                 bg="#ffffff", fg="#cf222e",
                 font=("Microsoft YaHei UI", 22, "bold"),
                 anchor="w").pack(fill="x", pady=(4, 0))

        tip = tk.Frame(body, bg="#fff8c5", highlightthickness=1,
                       highlightbackground="#d4a72c")
        tip.pack(fill="x", pady=(12, 0))
        Lbl(tip,
                 text="不做这一步，播放视频号仍然抓不到！",
                 bg="#fff8c5", fg="#7a5c00",
                 font=("Microsoft YaHei UI", 13, "bold"),
                 anchor="w").pack(fill="x", padx=12, pady=8)

        steps = (
            "怎么完全退出微信：\n"
            "  1. 在屏幕右下角任务栏托盘找到微信图标\n"
            "  2. 右键 → 退出（只关窗口不够，必须从托盘退出）\n"
            "  3. 确认任务管理器里没有 WeChat.exe / Weixin.exe\n"
            "  4. 重新打开微信并扫码登录\n"
            "  5. 回到本软件点【启动嗅探】\n"
            "  6. 打开视频号播放视频\n\n"
            "为什么必须这样：\n"
            "  微信在启动时才读取系统的证书信任，已在运行的微信\n"
            "  进程不会重新读取，所以装完证书必须重启微信才生效。"
        )
        txt = tk.Text(body, height=9, width=58, wrap="word",
                      bg="#f6f8fa", fg="#1f2328", relief="flat",
                      font=("Microsoft YaHei UI", 10), cursor="arrow")
        txt.insert("1.0", steps)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, pady=(12, 0))

        btns = tk.Frame(win, bg="#ffffff")
        btns.pack(fill="x", padx=26, pady=(10, 16))

        def _kill_wechat():
            """帮客户一键结束微信进程（客户点了才做，不自动）。"""
            names = ("WeChat.exe", "Weixin.exe", "WeChatAppEx.exe",
                     "WeChatAppEx_new.exe")
            done, failed = [], []
            for nm in names:
                try:
                    r = subprocess.run(["taskkill", "/IM", nm, "/F"],
                                       capture_output=True, timeout=20,
                                       creationflags=getattr(
                                           subprocess, "CREATE_NO_WINDOW", 0))
                    if r.returncode == 0:
                        done.append(nm)
                except Exception:
                    failed.append(nm)
            if done:
                self.push_log("ok", f"已退出微信进程：{', '.join(done)}")
                mb.showinfo(
                    "微信已退出",
                    "微信进程已全部结束。\n\n"
                    "请重新打开微信 → 扫码登录 → 回到本软件点【启动嗅探】。",
                    parent=win)
            else:
                mb.showinfo(
                    "没找到微信进程",
                    "当前没有检测到运行中的微信，直接重新打开微信登录即可。",
                    parent=win)

        tk.Button(btns, text="帮我退出微信", command=_kill_wechat,
                  bg="#cf222e", fg="#ffffff", relief="flat",
                  font=("Microsoft YaHei UI", 12, "bold"),
                  activebackground="#b01a26", activeforeground="#ffffff",
                  cursor="hand2", padx=18, pady=9).pack(side="left")
        tk.Button(btns, text="我自己去退出", command=win.destroy,
                  bg="#f0f2f4", fg="#1f2328", relief="flat",
                  font=("Microsoft YaHei UI", 11),
                  activebackground="#e2e5e9", cursor="hand2",
                  padx=16, pady=9).pack(side="right")

        win.update_idletasks()
        try:
            px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{max(0, px + (pw - w) // 2)}+"
                         f"{max(0, py + (ph - h) // 3)}")
            win.grab_set()
            win.lift()
            win.focus_force()
        except Exception:
            pass
        return win

    def _toast_dialog(self, title, headline, detail,
                      headline_color="#cf222e", bar_color="#0969da",
                      sub_color="#1f2328", ok_text="知道了"):
        """自绘结果提示框（大字标题 + 明细 + 大按钮）。

        ★ 为什么不用 messagebox：客户明确反馈「大部分用户根本不看提示」，
          messagebox 的正文是同字号灰字，关键信息淹没在段落里。
        """
        win = tk.Toplevel(self.root)
        win.title(title)
        win.transient(self.root)
        win.configure(bg="#ffffff")

        bar = tk.Frame(win, bg=bar_color, height=42)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        Lbl(bar, text=f"  {title}", bg=bar_color, fg="#ffffff",
                 font=("Microsoft YaHei UI", 11, "bold"),
                 anchor="w").pack(side="left", fill="both")

        body = tk.Frame(win, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=24, pady=(18, 6))

        Lbl(body, text=headline, bg="#ffffff", fg=headline_color,
                 font=("Microsoft YaHei UI", 19, "bold"),
                 wraplength=560, justify="left", anchor="w"
                 ).pack(fill="x")

        txt = tk.Text(body, height=11, width=62, wrap="word",
                      bg="#ffffff", fg=sub_color, relief="flat",
                      font=("Microsoft YaHei UI", 10), cursor="arrow")
        txt.insert("1.0", detail)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, pady=(10, 0))

        btns = tk.Frame(win, bg="#ffffff")
        btns.pack(fill="x", padx=24, pady=(8, 16))
        tk.Button(btns, text=ok_text, command=win.destroy,
                  bg="#0969da", fg="#ffffff", relief="flat",
                  font=("Microsoft YaHei UI", 12, "bold"),
                  activebackground="#0b5fca", activeforeground="#ffffff",
                  cursor="hand2", padx=22, pady=8).pack(side="right")

        win.bind("<Return>", lambda e: win.destroy())
        win.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        try:
            px, py = self.root.winfo_rootx(), self.root.winfo_rooty()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
            w, h = win.winfo_width(), win.winfo_height()
            win.geometry(f"+{max(0, px + (pw - w) // 2)}+"
                         f"{max(0, py + (ph - h) // 3)}")
            win.grab_set()
            win.lift()
            win.focus_force()
        except Exception:
            pass
        return win
    def _choose_dir(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get() or str(BASE_DIR),
                                    title="选择下载目录")
        if not d:
            return
        d = str(Path(d))
        self.dir_var.set(d)
        self.cfg.download_dir = d
        self.cfg.save()
        try:
            self.pipeline.download_dir = Path(d)
            Path(d).mkdir(parents=True, exist_ok=True)
            self.push_log("ok", f"下载目录已改为: {d}")
        except Exception as e:
            self.push_log("error", f"设置下载目录失败: {e}")

    # ────────────────── 点赞增强包（v2.6.0 增值功能）──────────────────
    def _all_license_codes(self) -> list:
        """取出所有已激活的授权码（去重、大写）。

        ★ 存储格式很关键（2026-10-27 踩坑）：
          config.license_codes 实际是 **dict**，键=产品线，值=码：
            {"1": "SPHDL-...", "2": "SPHDL-..."}
          我第一版按 list 遍历 → 一个都取不到 → 已授权的客户仍显示未授权。
          这里同时兼容 dict / list / 单字符串三种形态。
        """
        out = []

        def _add(v):
            if not v:
                return
            sv = str(v).strip().upper()
            if sv.startswith("SPHDL") and sv not in out:
                out.append(sv)

        try:
            raw = getattr(self.cfg, "license_codes", None)
            if isinstance(raw, dict):
                for v in raw.values():
                    _add(v)
            elif isinstance(raw, (list, tuple)):
                for it in raw:
                    if isinstance(it, dict):
                        _add(it.get("code"))
                    else:
                        _add(it)
            else:
                _add(raw)
            # 兼容旧单码字段
            _add(getattr(self.cfg, "license_code", ""))
        except Exception:
            pass
        return out

    def _has_like_stats(self) -> bool:
        """是否已购买「点赞增强包」（能力位 CAP_LIKE_STATS）。

        ★ 叠加语义（客户选定方案 A）：
          客户可以同时激活「视频号码」+「点赞增强码」，
          所以必须**遍历所有已激活的码**，任一含该能力位即为 True。
        """
        try:
            for c in self._all_license_codes():
                info = lic.verify_code(c)
                if info and lic.has_capability(info, lic.CAP_LIKE_STATS):
                    return True
        except Exception:
            return False
        return False

    def _refresh_like_column(self):
        """按授权刷新「👍 点赞」列表头（未授权显示 🔒 并降低视觉重量）。"""
        try:
            has = self._has_like_stats()
            txt = "👍 点赞" if has else "👍 点赞 🔒"
            col = "like"
            if col in self.tree["columns"]:
                self.tree.heading(col, text=txt)
                self._head_text[col] = txt
        except Exception:
            pass

    def _on_like_header_denied(self):
        """点「点赞 🔒」表头 → 购买引导（v2.6.0）。"""
        if mb.askyesno(
                "点赞数据（未授权）",
                "「点赞数据展示 + 按点赞排序」是**增值功能**，需要单独的\n"
                "「点赞增强包」授权码（与视频号基础授权叠加使用，不冲突）。\n\n"
                "作用：\n"
                "  · 列表显示每条视频的点赞 / 转发 / 推荐数\n"
                "  · 点「👍 点赞」表头即可按点赞数排序\n"
                "  · 用途：一眼挑出高赞视频优先下载，判断选题价值\n\n"
                "说明：视频抓取与下载**不受影响**，只是看不到点赞数字。\n\n"
                "如需使用，**请联系发布方购买「点赞增强包」授权码**，\n"
                "拿到后在「🔑 授权管理」粘贴激活即可（立即生效，可与原码共存）。\n\n"
                "要去「🔑 授权管理」查看当前授权吗？"):
            self._on_license_input()

    def _refresh_dy_button(self) -> bool:
        """刷新「🎵 抖音批量下载」按钮外观，返回是否有授权。

        ★ v2.6.0（客户要求）：「把抖音跟公众号一样做成单独授权，
          并提示用户联系购买抖音授权」

        授权了 → 正常样式；未授权 → 显示 🔒 但**仍可点**
        （点了给购买引导，比禁用更利于成交 —— 与公众号按钮一致）。
        """
        if getattr(self, "btn_dy", None) is None:
            return False
        try:
            has_dy = lic.is_douyin_product(
                self._license_info(lic.PRODUCT_DOUYIN))
        except Exception:
            has_dy = False
        # 被作废的码不给用（与视频号/公众号一致）
        if getattr(self, "_revoked_reason", ""):
            has_dy = False
        try:
            self.btn_dy.config(
                text="🎵 抖音批量下载" if has_dy else "🎵 抖音批量下载 🔒",
                style="Dy.TButton" if has_dy else "DyLocked.TButton",
                state="normal")
        except Exception:
            pass
        return has_dy

    # ────────── B 站下载（v3.2.0 / 授权改独立 v3.3.0）──────────
    def _refresh_bili_button(self) -> bool:
        """刷新「🎬 B 站下载」按钮外观，返回是否可用。

        ★ v3.3.0 授权口径：**独立产品线（PRODUCT_BILIBILI=4），单独发码**。
          客户原话：「视频号授权，B 站授权单独卖」。
          v3.2.0 曾是「随视频号授权免费开通」，已按客户要求收回；
          能直接收回的前提是**那版没发给过客户**（客户确认）。

        未授权 → 显示 🔒 但**仍可点**（点了给购买引导，比禁用更利于成交
        —— 与抖音/公众号按钮一致）。
        """
        if getattr(self, "btn_bili", None) is None:
            return False
        try:
            has_bili = lic.is_bilibili_product(
                self._license_info(lic.PRODUCT_BILIBILI))
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"B 站按钮授权判定失败（按未授权显示）：{e}")
            has_bili = False
        # 被作废的码不给用（与视频号/公众号一致）
        if getattr(self, "_revoked_reason", ""):
            has_bili = False
        try:
            self.btn_bili.config(
                text="🎬 B 站下载" if has_bili else "🎬 B 站下载 🔒",
                style="Bili.TButton" if has_bili else "BiliLocked.TButton",
                state="normal")
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"B 站按钮外观刷新失败：{e}")
        return has_bili

    def _on_bilibili(self):
        """「🎬 B 站下载」入口。未授权给购买引导，已授权开窗口（单例复用）。"""
        if not self._refresh_bili_button():
            if mb.askyesno(
                    "B 站下载（未授权）",
                    "「B 站视频下载」是**独立产品**，需要专用授权码\n"
                    "（视频号授权码不含 B 站，B 站码也不能抓视频号）。\n\n"
                    "特点：\n"
                    "  · 不需要安装证书（B 站接口直连，不走代理）\n"
                    "  · 单条链接 + 多P 合集，按分P 勾选下载\n"
                    "  · 断点续传，关掉工具下次接着下\n"
                    "  · 免登录最高 720P\n\n"
                    "如需使用，**请联系发布方购买「B 站视频下载」授权码**，\n"
                    "拿到后在「🔑 授权管理」粘贴激活即可（立即生效，"
                    "可与其它授权码共存）。\n\n"
                    "要去「🔑 授权管理」查看/输入授权码吗？",
                    parent=self.root):
                self._on_license_input()
            return
        try:
            w = getattr(self, "_bili_win", None)
            if w is not None and w.win.winfo_exists():
                w.show()
                return
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"B 站窗口复用检查失败（将新开一个）：{e}")
        try:
            from .bilibili_ui import BilibiliWindow
            self._bili_win = BilibiliWindow(self)
        except Exception as e:                      # noqa: BLE001
            self.push_log("error", f"打开 B 站窗口失败：{e}")
            mb.showerror(
                "打开失败",
                f"B 站下载窗口启动失败：\n{e}\n\n请把这段报错发给发布方。",
                parent=self.root)

    # ────────── 小鹅通课程下载（v3.4.0）──────────
    def _refresh_xiaoe_button(self) -> bool:
        """刷新「🎓 小鹅通课程」按钮外观，返回是否可用。

        ★ v3.4.0 授权口径：**独立产品线（PRODUCT_XIAOE=5），单独发码**。
          客户原话：「每个平台都做成单独售卖的授权」。
          视频号码不含小鹅通，小鹅通码也不能抓视频号。

        未授权 → 显示 🔒 但**仍可点**（点了给购买引导，比禁用更利于成交
        —— 与抖音/公众号/B 站按钮一致）。
        """
        if getattr(self, "btn_xiaoe", None) is None:
            return False
        try:
            has_x = lic.is_xiaoe_product(self._license_info(lic.PRODUCT_XIAOE))
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"小鹅通按钮授权判定失败（按未授权显示）：{e}")
            has_x = False
        # 被作废的码不给用（与视频号/公众号一致）
        if getattr(self, "_revoked_reason", ""):
            has_x = False
        try:
            self.btn_xiaoe.config(
                text="🎓 小鹅通课程" if has_x else "🎓 小鹅通课程 🔒",
                style="Xiaoe.TButton" if has_x else "XiaoeLocked.TButton",
                state="normal")
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"小鹅通按钮外观刷新失败：{e}")
        return has_x

    # ────────── 小程序短剧（绿泡泡）独立授权（v3.4.6）──────────
    def _has_miniapp(self) -> bool:
        """是否已购买「小程序短剧（绿泡泡）」授权。"""
        try:
            ok = lic.is_miniapp_product(self._license_info(lic.PRODUCT_MINIAPP))
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"小程序短剧授权判定失败（按未授权处理）：{e}")
            ok = False
        if getattr(self, "_revoked_reason", ""):
            ok = False
        return ok

    def _refresh_mini_button(self) -> bool:
        """刷新「🧩 绿泡泡短剧」按钮，并把授权结果同步给 addon 落盘闸门。

        ★ 关键：`addon.allow_miniapp` 必须**跟着授权实时变** —— 客户在
          「🔑 授权管理」里粘贴码后，不用重启就能立刻开始落盘。
        """
        has_mini = self._has_miniapp()
        try:
            if getattr(self, "addon", None) is not None:
                self.addon.allow_miniapp = has_mini
        except Exception:
            pass
        if getattr(self, "btn_mini", None) is None:
            return has_mini
        try:
            self.btn_mini.config(
                text="🧩 绿泡泡短剧" if has_mini else "🧩 绿泡泡短剧 🔒",
                style="Mini.TButton" if has_mini else "MiniLocked.TButton",
                state="normal")
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"小程序短剧按钮外观刷新失败：{e}")
        return has_mini

    def _on_miniapp(self):
        """「🧩 绿泡泡短剧」入口：未授权给购买引导；已授权给用法 + 打开目录。"""
        if not self._refresh_mini_button():
            if mb.askyesno(
                    "小程序短剧（绿泡泡）未授权",
                    "「小程序短剧」是**独立产品**，需要专用授权码\n"
                    "（视频号授权码不含它，它也不能抓视频号）。\n\n"
                    "它能做什么：\n"
                    "  · 在微信里打开小程序播放短剧 → 播到哪存到哪\n"
                    "  · 一集播完自动跳下一集，挂着就连续抓\n"
                    "  · 文件存到 <下载目录>\\小程序短剧\\第NN集_xxxx.mp4\n\n"
                    "⚠ 做不到一键下整季：小程序只有播放时才产生地址，"
                    "这是对方的技术限制。\n\n"
                    "如需使用，**请联系发布方购买「小程序短剧」授权码**，\n"
                    "拿到后在「🔑 授权管理」粘贴激活即可（立即生效）。\n\n"
                    "要去「🔑 授权管理」查看/输入授权码吗？",
                    parent=self.root):
                self._on_license_input()
            return
        try:
            from pathlib import Path as _P
            base = _P(getattr(self.cfg, "download_dir", "") or ".") / "小程序短剧"
            base.mkdir(parents=True, exist_ok=True)
            if mb.askyesno(
                    "小程序短剧（绿泡泡）已授权",
                    "已授权 ✅\n\n"
                    "用法：点「▶ 开启嗅探」→ 在微信里打开小程序 → 播放短剧。\n"
                    "播放器的视频流会**边播边存**，一集播完自动跳下一集。\n\n"
                    f"保存位置：\n{base}\n\n"
                    "要现在打开这个文件夹吗？",
                    parent=self.root):
                # ★ 不能用 self._open_folder()：它无参、且以"选中行"为准；
                #   这里要开的是固定的小程序短剧目录。
                import os as _os
                _os.startfile(str(base))  # noqa: S606
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"小程序短剧入口异常（不影响其它功能）：{e}")

    def _on_xiaoe(self):
        """「🎓 小鹅通课程」入口。未授权给购买引导，已授权开窗口（单例复用）。"""
        if not self._refresh_xiaoe_button():
            if mb.askyesno(
                    "小鹅通课程下载（未授权）",
                    "「小鹅通课程下载」是**独立产品**，需要专用授权码\n"
                    "（视频号授权码不含小鹅通，小鹅通码也不能抓视频号）。\n\n"
                    "特点：\n"
                    "  · 免费/公开课不用登录，粘贴链接就能下\n"
                    "  · 付费课填一次网页版 Cookie（不用装证书、不用抓包）\n"
                    "  · 多节课程批量下载，8 路并发\n"
                    "  · 分片级断点续传，自动解密并转成 MP4\n\n"
                    "如需使用，**请联系发布方购买「小鹅通课程下载」授权码**，\n"
                    "拿到后在「🔑 授权管理」粘贴激活即可（立即生效，"
                    "可与其它授权码共存）。\n\n"
                    "要去「🔑 授权管理」查看/输入授权码吗？",
                    parent=self.root):
                self._on_license_input()
            return
        try:
            w = getattr(self, "_xiaoe_win", None)
            if w is not None and w.win.winfo_exists():
                w.show()
                return
        except Exception as e:                      # noqa: BLE001
            logger.warn(f"小鹅通窗口复用检查失败（将新开一个）：{e}")
        try:
            from .xiaoe_ui import XiaeoWindow
            self._xiaoe_win = XiaeoWindow(self)
        except Exception as e:                      # noqa: BLE001
            self.push_log("error", f"打开小鹅通窗口失败：{e}")
            mb.showerror(
                "打开失败",
                f"小鹅通课程下载窗口启动失败：\n{e}\n\n请把这段报错发给发布方。",
                parent=self.root)

    # ────────── 小程序短剧入清单（v2.7.8）──────────
    def _add_miniapp_record(self, ep: str, path: str, size: int):
        """把已落盘的小程序短剧加入清单（状态已完成，可直接双击打开）。"""
        from pathlib import Path as _P
        try:
            rid = f"mini_{ep[:16]}"
            if rid in self.store.items:
                return
            rec = Record(
                id=rid,
                title=_P(path).name,
                url="",
                decode_key="",
                size=int(size or 0),
                source="小程序短剧",
                created=datetime.datetime.now().strftime("%m-%d %H:%M:%S"),
                status="done",
                file=str(path),
                video_id=ep,
                platform="小程序短剧",
            )
            self.store.add(rec)
            self._add_row(rec)
            self.push_log("ok",
                          f"🎬 已加入清单：{rec.title}（{rec.size / 1048576:.1f} MB）")
            self._dirty = True
        except Exception as e:                      # noqa: BLE001
            self.push_log("warn", f"小程序短剧入清单失败：{e}")

    def _on_douyin(self):
        """「🎵 抖音批量下载」入口：未授权给购买引导，已授权开窗口。

        ★ v2.6.0：抖音是**独立产品**，需要专用授权码
          （PRODUCT_DOUYIN=3），与视频号、公众号完全分开。
        """
        if not self._refresh_dy_button():
            if mb.askyesno(
                    "抖音批量下载（未授权）",
                    "「抖音批量下载」是**独立产品**，与视频号、公众号分开销售。\n\n"
                    "区别：\n"
                    "  · 视频号：微信「发现 → 视频号」里的视频（嗅探捕获）\n"
                    "  · 公众号：公众号文章正文里的视频（粘贴链接解析）\n"
                    "  · 抖音：抖音视频（粘贴链接批量下载，支持 1080P）\n"
                    "  三者授权码完全独立：视频号码不能下抖音，\n"
                    "  抖音码也不能抓视频号。\n\n"
                    "如需使用本功能，**请联系发布方购买「抖音批量下载版」授权码**，\n"
                    "拿到后在「🔑 授权管理」粘贴激活即可（立即生效，无需重启）。\n\n"
                    "要去「🔑 授权管理」查看当前授权吗？"):
                self._on_license_input()
            return
        # 已授权 → 开窗口
        try:
            w = getattr(self, "_dy_win", None)
            if w is not None and w.win.winfo_exists():
                w.win.deiconify()
                w.win.lift()
                w.win.focus_force()
                return
        except Exception:
            pass
        try:
            from .douyin_ui import DouyinWindow
            self._dy_win = DouyinWindow(self)
        except Exception as e:                      # noqa: BLE001
            self.push_log("error", f"打开抖音窗口失败：{e}")
            mb.showerror(
                "打开失败",
                f"抖音下载窗口启动失败：\n{e}\n\n"
                "若提示缺少 playwright 组件，请重新安装本软件。")

    def _open_download_dir(self):
        d = self.dir_var.get()
        try:
            Path(d).mkdir(parents=True, exist_ok=True)
            os.startfile(d)  # noqa
        except Exception as e:
            mb.showerror("打开失败", str(e))

    # ---------------- 列表操作 ----------------
    def _select_all(self):
        """全选（v2.1.9：加可见按钮，不再只靠 Ctrl+A）。"""
        try:
            kids = self.tree.get_children()
            if kids:
                self.tree.selection_set(kids)
        except Exception:
            pass

    def _invert_selection(self):
        """反选（v2.1.9）。

        典型用法：先「全选」→ 再「反选」→ 只留下原来没选的
        （比如列表里大部分已下载完，想挑出没下的）。
        """
        try:
            kids = list(self.tree.get_children())
            cur = set(self.tree.selection())
            new = [k for k in kids if k not in cur]
            self.tree.selection_set(new) if new else self.tree.selection_remove(*kids)
        except Exception:
            pass

    def _selected_rid(self):
        sel = self.tree.selection()
        if not sel:
            return None
        iid = sel[0]
        for rid, r_iid in self._row_of.items():
            if r_iid == iid:
                return rid
        return None

    def _selected_rids(self):
        """当前所有选中的 record id（多选，按列表顺序）。"""
        sel = set(self.tree.selection())
        out = []
        for rid, iid in self._row_of.items():
            if iid in sel and rid in self.store.items:
                out.append(rid)
        # 保持列表从上到下的顺序
        order = {rid: i for i, rid in enumerate(self.store.order)}
        out.sort(key=lambda r: order.get(r, 1 << 30))
        return out

    def _submit_record(self, rid):
        """把一条记录提交到下载管线（waiting/failed → pending）。

        ★ v2.1.7：这里是**所有下载路径的唯一出口**（手动选中/全部待下载/
          自动下载/重新下载/重试失败），所以授权门禁放在这里最稳 ——
          放上层任何一个按钮里都可能被别的路径绕过。
          未授权 → 直接拒收（不弹窗，避免自动下载时弹窗刷屏；提示由
          `_require_license_for_download()` 在用户主动点按钮时给）。
        """
        rec = self.store.items[rid]
        # ★ 未授权不允许下载（可捕获可预览，只是拿不到文件）
        if not self._has_download_license():
            self.push_log(
                "warn",
                f"🔒 未授权，已跳过下载：{rec.title[:30]}（需视频号授权码）")
            return False
        # 「🖼 下载图片」关闭时的兜底拦截：图片不下载
        # （正常情况下图片记录已被移出列表，这里防残留/历史状态）
        if rec.is_image and not self.cfg.download_images:
            self.push_log("info", f"已跳过图片下载（下载图片已关闭）: {rec.title[:30]}")
            return False
        url, size = rec.url, rec.size
        # 「首选原始画质」开启时，自动选用可用版本中最大的（原始/全尺寸优先）
        if self.cfg.prefer_highest_quality:
            rds = rec.renditions or []
            if rds:
                best = max(rds, key=lambda r: (int(r.get("size") or 0),
                                               1 if "原始" in r.get("label", "") else 0))
                best_size = int(best.get("size") or 0)
                is_orig = "原始" in best.get("label", "")
                if best["url"] != url and (best_size > size or (best_size == 0 and is_orig)):
                    url, size = best["url"], int(best.get("size") or 0)
                    rec.url, rec.size = url, size
                    # 新 url 也要映射到本记录（下载事件按 vd.url 回写状态行）
                    self._url_to_rid[rec.url] = rid
                    self._dirty = True
                    self.push_log("info", f"首选原始画质: {best.get('label')}")
        vd = VideoData(url=url, decode_key=rec.decode_key, size=size,
                       description=rec.title, is_image=rec.is_image)
        # ★ v3.1.5：把统计字段一起带进管线 —— 授权含「点赞增强包」时，
        #   下载文件名要用点赞数（Pipeline 读 vd.like_count）。
        #   原来这里只给了 url/标题/大小，管线永远拿不到点赞数。
        vd.like_count = int(getattr(rec, "like_count", 0) or 0)
        vd.forward_count = int(getattr(rec, "forward_count", 0) or 0)
        vd.recommend_count = int(getattr(rec, "recommend_count", 0) or 0)
        vd.video_id = str(getattr(rec, "video_id", "") or "")

        self.store.update(rid, status="pending", progress=0, error="")
        self._dirty = True
        self.pipeline.submit(vd)
        self._update_row(rid)
        return True

    def _has_download_license(self) -> bool:
        """纯判断：当前是否有视频号下载授权（不弹窗、不写日志）。

        ★ 与 `_require_license_for_download()` 的分工：
          · 本函数 —— 给**程序化路径**用（自动下载、统一出口 _submit_record），
            静默返回 True/False，绝不弹窗（否则自动下载会弹窗刷屏）
          · `_require_license_for_download()` —— 给**用户主动点击**的入口用，
            未授权时弹窗引导去激活
        """
        # ★ v2.3.0：已被服务器作废 → 一律无下载权限（方案 B）
        #   放在最前面：即使档位还在、码本地 HMAC 仍能通过，
        #   只要服务器说作废，就不给下载。
        if getattr(self, "_revoked_reason", ""):
            return False
        # 绑定版本（LOCKED_MAX_RECORDS 写死）→ 视为已授权
        if self.cfg.locked_max_records is not None:
            return True
        try:
            info = self._license_info(lic.PRODUCT_VIDEO)
            if info and not self._license_expired():
                # 公众号产品码不算视频号授权
                return bool(lic.has_feature(info, lic.PRODUCT_VIDEO))
        except Exception:
            pass
        return False

    def _require_license_for_download(self) -> bool:
        """下载前的授权门禁（v2.1.7）。

        ★ 业务规则（用户要求）：
          未授权时可以**捕获、可以看列表**（让客户看到效果），
          但**不能下载** —— 点下载时提示需要授权。
          这样比"未授权就什么都抓不到"体验好：客户能先看到工具真的有用。

        返回 True = 放行下载；False = 已弹提示，调用方应直接 return。
        """
        if self._has_download_license():
            return True
        # ❌ 未授权
        self.push_log(
            "warn", "🔒 未授权：可以捕获和预览列表，但下载需要视频号授权码")
        if mb.askyesno(
                "需要授权才能下载",
                "你还没有激活视频号下载授权。\n\n"
                "现在可以：\n"
                "  ✓ 捕获视频、查看列表（先确认工具确实好用）\n"
                "  ✗ 下载视频文件（需要授权码）\n\n"
                "授权码请向发布方购买。\n\n"
                "现在就打开「🔑 授权管理」粘贴授权码吗？",
                parent=self.root):
            self._on_license_input()
        return False

    def _download_selected(self):
        if not self._require_license_for_download():
            return
        rids = self._selected_rids()
        if not rids:
            mb.showinfo("提示", "请先在列表里选中要下载的视频"
                                       "（可 Ctrl/Shift 多选）")
            return
        submitted, skipped = 0, []
        for rid in rids:
            rec = self.store.items[rid]
            if rec.status in ("waiting", "failed", "stopped"):
                self._submit_record(rid)
                submitted += 1
            else:
                skipped.append(f"{rec.title[:20]}（{STATUS_TEXT.get(rec.status, rec.status)}）")
        if submitted:
            self.push_log("ok", f"已加入下载队列 {submitted} 个: "
                          + "、".join(self.store.items[r].title[:15] for r in rids
                                     if self.store.items[r].status in
                                     ("pending", "downloading"))[:80])
        if skipped:
            self.push_log("warn", f"跳过 {len(skipped)} 条不可下载的记录: "
                          + "；".join(skipped[:5])[:100])
        if not submitted:
            mb.showinfo("提示", "选中的记录都不可下载：\n"
                               "· 已完成 / 下载中 / 排队中的无需重复操作\n"
                               "· 只有「待下载」或「失败」的可以点下载\n"
                               "· 「已完成」但文件打不开/无法播放 → 用『↻ 重新下载』")

    def _stop_selected(self):
        rids = self._selected_rids()
        if not rids:
            mb.showinfo("提示", "请先选中要停止的记录"
                                       "（排队中/下载中/解密中 可停止）")
            return
        stopped, skipped = 0, 0
        for rid in rids:
            rec = self.store.items[rid]
            if rec.status in ("pending", "downloading", "decrypting"):
                try:
                    self.pipeline.cancel(rec.url)
                except Exception:
                    pass
                stopped += 1
                self.store.update(rid, status="stopped", error="用户停止")
                self._update_row(rid)
                self._dirty = True
                self.push_log("ok", f"已停止: {rec.title[:30]}")
            else:
                skipped += 1
        if skipped:
            self.push_log("warn", f"{skipped} 条状态不可停止（待下载/已完成/已停止等）")
        if not stopped:
            mb.showinfo("提示", "选中的记录没有正在进行的下载"
                               "（只有 排队中/下载中/解密中 可以停止）")

    def _download_all_waiting(self):
        if not self._require_license_for_download():
            return
        rids = [r.id for r in self.store.by_status("waiting")]
        if not rids:
            mb.showinfo("提示", "没有待下载的视频")
            return
        if not mb.askyesno("下载全部待下载",
                                   f"将 {len(rids)} 个待下载视频全部加入下载队列？\n"
                                   "（下载速度受 CDN 限制，排队依次执行）"):
            return
        for rid in rids:
            self._submit_record(rid)
        self.push_log("ok", f"已加入下载队列 {len(rids)} 个（全部待下载）")

    def _stop_all_downloads(self, silent: bool = False):
        """「停止所有下载」：一键停止所有 排队中/下载中/解密中 的任务。

        silent=True → 不弹确认框（供「授权码被作废时自动停」调用，
        此时已经弹了失效提示，不该再弹一个"已停止"）。
        """
        targets = [r for r in self.store.items.values()
                   if r.status in ("pending", "downloading", "decrypting")]
        if not targets:
            if not silent:
                mb.showinfo("提示", "当前没有正在下载/排队中的任务")
            return
        # ★ v2.3.0：silent 模式（授权作废自动停）不问确认，直接停
        if not silent:
            if not mb.askyesno(
                    "停止所有下载",
                    f"将停止 {len(targets)} 个正在下载/排队的任务？\n"
                    "（已下载完成的文件保留，可稍后『重试失败』再下）"):
                return
        # ★ v2.2.5：从 pipeline 队列层面清空，而不是按 URL 逐个 cancel。
        #
        #   客户报障：「点击『停止所有下载』后，序号 500 那行还在一直下载」
        #   根因：按 URL cancel 只覆盖"界面上还在下载状态"的记录；
        #   pipeline 内部队列里还有别的任务（状态已被改/已不在列表）没人取消，
        #   于是队列继续跑，看起来停不住。
        #   另外：自动下载开着会**立刻补新任务**，用户点了停止却看到新的又开始了。
        _flushed = 0
        try:
            _flushed = self.pipeline.cancel_all()
        except Exception as e:
            self.push_log("warn", f"清空下载队列时出错：{e}")
        for r in targets:
            try:
                self.pipeline.cancel(r.url)
            except Exception:
                pass
            self.store.update(r.id, status="stopped", error="用户停止")
            self._update_row(r.id)
        # 停止所有 = 用户明确不想再下了 → 同时关掉「自动下载」，
        # 否则新捕获的视频又会自动排队，用户会以为没停住
        _auto_off = False
        try:
            if getattr(self.cfg, "auto_download", False):
                self.cfg.auto_download = False
                if getattr(self, "var_auto", None) is not None:
                    self.var_auto.set(False)
                self.addon.auto_download = False
                _auto_off = True
        except Exception:
            pass
        self._dirty = True
        _msg = f"已停止所有下载：{len(targets)} 个任务已停止"
        if _flushed:
            _msg += f"，并清空排队 {_flushed} 个"
        if _auto_off:
            _msg += "；已同时关闭「自动下载」（避免新视频又自动排队）"
        self.push_log("ok", _msg)
        self._update_status_bar()

    def _cancel_all_queued(self):
        """「取消所有排队」：把所有排队中的任务恢复为「待下载」状态。"""
        targets = [r for r in self.store.items.values()
                   if r.status == "pending"]
        waiting = [r for r in self.store.items.values()
                   if r.status == "waiting"]
        if not targets:
            if waiting:
                mb.showinfo(
                    "提示",
                    f"当前没有排队中的任务。\n"
                    f"列表里有 {len(waiting)} 个『待下载』任务尚未入队，"
                    "无需取消；\n"
                    "如需下载请点『下载全部待下载』或选中后点『下载选中』。")
            else:
                mb.showinfo("提示", "当前没有排队中的任务")
            return
        if not mb.askyesno(
                "取消所有排队",
                f"将 {len(targets)} 个排队中的任务恢复为『待下载』？\n"
                "正在下载中的不会中断。"):
            return
        for r in targets:
            try:
                # 让管线在轮到这些任务时直接跳过（从队列摘除）
                self.pipeline.cancel(r.url)
            except Exception:
                pass
            self.store.update(r.id, status="waiting", progress=0, error="")
            self._update_row(r.id)
        self._dirty = True
        self.push_log("ok",
            f"已取消所有排队：{len(targets)} 个『排队中』任务恢复为待下载"
            f"（列表现有 {len(waiting) + len(targets)} 个待下载）")
        self._update_status_bar()

    def _retry(self):
        rids = [r for r in self._selected_rids()
                if self.store.items[r].status in ("failed", "stopped")]
        if not rids:
            sel = self._selected_rid()
            if not sel:
                mb.showinfo("提示", "请先选中失败的记录（可多选）")
            else:
                mb.showinfo("提示", "选中的记录不是「失败」状态，"
                                       "无需重试（待下载的直接点『下载』）")
            return
        for rid in rids:
            rec = self.store.items[rid]
            if rec.status in ("downloading", "decrypting"):
                continue
            self._submit_record(rid)
        self.push_log("info", f"已重新加入下载队列 {len(rids)} 个: "
                      + "、".join(self.store.items[r].title[:15] for r in rids)[:80])

    def _redownload_selected(self):
        """重新下载：针对 已完成/失败/已停止 的记录（典型场景：
        「已完成」但文件打不开/无法播放 —— 多为 CDN 提前掐断交付的不完整文件）。
        重新入队；下载器写 .tmp 成功后原子覆盖旧文件，
        若失败（如 CDN 链接过期）旧文件保留，状态回到失败。"""
        rids = self._selected_rids()
        if not rids:
            mb.showinfo("提示", "请先在列表里选中要重新下载的记录（可 Ctrl/Shift 多选）")
            return
        allowed = ("done", "failed", "stopped")
        targets = [r for r in rids if self.store.items[r].status in allowed]
        if not targets:
            mb.showinfo("提示",
                "选中的记录都不在可重新下载的状态\n"
                "（只有「已完成 / 失败 / 已停止」可重新下载；「待下载」直接点『下载』即可）")
            return
        for rid in targets:
            rec = self.store.items[rid]
            if rec.status == "done" and rec.file and os.path.exists(rec.file):
                self.push_log("info", f"重新下载（成功后将覆盖旧文件）: {rec.title[:30]}")
            self._submit_record(rid)
        self.push_log("info", f"已重新加入下载队列 {len(targets)} 个。"
                      "注意：CDN 链接可能已过期，若失败请重新嗅探后再下载")

    def _open_file(self):
        rid = self._selected_rid()
        if not rid:
            return
        rec = self.store.items[rid]
        if not rec.file or not os.path.exists(rec.file):
            mb.showwarning("提示", "文件不存在（可能已被移动或删除）")
            return
        try:
            os.startfile(rec.file)  # noqa
        except Exception as e:
            mb.showerror("打开失败", str(e))

    def _open_folder(self):
        rid = self._selected_rid()
        rec = self.store.items.get(rid) if rid else None
        target = None
        if rec and rec.file and os.path.exists(rec.file):
            target = str(Path(rec.file).parent)
        else:
            target = self.dir_var.get()
        try:
            Path(target).mkdir(parents=True, exist_ok=True)
            os.startfile(target)  # noqa
        except Exception as e:
            mb.showerror("打开失败", str(e))

    def _del_record(self):
        """删除选中的 N 条记录（视频文件保留）。"""
        rids = self._selected_rids()
        if not rids:
            mb.showinfo("提示",
                                "请先在列表里选中要删除的记录"
                                "（可 Ctrl/Shift 多选）")
            return
        n = len(rids)
        preview = "、".join(self.store.items[r].title[:16] for r in rids[:3])
        if n > 3:
            preview += "…"
        if not mb.askyesno("删除记录",
                                   f"删除选中的 {n} 条记录？"
                                   "（视频文件会保留）\n\n" + preview):
            return
        for rid in rids:
            self._remove_row(rid)
        self._dirty = True
        self.push_log("info", f"已删除 {n} 条记录（文件保留）")
        self._update_status_bar()

    def _del_file(self):
        """删除选中的 N 条记录及其已下载文件。"""
        rids = self._selected_rids()
        if not rids:
            mb.showinfo("提示",
                                "请先在列表里选中要删除的记录"
                                "（可 Ctrl/Shift 多选）")
            return
        n = len(rids)
        preview = "、".join(self.store.items[r].title[:16] for r in rids[:3])
        if n > 3:
            preview += "…"
        if not mb.askyesno("删除文件+记录",
                                   f"将删除选中的 {n} 条记录及其视频文件？\n"
                                   "注意：文件删除后不可恢复！\n\n" + preview):
            return
        removed, failed = 0, []
        for rid in rids:
            rec = self.store.items[rid]
            try:
                if rec.file and os.path.exists(rec.file):
                    os.remove(rec.file)
            except Exception as e:
                failed.append(f"{rec.title[:16]}：{e}")
                continue  # 文件删不掉则保留记录，便于重试
            self._remove_row(rid)
            removed += 1
        self._dirty = True
        if failed:
            self.push_log("error",
                          f"删除文件失败 {len(failed)} 条（记录已保留）: "
                          + "；".join(failed[:5]))
        self.push_log("ok" if not failed else "warn",
                      f"已删除文件+记录 {removed} 条"
                      + (f"，失败 {len(failed)} 条" if failed else ""))
        self._update_status_bar()

    def _del_all_records(self):
        """「删除全部记录」：清空整个视频清单（已下载的文件保留）。"""
        if not self.store.order:
            mb.showinfo("提示", "列表已经是空的")
            return
        n = len(self.store.order)
        if not mb.askyesno(
                "删除全部记录",
                f"将清空整个视频清单（共 {n} 条记录）？\n"
                "注意：只删记录，已下载的文件保留在磁盘。"):
            return
        for rid in list(self.store.order):
            self._remove_row(rid)
        self._dirty = True
        # ★ v2.2.2：清空全部记录时重置抓取序号，否则客户继续抓会从
        #   "上次的总数+1" 开始（如 101），客户以为软件坏了。
        self._reset_seq_on_clear()
        # ★ 清空 addon.seen（v2.0.18）：删全部记录后重新打开视频号必须能重新捕获。
        # 用 clear_seen 而非逐个 release —— seen 里可能残留列表已无的 key
        # （如候选缓存过的、满档被拒后残留的），逐个释放清不掉，会导致
        # 后续拉取被静默跳过、清单不动（2026-10-16 用户故障的第二个入口）。
        try:
            freed = self.addon.clear_seen()
        except Exception as e:
            freed = 0
            self.push_log("error", f"清空捕获去重集合失败（不影响列表）：{e}")
        self.push_log("ok", f"已清空视频清单：删除全部 {n} 条记录（文件保留）"
                            + (f"；已释放 {freed} 个捕获去重名额"
                               "（这些视频可重新捕获）" if freed else ""))
        self._update_status_bar()

    def _clear_done(self):
        done = self.store.by_status("done")
        if not done:
            mb.showinfo("提示", "没有已完成的记录")
            return
        if not mb.askyesno("清空已完成",
                                   f"删除 {len(done)} 条已完成记录？（文件保留）"):
            return
        for r in done:
            self._remove_row(r.id)
        self._dirty = True
        # ★ v2.2.2：如果清完列表变空，序号也重置（否则下次抓从 101 开始）
        if not self.store.order:
            self._reset_seq_on_clear()
        self.push_log("info", f"已清空 {len(done)} 条已完成记录")

    def _clear_failed(self):
        failed = self.store.by_status("failed")
        if not failed:
            mb.showinfo("提示", "没有失败的记录")
            return
        if not mb.askyesno("清空失败记录",
                                   f"删除 {len(failed)} 条失败记录？（不删文件）\n"
                                   "要重下某条请先用『重试失败』，确认不要了再清。"):
            return
        for r in failed:
            self._remove_row(r.id)
        self._dirty = True
        # ★ v2.2.2：如果清完列表变空，序号也重置
        if not self.store.order:
            self._reset_seq_on_clear()
        self.push_log("info", f"已清空 {len(failed)} 条失败记录")

    def _col_index(self, name: str) -> int:
        """取列在 Treeview values 里的索引（0-based）。找不到返回 -1。

        ★ 为什么不硬编码数字（v2.2.0 教训）：
          v2.2.0 加了「序号」列后，原来「来源」列从第 3 列变成第 4 列，
          但代码里写死了 `col == "#3"` 和 `vals[2]` →
          **双击来源列筛选直接失效**（而且不报错，静默失效）。
          改为按列名查，以后再加列不会重犯。
        """
        try:
            return list(self.tree["columns"]).index(name)
        except Exception:
            return -1

    # ---------- ★ v2.2.14 大小显示 ----------
    def _display_size(self, rec) -> str:
        """大小列显示。

        ★ 客户报障（2026-10-23）：
          「为何显示大小 183M 但下载后是 18M」
        根因：微信给的 `size` 是**元数据里的最高画质大小**，
              而实际下载的是「微信当时播放的那个档位」，往往小得多
              （实测 198MB 元数据 → 实际 27MB，只有 14%）。

        显示规则：
          · 已下载完成且有文件 → 磁盘真实大小（准确）
          · 其余情况          → 前面加「≈」表示这是估算值
        ⚠️ 不在这里调 os.path.getsize：列表可能有上万行，逐行 stat 会卡。
           真实大小在「下载完成」时写入 rec.size，加载时也会修一次。
        """
        sz = int(getattr(rec, "size", 0) or 0)
        if not sz:
            return "-"
        has_file = bool(getattr(rec, "file", "")) and \
            getattr(rec, "status", "") == "done"
        return format_size(sz) if has_file else "≈" + format_size(sz)

    # ---------- ★ v2.2.12 右键菜单处理 ----------
    def _on_tree_right_click(self, evt):
        """右键：先选中被点的行，再弹菜单。"""
        try:
            row = self.tree.identify_row(evt.y)
            if row and row not in self.tree.selection():
                self.tree.selection_set(row)
            if self._row_menu is not None:
                self._row_menu.tk_popup(evt.x_root, evt.y_root)
        except Exception:
            pass

    def _menu_show_comments(self):
        self._show_comments()

    def _menu_copy_title(self):
        rids = self._selected_rids()
        if not rids:
            return
        rec = self.store.items.get(rids[0])
        if rec is None:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(rec.title)
            self.push_log("ok", "已复制标题到剪贴板")
        except Exception as e:                      # noqa: BLE001
            self.push_log("warn", f"复制失败：{e}")

    def _on_tree_dclick(self, evt):
        # ★ v2.0.19：双击「来源」列的单元格 → 按该来源筛选清单
        #   （不只作用于被双击的那一行，而是筛出该类全部记录，便于批量操作）
        try:
            col_id = self.tree.identify_column(evt.x)
            row = self.tree.identify_row(evt.y)
            pi = self._col_index("platform")
            # identify_column 返回 #1 起的序号 → 换算成 0-based 索引
            try:
                col_0based = int(col_id.lstrip("#")) - 1
            except Exception:
                col_0based = -1
            if row and pi >= 0 and col_0based == pi:
                vals = self.tree.item(row, "values")
                plat_cell = str(vals[pi]) if len(vals) > pi else ""
                plat = "公众号" if "公众号" in plat_cell else "视频号"
                self._filter_by_platform(plat)
                return
        except Exception:
            pass

        rid = self._selected_rid()
        if not rid:
            return
        rec = self.store.items[rid]
        if rec.status == "waiting":
            # 双击「待下载」行 = 直接下载
            self._submit_record(rid)
            self.push_log("ok", f"已开始下载: {rec.title[:30]}")
        elif rec.status == "done" and rec.file and os.path.exists(rec.file):
            try:
                os.startfile(rec.file)  # noqa
            except Exception as e:
                mb.showerror("打开失败", str(e))
        elif rec.status in ("failed", "stopped"):
            if rec.status == "failed":
                mb.showwarning("失败原因", rec.error or "未知错误")
            else:
                mb.showinfo("已停止", "该视频已被手动停止。"
                                      "\n点『重试失败』或『下载选中』可重新下载")

    def _on_tree_motion(self, evt):
        """鼠标移到「来源」列时，把光标变手型并给一行提示（v2.0.19）。

        目的是让用户**发现**"双击来源列可以筛选"这个操作 —— 光靠
        status_bar 的一句文字很多人看不到。这里在鼠标进入该列时
        直接把提示打到状态栏（频率限制，避免抖动）。
        """
        try:
            col_id = self.tree.identify_column(evt.x)
            region = self.tree.identify_region(evt.x, evt.y)
        except Exception:
            return
        # ★ v2.2.0：按列名判断（不硬编码 #3，加「序号」列后会错位）
        pi = self._col_index("platform")
        try:
            col_0based = int(col_id.lstrip("#")) - 1
        except Exception:
            return
        if pi < 0 or col_0based != pi:
            # ★ v2.2.14：鼠标停在「大小」列时解释「≈」是什么意思
            si = self._col_index("size")
            if si >= 0 and col_0based == si:
                now2 = time.time()
                if now2 - getattr(self, "_size_hint_at", 0) >= 3:
                    self._size_hint_at = now2
                    try:
                        self.push_log(
                            "info",
                            "💡 「大小」前面带 ≈ 的是微信给的估算值（按最高画质算），"
                            "实际下载下来的文件通常更小；下载完成后会自动显示真实大小")
                    except Exception:
                        pass
            return
        now = time.time()
        if now - getattr(self, "_plat_hint_at", 0) < 3:
            return
        self._plat_hint_at = now
        cur = getattr(self, "_platform_filter", "")
        if cur:
            msg = (f"💡 当前已筛选「{cur}」。双击任意「来源」单元格可切换/取消筛选")
        else:
            msg = "💡 双击「来源」列的任意单元格，可按 视频号 / 公众号 筛选清单"
        try:
            self.push_log("info", msg)
        except Exception:
            pass

    def _filter_by_platform(self, plat: str):
        """按来源筛选清单（v2.0.19）。

        plat: "视频号" / "公众号" / ""（空 = 取消筛选，显示全部）
        筛选只是**视图过滤**，不删除任何记录；下载/删除等操作仍作用于
        当前可见行（选中行必然可见）。
        """
        self._platform_filter = plat or ""
        self._render_filtered_tree()
        if self._platform_filter:
            n = sum(1 for r in self.store.items.values()
                    if (r.platform or "视频号") == self._platform_filter)
            self.push_log(
                "info",
                f"🔍 已筛选来源＝{self._platform_filter}（{n} 条）。"
                "再双击「来源」列的任意行，或点状态栏「显示全部」可取消筛选。")
        else:
            self.push_log("info", "🔍 已取消来源筛选，显示全部记录")
        self._update_status_bar()

    def _render_filtered_tree(self):
        """按当前 platform 筛选重绘清单（仅重绘可见行）。"""
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._row_of.clear()
        flt = getattr(self, "_platform_filter", "")
        for rid in self.store.order:
            r = self.store.items.get(rid)
            if r is None:
                continue
            if flt and (r.platform or "视频号") != flt:
                continue
            iid = self.tree.insert(
                "", "end", values=self._row_values(r),
                tags=(STATUS_TAG.get(r.status, "tag_pending"),))
            self._row_of[r.id] = iid
        self._apply_sort()

    # ---------------- 日志 ----------------
    def _append_log(self, level, msg):
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{datetime.datetime.now():%H:%M:%S}] {msg}\n",
                             level if level in ("info", "ok", "warn", "error") else "dim")
        n = int(self.log_text.index("end-1c").split(".")[0])
        if n > 1200:
            self.log_text.delete("1.0", f"{n - 1000}.0")
        if self.auto_scroll_var.get():
            self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _clear_log(self):
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    def _copy_log(self):
        """把日志区内容（含版本/时间头）复制到剪贴板，便于发给开发者排查。"""
        try:
            body = self.log_text.get("1.0", "end-1c")
            header = (f"sphdl v{__version__}  |  {time.strftime('%Y-%m-%d %H:%M:%S')}"
                      f"  |  {platform.system()} {platform.release()}\n"
                      f"引擎: {'运行中' if self.engine.running else '已停止'}"
                      f" | 捕获 {self.addon.capture_count} | "
                      f"循环延迟 {self.addon.loop_delay_ms}ms\n"
                      + "-" * 56 + "\n")
            text = header + body
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            n = len(body.splitlines())
            self.push_log("ok", f"已复制 {n} 行日志到剪贴板（可直接粘贴发给开发者）")
        except Exception as e:
            self.push_log("error", f"复制日志失败: {e}")

    # ---------------- 树刷新 ----------------
    def _tip_text_for_cell(self, iid, col_0):
        """悬停提示取文本：**只在标题列表格真的放不下时**才返回文字。

        Treeview 不会自动换行、也不会画省略号，超宽就是硬切；
        这里用字体实测像素宽度和当前列宽比，判断"是否被切"。
        没被切的格子返回空串 → 不弹气泡（避免满屏提示）。
        """
        ti = self._col_index("title")
        if ti < 0 or col_0 != ti:
            return ""
        try:
            vals = self.tree.item(iid, "values")
        except Exception:
            return ""
        if len(vals) <= ti:
            return ""
        text = str(vals[ti])
        if not text or self._tip_font is None:
            return text
        try:
            col_id = self.tree["columns"][ti]
            avail = int(self.tree.column(col_id, "width"))
            need = self._tip_font.measure(text) + 12   # 单元格左右余量
        except Exception:
            return text
        return text if need > avail else ""

    def _row_values(self, r: Record):
        st = STATUS_TEXT.get(r.status, r.status)
        if r.status == "downloading" and r.progress > 0:
            st += f" {r.progress}%"
        if r.status == "failed" and r.error:
            st += " ✗"
        title = r.title or "(无标题)"
        if r.is_image:
            title = "🖼 " + title  # 图片帖（不是视频），避免误以为是视频
        # ★ v3.1.4：标题必须压成单行再进表格。
        #   抖音/视频号标题常带 \n（作者自己敲的），Treeview 行高固定 25px，
        #   多行文本第二行会被裁掉一半 —— 屏幕上就是"标题显示不全"。
        #   只压显示值，Record.title 保留原文（文件名要用原文）。
        title = one_line(title)
        # v2.0.19：platform 列区分来源（视频号 / 公众号）
        #   前面加图标，一眼分辨；双击该单元格可按来源筛选（见 _on_tree_dclick）
        plat = r.platform or "视频号"
        plat_cell = ("📄 公众号" if plat == "公众号" else "🎬 视频号")
        # 文件名过长时中间省略（保留扩展名），避免右侧被硬切掉一半看不出是什么
        fname = ""
        if r.file:
            fname = Path(r.file).name
            if len(fname) > 22:
                stem, dot, ext = fname.rpartition(".")
                if dot and len(ext) <= 5:
                    fname = stem[:14] + "…" + ext
                else:
                    fname = fname[:20] + "…"
        # ★ v2.2.0：序号列先留空，插入后由 _renumber_rows() 按显示顺序填。
        #   （不能在 _row_values 里算：那时还不知道会插到第几行）
        # ★ v2.5.0：统计列。0 显示「—」而不是 0，避免误以为"真的没人点赞"
        return ("", st, title, plat_cell,
                self._display_size(r),
                r.source,
                self._stat_cell(getattr(r, "like_count", 0)),
                r.created[5:],
                self._pub_cell(getattr(r, "publish_ts", 0)),
                fname)

    @staticmethod
    def _pub_cell(ts) -> str:
        """「发布」列显示（见模块级 pub_text）。"""
        return pub_text(ts)

    def _stat_cell(self, n) -> str:
        """统计数字转显示文本（★ v2.6.0 受「点赞增强包」授权控制）。

        未授权 → 一律「—」（不泄露数据，也不假装"没人点赞"）
        已授权 → 0 显示「—」，≥1万显示「1.2万」
        """
        if not getattr(self, "_like_stats_ok", False):
            return "—"
        try:
            n = int(n or 0)
        except Exception:
            n = 0
        if n <= 0:
            return "—"
        if n >= 10000:
            return f"{n / 10000:.1f}万".replace(".0万", "万")
        return str(n)

    @staticmethod
    def _num_cell(n) -> str:
        """纯格式化（不带授权判定）—— 保留给内部/测试用。"""
        try:
            n = int(n or 0)
        except Exception:
            n = 0
        if n <= 0:
            return "—"
        if n >= 10000:
            return f"{n / 10000:.1f}万".replace(".0万", "万")
        return str(n)

    def _update_row(self, rid):
        r = self.store.items.get(rid)
        if not r:
            return
        iid = self._row_of.get(rid)
        if iid and self.tree.exists(iid):
            self.tree.item(iid, values=self._row_values(r),
                           tags=(STATUS_TAG.get(r.status, "tag_pending"),))
            self._apply_sort()

    def _reset_seq_on_clear(self):
        """清空全部记录时重置抓取序号计数器（v2.2.2）。

        ★ 为什么（客户会困惑）：
          如果只清 store 不重置计数器，客户「删除全部记录」后继续抓，
          序号会从 101 开始（因为计数器还停在 100）——
          客户看到"为什么不是从 1 开始？是不是软件坏了？"

        ★ 为什么删部分记录**不**重置：
          列表里还有老记录，重置会让新记录序号与现存重复，
          排序时就分不清先抓后抓了。删除部分只留空档（如 1,3,5），
          序号列会重编成 1,2,3，客户看不到空档。
        """
        self._seq_counter = 0

    def _remove_row(self, rid):
        # 同步清理 url 映射（可能有多条：切换清晰度后旧/新 url 都映射本记录）。
        # 否则删除记录后同 URL 再捕获会被误判「重复链接」而无法重新入列表。
        rec = self.store.items.get(rid)
        # ★ v3.4.4：删记录必须把整组别名一起释放（含 oid / 各路 md5 / URL），
        #   否则该视频换个清晰度再抓会被别名索引判成"列表中已有"。
        aliases = [a for a, r in self._alias_to_rid.items() if r == rid]
        self._release_aliases(rid)
        if rec is not None and rec.video_id:
            self._vid_index.discard(rec.video_id)
            # ★ 释放 addon.seen（v2.0.18）：这是**所有单条删除路径的统一出口**
            # （删除记录 / 删除文件+记录 / 清空已完成 / 清空失败 / 删除全部记录）。
            # 不释放的话，删完记录重新打开视频号时，同一批视频全部命中 seen
            # 被判「重复视频」跳过、清单不动（2026-10-16 用户报告的真实故障）。
            try:
                if getattr(self, "addon", None) is not None:
                    self.addon.release_seen([rec.video_id] + aliases)
            except Exception:
                pass
        else:
            try:
                if getattr(self, "addon", None) is not None:
                    self.addon.release_seen(aliases)
            except Exception:
                pass
        for k in [k for k, v in self._url_to_rid.items() if v == rid]:
            self._url_to_rid.pop(k, None)
        self.store.remove(rid)
        iid = self._row_of.pop(rid, None)
        if iid and self.tree.exists(iid):
            self.tree.delete(iid)

    # ---------------- 原始数据诊断（v2.2.1） ----------------
    DIAG_FLAG = "开启原始数据记录.txt"

    def _diag_raw_enabled(self) -> bool:
        """是否开启原始 object_desc 落盘（诊断用）。

        启动方式：在**程序所在目录**新建一个空文件
        `开启原始数据记录.txt`（内容无所谓），重启程序即生效。
        关闭：删掉这个文件。
        """
        if not hasattr(self, "_diag_flag_cache"):
            try:
                self._diag_flag_cache = (BASE_DIR / self.DIAG_FLAG).exists()
            except Exception:
                self._diag_flag_cache = False
        return bool(self._diag_flag_cache)

    def _dump_raw_desc(self, vd):
        """把一条捕获的原始 object_desc 存成 json（供分析顺序字段）。

        ★ 为什么要这个（客户需求 2026-10-20）：
          客户要求「下载顺序、标题与视频号里的顺序一致」。
          但**视频号订阅流的原始数据里是否有位置序号字段，我无法凭空假设** ——
          必须看真实样本才能确定用什么字段排序。
          这个开关就是为了拿样本，不改任何正常逻辑。

        存放：<程序目录>/diag_object_desc/<时间戳>_<video_id>.json
        上限：最多 200 个文件（避免占满磁盘）
        """
        try:
            import json as _json
            raw = getattr(vd, "raw", None)
            if not raw:
                return
            d = Path(BASE_DIR) / "diag_object_desc"
            d.mkdir(parents=True, exist_ok=True)
            # 限流：超过 200 个就不再写
            if len(list(d.glob("*.json"))) >= 200:
                return
            vid = (getattr(vd, "video_id", "") or "novid")[:16]
            ts = time.strftime("%H%M%S")
            fn = d / f"{ts}_{vid}.json"
            fn.write_text(_json.dumps(raw, ensure_ascii=False, indent=1)[:200000],
                          encoding="utf-8")
        except Exception:
            pass

    def _next_seq(self) -> int:
        """分配下一个抓取序号（v2.2.1）。

        ★ 为什么单独维护计数器（不复用 len(store)）：
          删记录后 len 会变小，再新抓的序号会与已有记录**重复**，
          客户按序号排序就会乱。用 max(已有 seq)+1 保证单调递增。

        ★ 启动时（_load 之后）第一次调用要扫描已有记录取最大值，
          这样重启后继续抓，序号接着往下排，不会从头开始。
        """
        if not hasattr(self, "_seq_counter"):
            mx = 0
            try:
                for rr in self.store.items.values():
                    mx = max(mx, int(getattr(rr, "seq", 0) or 0))
            except Exception:
                mx = 0
            self._seq_counter = mx
        self._seq_counter += 1
        return self._seq_counter

    def _add_row(self, r: Record):
        iid = self.tree.insert("", 0, values=self._row_values(r),
                               tags=(STATUS_TAG.get(r.status, "tag_pending"),))
        self._row_of[r.id] = iid
        self._url_to_rid[r.url] = r.id
        if r.video_id:
            self._vid_index.add(r.video_id)
        self._register_aliases(r.id, r)   # ★ v3.4.4：别名索引同步登记
        self._apply_sort()

    def _drop_records_ui(self, rec_list):
        """把「已从 store 删除的记录」从界面与去重索引中清干净。

        注意：这些记录已不在 store.items 里，必须用传进来的 Record 数据清
        _vid_index —— 否则该视频被永久判「列表中已有」、再也回不到列表
        （v2.0.16 的去重黑洞缺陷）。只删列表记录，磁盘文件一律保留。

        删记录后若列表不再满，**重置满档门闩并提示恢复加载**：这是"买小套餐
        的客户勤删记录就能一直拉新视频"的关键路径（v2.0.17 用户需求）。

        v2.0.18：**同时释放 addon 侧的 seen 去重名额**。否则删完记录重新打开
        视频号时，同一批视频会全部命中 seen 被判「重复视频」跳过、清单不动
        （2026-10-16 用户报告的真实故障）。
        """
        all_ids = []
        for rec in rec_list:
            if rec.video_id:
                self._vid_index.discard(rec.video_id)
                all_ids.append(rec.video_id)
            # ★ v3.4.4：整组别名一起清（对象 ID / 各路 md5 / URL）
            all_ids.extend([a for a, r in self._alias_to_rid.items()
                            if r == rec.id])
            self._release_aliases(rec.id)
            for k in [k for k, v in self._url_to_rid.items() if v == rec.id]:
                self._url_to_rid.pop(k, None)
            iid = self._row_of.pop(rec.id, None)
            if iid and self.tree.exists(iid):
                self.tree.delete(iid)
        if rec_list:
            # ★ 释放 addon.seen：使这些视频可被重新捕获（v2.0.18）
            try:
                self.addon.release_seen(all_ids)
            except Exception as e:
                self.push_log("error", f"释放捕获去重名额失败（不影响列表）：{e}")
            self._after_records_removed()

    def _after_records_removed(self):
        """删除记录后的容量状态回调：列表不再满 → 复位门闩 + 提示恢复加载。

        满档门闩（_limit_warned / _full_event_pending）必须随"列表脱离满档"
        复位，否则客户删记录后再次填满时将**静默无提示**（只在换档位时复位
        是不够的——删记录同样会让列表脱离满档）。
        """
        if self.store.is_full():
            self._rejected_count = 0
            self._update_status_bar()
            return
        was_limited = self._limit_warned or self._full_event_pending or self._rejected_count
        self._limit_warned = False
        self._full_event_pending = False
        if was_limited:
            self._rejected_count = 0
            self.push_log(
                "ok",
                f"✅ 列表已降至 {len(self.store.order)}/{self.store.max_records} 条，"
                "已恢复加载新捕获的视频（继续拉取即可，无需重启）")
        # ★ v2.1.6：列表脱离满档 → 恢复被「满档」自动停掉的批量拉取
        self._maybe_resume_batch()
        self._update_status_bar()

    def _maybe_resume_batch(self):
        """若批量拉取是被「列表满档」自动停掉的，且现在已不满 → 自动恢复。

        ★ 为什么需要（2026-10-17 客户实测）：
          用户开着批量拉取，抓到 500 条满档 → `_warn_full_once()` 自动停批量
          → 用户去「🔑 授权管理」升级到 1000 档
          → 档位变了但没有恢复批量 → 用户看到"批量被关掉了，抓取还卡在 500"
          → **误以为是授权动作导致的**，实际是满档先停的。

          修复后：档位升上去 / 删掉记录，只要列表脱离满档，批量自动恢复。
          用户视角变成"升级完就继续拉了"，符合直觉。

        ⚠️ 只恢复**因满档自动停止**的批量（`_batch_stopped_by_full`），
           用户主动点「停止批量」的绝不自动重启。
        """
        if not getattr(self, "_batch_stopped_by_full", False):
            return
        if self.addon.batch_mode:
            self._batch_stopped_by_full = False
            return
        if self.store.is_full():
            return                      # 仍满档，别恢复（会空转）
        self._batch_stopped_by_full = False
        try:
            self._set_batch(True)
            self.push_log(
                "ok",
                f"⚡ 列表上限已提升到 {self._tier_label_of()}，"
                f"批量拉取已自动恢复（当前 {len(self.store.order)}/"
                f"{self.store.max_records} 条）")
        except Exception as e:                            # noqa: BLE001
            self.push_log("warn", f"⚠ 批量拉取自动恢复失败：{e}")

    def _warn_full_once(self):
        """列表满档时给出一次明确提示（并自动停掉批量滚动，避免空转）。"""
        if self._limit_warned:
            return
        self._limit_warned = True
        # ★ v2.1.7：未授权时是"试用上限"语义，不是"档位满"
        if self.store.max_records <= 0:
            self.push_log(
                "warn",
                f"⚠️ 已达试用上限（未授权，最多 {config.UNLICENSED_CAPTURE_LIMIT} 条）："
                "已停止加载后续视频（不会顶掉已有记录）。\n"
                "💡 试用期内可以**捕获、查看列表**，但**下载需要授权码**。\n"
                "如需完整使用：点「🔑 授权管理」粘贴授权码后即可下载、并解除条数限制。")
        else:
            self.push_log(
                "warn",
                f"⚠️ 列表已满（{self._tier_label_of()}，共 {self.store.max_records} 条）："
                "已停止加载后续视频（不会顶掉已有记录）。\n"
                "如需继续加载：点「🔑 授权管理」升级档位；或删除部分记录后继续拉取。\n"
                "（满档期间未加载的视频不会被记成「已捕获」，"
                "升级档位或删记录后重新播放/拉取即可加载）")
        if self.addon.batch_mode:
            self.push_log("warn",
                          "⚡ 批量拉取已自动停止（列表满，继续滚动也不会再加载）\n"
                          "  → 升级档位或删掉部分记录后，批量会**自动恢复**")
            # ★ 标记"是满档停的"，供 _maybe_resume_batch() 判断能不能自动恢复
            self._batch_stopped_by_full = True
            self._set_batch(False, auto="full")

    def _refresh_tree_all(self):
        self.tree.delete(*self.tree.get_children())
        self._row_of.clear()
        self._url_to_rid.clear()
        self._vid_index.clear()
        for rid in self.store.order:
            r = self.store.items.get(rid)
            if r:
                self._add_row(r)
        self._apply_sort()

    # ---------------- 表头排序（v2.0.12） ----------------
    def _on_tree_sort(self, col):
        # ★ v2.6.0：点赞列未授权 → 不排序，直接给购买引导
        if col == "like" and not getattr(self, "_like_stats_ok", False):
            self._on_like_header_denied()
            return
        """点击表头：按该列升降序排列（再点一次切换方向）。"""
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col
            self._sort_desc = False
        for c, base in self._head_text.items():
            self.tree.heading(c, text=base)
        self.tree.heading(col, text=self._head_text[col]
                          + (" ▼" if self._sort_desc else " ▲"))
        self._apply_sort()

    def _sort_key(self, rid):
        r = self.store.items.get(rid)
        if r is None:
            return (0, "", "")
        col = self._sort_col or "time"
        # ★ v2.2.1：序号列排序 = **抓取先后顺序**（客户需求）
        #   用途：客户在视频号里按某个顺序刷，希望下载顺序跟那个顺序一致。
        #   seq 是捕获时递增分配的（1,2,3...），排序即还原"刷到的先后"。
        if col == "no":
            return (int(getattr(r, "seq", 0) or 0), r.created, r.id)
        if col == "status":
            return (STATUS_SORT_ORDER.get(r.status, 99), r.created, r.id)
        if col == "size":
            return (int(r.size or 0), r.created, r.id)
        if col == "time":
            return (r.created, r.id)
        # ★ v3.4.5：按发布时间排序（0 = 没拿到，排最前）
        if col == "pub":
            return (int(getattr(r, "publish_ts", 0) or 0), r.created, r.id)
        if col == "title":
            return ((r.title or "").casefold(), r.created, r.id)
        if col == "platform":
            return ((r.platform or "视频号"), r.created, r.id)
        if col == "source":
            return ((r.source or "").casefold(), r.created, r.id)
        if col == "file":
            return ((r.file or "").casefold(), r.created, r.id)
        # ★ v2.5.0：按统计数排序（客户需求：按点赞数排序）
        #   排序键用原始整数，不用显示文本（"1.2万" 按字符串排会错）
        if col == "like":
            return (int(getattr(r, "like_count", 0) or 0), r.created, r.id)
        if col == "forward":
            return (int(getattr(r, "forward_count", 0) or 0), r.created, r.id)
        if col == "recommend":
            return (int(getattr(r, "recommend_count", 0) or 0), r.created, r.id)
        return (0, "", "")

    def _apply_sort(self):
        if self._sort_col:
            items = [(rid, iid) for rid, iid in self._row_of.items()
                     if rid in self.store.items]
            items.sort(key=lambda t: self._sort_key(t[0]), reverse=self._sort_desc)
            for idx, (_rid, iid) in enumerate(items):
                if self.tree.exists(iid):
                    self.tree.move(iid, "", idx)
        # ★ v2.2.0：排序后重新编号（序号必须反映**当前显示顺序**）
        self._renumber_rows()

    def _renumber_rows(self):
        """按当前显示顺序重编「序号」列（1,2,3...）。

        ★ 为什么不用固定序号（客户需求 2026-10-20）：
          客户想"只下前 20 个"，要看的是**当前列表第几个**。
          如果按内部 id 编号，排序后就乱了，客户无法按序号选。
          所以每次排序/增删都要重编。

        性能：Treeview 逐行 set 一个单元格，1000 行约 10ms，可接受。
        """
        try:
            kids = self.tree.get_children()
            for i, iid in enumerate(kids, 1):
                try:
                    self.tree.set(iid, "no", str(i))
                except Exception:
                    continue
        except Exception:
            pass

    # ---------------- 事件处理（主线程） ----------------
    def _handle_event(self, item):
        kind = item[0]
        # ★ v2.0.19：公众号视频窗口的事件（解析完成 / 下载完成）优先分发给
        #   当前打开的窗口处理器；没开窗口就忽略（窗口关了自然收不到）。
        if kind in ("mp_parse_done", "mp_dl_done"):
            h = getattr(self, "_mp_event_handler", None)
            if h is not None:
                try:
                    if h(item):
                        return
                except Exception as e:
                    self.push_log("error", f"公众号视频事件处理失败：{e}")
        if kind == "full":
            # 列表满档（v2.0.17）：给出一次明确提示 + 自动停掉批量滚动
            self._full_event_pending = False
            self._warn_full_once()
            self._update_status_bar()
        elif kind in ("dy_item", "dy_parse_done", "dy_dl_start",
                      "dy_dl_prog", "dy_dl_done", "dy_all_done",
                      "dy_login_done", "dy_profile_progress",
                      "dy_profile_batch"):
            # ★ v2.4.0：抖音批量下载窗口的事件
            w = getattr(self, "_dy_win", None)
            if w is None:
                return
            try:
                if kind == "dy_item":
                    w.apply_item(item[1], item[2])
                elif kind == "dy_parse_done":
                    w.parse_done(item[1])
                elif kind == "dy_dl_start":
                    w.apply_dl_start(item[1], item[2], item[3])
                elif kind == "dy_dl_prog":
                    w.apply_dl_prog(item[1], item[2], item[3],
                                    item[4], item[5])
                elif kind == "dy_dl_done":
                    w.apply_dl_done(item[1], item[2], item[3],
                                    item[4], item[5])
                elif kind == "dy_all_done":
                    w.apply_all_done(item[1], item[2], item[3])
                elif kind == "dy_login_done":
                    w.apply_login_done(item[1], item[2])
                elif kind == "dy_profile_batch":
                    w.apply_profile_batch(item[1])
                elif kind == "dy_profile_progress":
                    # ★ 方案 B：主页抓取进度（显示在状态栏）
                    try:
                        w.lbl_stat.config(text=item[1])
                    except Exception:
                        pass
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"抖音窗口事件处理出错：{e}")
        elif kind in ("bili_video", "bili_parse_done", "bili_fail",
                      "bili_dl_start", "bili_dl_prog", "bili_dl_done",
                      "bili_all_done"):
            # ★ v3.2.0：B 站下载窗口的事件
            w = getattr(self, "_bili_win", None)
            if w is None:
                return
            try:
                if kind == "bili_video":
                    w.apply_video(item[1], item[2])
                elif kind == "bili_fail":
                    w.apply_fail(item[1], item[2])
                elif kind == "bili_parse_done":
                    w.parse_done(item[1], item[2])
                elif kind == "bili_dl_start":
                    w.apply_dl_start(item[1], item[2], item[3])
                elif kind == "bili_dl_prog":
                    w.apply_dl_prog(item[1], item[2], item[3],
                                    item[4], item[5])
                elif kind == "bili_dl_done":
                    w.apply_dl_done(item[1], item[2], item[3], item[4])
                elif kind == "bili_all_done":
                    w.apply_all_done(item[1], item[2], item[3])
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"B 站窗口事件处理出错：{e}")
        elif kind in ("xiaoe_video", "xiaoe_parse_done", "xiaoe_fail",
                      "xiaoe_dl_start", "xiaoe_dl_prog", "xiaoe_dl_done",
                      "xiaoe_all_done"):
            # ★ v3.4.0：小鹅通课程下载窗口的事件
            w = getattr(self, "_xiaoe_win", None)
            if w is None:
                return
            try:
                if kind == "xiaoe_video":
                    w.apply_video(item[1])
                elif kind == "xiaoe_fail":
                    w.apply_fail(item[1], item[2])
                elif kind == "xiaoe_parse_done":
                    w.parse_done(item[1], item[2])
                elif kind == "xiaoe_dl_start":
                    w.apply_dl_start(item[1], item[2], item[3])
                elif kind == "xiaoe_dl_prog":
                    w.apply_dl_prog(item[1], item[2], item[3],
                                    item[4], item[5], item[6])
                elif kind == "xiaoe_dl_done":
                    w.apply_dl_done(item[1], item[2], item[3], item[4])
                elif kind == "xiaoe_all_done":
                    w.apply_all_done(item[1], item[2], item[3])
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"小鹅通窗口事件处理出错：{e}")
        elif kind == "miniapp_saved":
            # ★ v2.7.8：小程序短剧落盘 → 加入清单（客户要求在列表里看到）
            try:
                self._add_miniapp_record(item[1], item[2], item[3])
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"小程序短剧入清单失败：{e}")
        elif kind == "batch_autostop":
            # ★ v2.7.3：兜底判定「网断 / 到底」→ 真正关掉批量模式
            try:
                self._set_batch(False, auto=str(item[1] if len(item) > 1 else ""))
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"自动停止批量出错：{e}")
        elif kind == "revoke_result":
            # ★ v2.3.0：吊销名单校验结果
            try:
                self._on_revoke_result(item[1], item[2] if len(item) > 2 else "")
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"处理吊销结果出错：{e}")
        elif kind == "ca_install_result":
            # ★ v2.2.20：证书后台安装结果
            try:
                self._on_ca_install_result(item[1], item[2],
                                           item[3] if len(item) > 3 else False)
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"处理证书安装结果出错：{e}")
        elif kind == "comments":
            # ★ v2.2.12：评论到达（解析线程投递）→ 主线程写清单
            try:
                self._apply_comments(item[1], item[2], item[3])
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"评论写入失败：{e}")
        elif kind == "engine_state":
            self._apply_engine_state(bool(item[1]))
        elif kind == "ca_state":
            self._apply_ca_state(item[1])
        elif kind == "duplicate":
            # ★ v3.4.4：addon 判重命中（本次会话内）→ 只刷新统计，不插新行
            try:
                self._refresh_duplicate(item[1])
            except Exception as e:                  # noqa: BLE001
                self.push_log("warn", f"重复视频统计刷新失败：{e}")
        elif kind == "capture":
            self._pending_slots = max(0, self._pending_slots - 1)
            vd, source = item[1], item[2]
            # 满档 = 不再加载后续视频（v2.0.17 策略：不顶掉已有记录）
            if self.store.is_full():
                self._rejected_count += 1
                self._warn_full_once()
                self._update_status_bar()
                return
            # ★ v3.4.4：跨会话去重改用别名索引（对象 ID / md5 / nonce / URL 任一命中）。
            #   老口径只认 md5sum 或完整 URL：同一条视频换一路转码（md5 变）
            #   就会插出第二、第三行，且每行点赞数是各自报文里的快照 → 数字不同。
            if self._alias_owner(aliases_of(vd)) is not None:
                self._refresh_duplicate(vd)
                return
            # 下面两条保留为兜底（切换清晰度后 _url_to_rid 里可能有额外旧 URL）
            if vd.video_id and vd.video_id in self._vid_index:
                if vd.video_id not in self._known_logged:
                    self._known_logged.add(vd.video_id)
                    self.push_log("info", f"⏭ 重复视频（列表中已有），跳过: {(vd.description or '')[:30]}")
                return
            if vd.url in self._url_to_rid:
                if vd.url not in self._known_logged:
                    self._known_logged.add(vd.url)
                    self.push_log("info", f"⏭ 重复链接（列表中已有），跳过: {(vd.description or '')[:30]}")
                return
            rid = time.strftime("%m%d_%H%M%S") + "_" + str(self._rid_seq).zfill(4)
            self._rid_seq += 1
            rec = Record(
                id=rid, title=(vd.description or "")[:60], url=vd.url,
                decode_key=str(vd.decode_key or ""), size=int(vd.size or 0),
                source=source, created=time.strftime("%m-%d %H:%M:%S"),
                status="waiting", is_image=vd.is_image, video_id=vd.video_id,
                object_id=str(getattr(vd, "object_id", "") or ""),
                publish_ts=int(getattr(vd, "publish_ts", 0) or 0),
                nonce_id=getattr(vd, "nonce_id", "") or "",
                # ★ v2.5.0：统计数据（点赞/转发/推荐/收藏/评论数）
                like_count=int(getattr(vd, "like_count", 0) or 0),
                forward_count=int(getattr(vd, "forward_count", 0) or 0),
                recommend_count=int(getattr(vd, "recommend_count", 0) or 0),
                fav_count=int(getattr(vd, "fav_count", 0) or 0),
                comment_count=int(getattr(vd, "comment_count", 0) or 0),
                renditions=vd.renditions or [], quality_note=vd.quality_note or "",
                seq=self._next_seq())
            if not self.store.add(rec):
                # 竞态兜底：投递期间被别的记录填满 → 本条不入库
                self._rejected_count += 1
                self._warn_full_once()
                self._update_status_bar()
                return
            self._add_row(rec)
            self._dirty = True
            self.push_log("ok", f"已捕获，加入待下载列表: {rec.title[:30]}"
                              f"（选中后点『下载选中』开始下载）")
            self._note_same_title(rec)
        elif kind in ("start", "progress", "decrypting", "done", "failed", "cancelled"):
            vd = item[1]
            rid = self._url_to_rid.get(vd.url)
            if not rid:
                return
            if kind == "start":
                self.store.update(rid, status="downloading", progress=0, error="")
            elif kind == "progress":
                done, total = item[2], item[3]
                if total and total > 0:
                    pct = min(99, done * 100 // total)
                    if pct >= (self.store.items[rid].progress or 0):
                        self.store.update(rid, progress=pct)
            elif kind == "decrypting":
                self.store.update(rid, status="decrypting")
            elif kind == "done":
                rec = self.store.items[rid]
                actual = 0
                try:
                    if item[2] and os.path.exists(item[2]):
                        actual = os.path.getsize(item[2])
                except Exception:
                    pass
                # 元数据大小（最高档）仍保存在 renditions 里，用于对比提示
                meta = 0
                if rec.renditions:
                    meta = int(rec.renditions[0].get("size") or 0)
                if meta and actual and actual < meta * 0.5:
                    self.push_log(
                        "warn",
                        f"实际大小 {format_size(actual)} 仅为微信元数据"
                        f"（{format_size(meta)}，对应最高画质）的"
                        f"{actual * 100 // meta}%。\n"
                        "下载地址是微信客户端当时播放的档位，文件完整可播。"
                        "若想下载更高画质：在微信视频号播放器里把画质调到"
                        "最高（或保证网络良好）后重新播放，再重新捕获。")
                self.store.update(rid, status="done", progress=100,
                                  file=item[2], error="",
                                  size=actual or rec.size)
            elif kind == "failed":
                self.store.update(rid, status="failed", error=item[2])
            elif kind == "cancelled":
                # 用户停止（管线确认）：以 stopped 收尾；
                # 若已被「取消所有排队」重置为待下载，则保持待下载
                cur = self.store.items[rid].status
                if cur in ("pending", "downloading", "decrypting"):
                    self.store.update(rid, status="stopped",
                                      error=item[2] if len(item) > 2 else "用户停止")
            self._update_row(rid)
            self._dirty = True
            self._update_status_bar()

    def _update_status_bar(self):
        engine_txt = (f"嗅探: 运行中 127.0.0.1:{self.engine.port}"
                      if self.engine.running else "嗅探: 已停止")
        proxy_txt = "系统代理: 已接管" if self.engine.running and self.engine.pm \
            else "系统代理: 未接管"
        ca_txt = {"installed": "CA: ✓", "missing": "CA: ⚠ 未安装",
                  "unknown": "CA: ?", "checking": "CA: …"}[self.ca_state]
        if self.engine.running:
            a = self.addon
            if a.last_bridge_ts:
                age = int(time.time() - a.last_bridge_ts)
                hook_txt = (f"钩子: {age}s前" if age < 120
                            else f"钩子: {age // 60}分钟前 ⚠")
            else:
                hook_txt = "钩子: 无 ⚠"
        else:
            hook_txt = "钩子: -"
        done = len(self.store.by_status("done"))
        failed = len(self.store.by_status("failed"))
        waiting = len(self.store.by_status("waiting"))
        total = len(self.store.order)
        limit = self._tier_label_of()
        if self.store.is_full():
            limit += f"（已满·未加载 {self._rejected_count} 条）"
        elif self._rejected_count:
            limit += f"（已加载 {self._rejected_count} 条前曾满档）"
        batch_txt = ""
        if getattr(self, "addon", None) is not None and self.addon.batch_mode:
            batch_txt = (f"   |   ⚡批量: "
                         f"{'拉取中' if self.addon._batch_active else '待重进页面'}"
                         f"(+{self.addon.batch_count})")
        # v2.0.19：状态栏显示当前来源筛选状态（有筛选时给出条目数与取消入口）
        flt = getattr(self, "_platform_filter", "")
        filter_txt = ""
        if flt:
            shown = sum(1 for r in self.store.items.values()
                        if (r.platform or "视频号") == flt)
            filter_txt = f"   |   🔍来源={flt}（{shown}/{total} 条）· 双击来源列可取消。"
        self.status_bar.config(
            text=f"  {engine_txt}   |   {proxy_txt}   |   {ca_txt}   |   "
                 f"{hook_txt}   |   列表: 共 {total} 条 / 上限 {limit}"
                 f" · 待下载 {waiting} · 完成 {done} · 失败 {failed}"
                 f"{batch_txt}{filter_txt}")
        # ★ v2.2.3：有筛选时显示醒目横幅（带「显示全部」按钮），否则隐藏
        #
        #   ★ 判据必须用 winfo_manager()，不能用 winfo_ismapped()：
        #     ismapped() 要求控件在屏幕上真正可见 —— 窗口最小化/被遮挡/
        #     或处于 withdraw 状态时它返回 0，即使 pack 过也是 0。
        #     用它做"要不要 pack"的判断会导致横幅永远不隐藏（实测踩到：
        #     点「显示全部」后记录恢复了但横幅还挂着）。
        try:
            shown_now = self.filter_bar.winfo_manager() == "pack"
            if flt:
                shown = sum(1 for r in self.store.items.values()
                            if (r.platform or "视频号") == flt)
                self.lbl_filter.config(
                    text=f"🔍 当前只显示「{flt}」（{shown}/{total} 条）"
                         f" — 其他来源的记录只是被隐藏，没有删除")
                if not shown_now:
                    self.filter_bar.pack(fill="x", side="bottom",
                                         before=self.status_bar)
            else:
                if shown_now:
                    self.filter_bar.pack_forget()
        except Exception:
            pass

    def _diagnose_no_traffic(self, now, a):
        """「零流量」主动诊断（v2.0.19）。

        触发条件：嗅探已启动 ≥60s，但**既无流活动、也无钩子数据、也无捕获**。
        含义：流量根本没经过代理（而不是"注入了但没抓到"）。

        为什么要分情况：这三种原因的解法完全不同，笼统说"抓不到"客户仍不会修。
          A. 微信在启动嗅探前已打开 → 微信进程启动时读过一次代理配置，
             之后不再读 → **必须完全退出微信再重开**
          B. 抓的不是视频号（如公众号文章） → 本工具只抓视频号
          C. 系统代理被锁/被改（企业版组策略、第三方代理软件）→ 需联系 IT

        只提示一次（_no_traffic_warned），避免每 60s 刷屏；一旦有流量就复位，
        下次再出现零流量可再次提示。
        """
        started = getattr(self, "_sniff_started_ts", 0) or 0
        if not started or now - started < 60:
            return
        has_traffic = bool(a.last_stream_ts or a.last_bridge_ts or a.capture_count)
        if has_traffic:
            self._no_traffic_warned = False
            return
        if getattr(self, "_no_traffic_warned", False):
            return
        self._no_traffic_warned = True

        # ★ v3.4.11：先看「代理到底有没有收到微信的连接」。
        #   这一格决定文案方向，也决定要不要让客户去重启微信。
        try:
            conn = int(getattr(a, "connect_count", 0) or 0)
        except Exception:                                 # noqa: BLE001
            conn = 0
        if conn:
            self._warn_connected_but_stuck(now, started, a, conn)
            return

        # 补充判定：系统代理是否真的指向我们（读注册表，失败不影响提示）
        proxy_ok, proxy_now = self._check_system_proxy()
        # ★ v3.4.10：把代理自检结论摆出来 —— 这句话能直接决定客户该查哪里
        st_ok = getattr(self, "_proxy_selftest", None)
        if st_ok:
            if st_ok[0]:
                verdict = (f"代理自检**已通过**（{st_ok[1]}）：代理本身是好的，"
                           "问题在微信侧没走它。")
            else:
                verdict = (f"代理自检**失败**（{st_ok[1]}）：先把代理链路修通 —— "
                           "多半是杀毒/防火墙拦了本机端口，或 Clash/VPN 抢着系统代理。")
        else:
            verdict = "代理自检尚未完成（稍等几秒会出现在上面）。"
        lines = [
            f"⚠️ 已运行 {int(now - started)} 秒，但**没有任何流量经过代理**"
            f"（页面注入 0 次 / 流活动 无 / 捕获 0 个）。",
            verdict,
            "这不是证书问题，而是微信的请求没走代理。按顺序检查：",
            "",
            "① ★最常见：微信是在「启动嗅探」之前就打开的",
            "   → 请【完全退出微信】（托盘图标右键→退出，不是最小化）",
            "   → 再点「启动嗅探」，等看到「代理已监听」",
            "   → 然后重新打开微信、进视频号播放",
            "",
            "② 你打开的是「公众号文章」吗？",
            "   本工具只抓【视频号】（微信→发现→视频号）；",
            "   公众号文章里的视频抓不到（那是另一套域名/加密）。",
            "",
            "③ 公司电脑 / Win10 企业版：系统代理可能被 IT 组策略锁定",
            "   → 请看上面「系统代理」状态；显示异常请联系 IT 放开。",
            "   → 装了 Clash/VPN 等代理软件也会抢走系统代理，先退出它们。",
            "",
            "④ 微信用的是「小程序 / 内置浏览器」窗口？",
            "   视频号必须在**微信主窗口 → 发现 → 视频号**里打开；",
            "   小程序里的短剧属于「绿泡泡」入口，不是视频号。",
        ]
        if not proxy_ok:
            lines.append("")
            lines.append(f"★ 检测到系统代理当前为：{proxy_now or '(空)'}")
            lines.append("   应为 127.0.0.1:8899。若不对：点「停止嗅探」再"
                         "「启动嗅探」重设；仍不对多为安全软件/组策略拦截。")
        self.push_log("warn", "\n".join(lines))

    def _warn_connected_but_stuck(self, now, started, a, conn):
        """代理收到了微信的连接，但一条都没走通 → 是**链路卡**，不是配置错（v3.4.11）。

        ★ 为什么必须单列这一支（2026-11-16 客户实例）：
          日志里三句话同时成立 ——
            · 「代理自检通过（HTTP 200 / **11294ms**）」
            · 「已运行 60 秒，但没有任何流量经过代理」
            · 客户那边视频号显示「暂无法观看此视频，可尝试切换网络或检查配置代理」
          旧文案把这种归成「微信没走代理」，让客户反复「完全退出微信再重开」——
          三次无效，因为**微信一直是配合的**：它老老实实连了 127.0.0.1:8899，
          但每条 CONNECT 都卡在 mitmproxy 连上游（IPv6 劣化，11 秒）直到超时。
          卡住的隧道既不算"视频流"也不算"页面注入"，于是被报成"零流量"。
          → 这一支直接说清「连上了但走不通」，并把客户导向网络侧，而不是重启微信。
        """
        slow = int(getattr(a, "stat_slow_flows", 0) or 0)
        slowest = int(getattr(a, "stat_slowest_ms", 0) or 0)
        slowest_host = getattr(a, "stat_slowest_host", "") or ""
        uperr = int(getattr(a, "stat_upstream_err", 0) or 0)
        hosts = getattr(a, "_conn_hosts", {}) or {}
        try:
            top = sorted(hosts.items(), key=lambda kv: -kv[1])[:5]
        except Exception:                                 # noqa: BLE001
            top = []
        host_txt = "、".join(f"{h}×{n}" for h, n in top) or "（未记录到域名）"
        st_v = getattr(self, "_proxy_selftest_verdict", "")
        if st_v == "slow":
            st_txt = ("代理自检**通过但极慢** —— 与下面的现象完全吻合，"
                      "已在上面自动改走 IPv4 并重测，请看「代理自检」那几行的前后数字。")
        elif st_v == "fail":
            st_txt = "代理自检**失败** —— 先解决本机端口被拦（杀毒/防火墙/Clash）。"
        elif st_v == "fast":
            st_txt = ("代理自检很快通过 —— 那问题多半在**上游服务器**这一侧："
                      "微信的服务地址不可达（公司网络/运营商对 qq.com 的限制）。")
        else:
            st_txt = "代理自检结果还没出来（几秒后出现在上面）。"
        tail = ""
        if slowest:
            tail = (f"\n· 慢请求（>{3000}ms）：{slow} 个，最慢 **{slowest}ms**"
                    f"（{slowest_host or '?'}）")
        lines = [
            f"⚠️ 已运行 {int(now - started)} 秒：**代理确实收到了微信的连接**"
            f"（HTTPS 隧道 {conn} 个），但**一条都没走通** —— 所以列表里没有视频。",
            f"· 连接目标：{host_txt}",
            f"· 上游失败：{uperr} 次{tail}",
            st_txt,
            "",
            "这说明微信**已经在走代理了**，问题在「代理 → 微信服务器」这一段：",
            "",
            "① 最常见：IPv6 劣化（能连上、但慢到超时）",
            "   → 工具已自动改走 IPv4 并重测，上面会给出「改前 → 改后」的毫秒数",
            "   → 如果数字明显变小，关掉视频号页面重新打开即可",
            "",
            "② 改完仍慢 → 是这台机器到微信的网络太差",
            "   → 用手机热点试一次（能抓就说明是原网络的问题）",
            "   → 退出 VPN / 加速器 / 网游加速器",
            "",
            "③ 公司电脑：IT 可能对 qq.com 做了限速或审计代理",
            "   → 把上面「连接目标」那几个域名给 IT 看",
            "",
            "★ 这种情况**不要再反复重启微信**（微信是配合的，重启一万次也一样）。",
        ]
        try:
            self.push_log("warn", "\n".join(lines))
        except Exception:                                 # noqa: BLE001
            pass

    def _check_system_proxy(self):
        """读 Windows 系统代理设置，返回 (是否指向本机嗅探端口, 当前值)。

        只用于诊断提示，任何失败都返回 (True, '') —— 不因读不到就报警。
        """
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
            try:
                enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
            finally:
                pac = None
                ad = 0
                try:
                    pac = winreg.QueryValueEx(key, "AutoConfigURL")[0]
                except OSError:
                    pac = None
                try:
                    ad = int(winreg.QueryValueEx(key, "AutoDetect")[0])
                except OSError:
                    ad = 0
                winreg.CloseKey(key)
            # ★ v3.4.10：用**实际嗅探端口**判断，别用配置默认值
            #   （客户改过端口时，旧写法会把"正确"读成"不对"）。
            want = f"127.0.0.1:{getattr(self, 'port', config.PROXY_PORT)}"
            cur = str(server or "")
            ok = bool(enable) and (want in cur.replace(" ", ""))
            # ★ v3.4.10：PAC / 自动发现会盖掉 ProxyServer ——
            #   客户日志"设了代理却零流量"最常见的就是这一格。
            if pac:
                return False, f"PAC 脚本 {pac}（会覆盖代理设置）"
            if ad:
                return False, "已开启「自动检测设置」(WPAD)，会覆盖代理设置"
            return ok, cur if enable else "(未启用)"
        except Exception:
            return True, ""


    def _refresh_mp_button(self):
        """刷新「📄 公众号视频」按钮外观。

        授权了 → 正常；未授权 → 显示 🔒 但**仍可点**（点了给解锁引导，
        比禁用更利于客户理解与成交）。

        ★ v2.0.19 修复：必须**按公众号产品线**查询授权。
          原先用 _license_info()（优先返回视频号），导致客户同时买了
          视频号和公众号时，按钮仍显示 🔒（2026-10-17 实测）。
        """
        if getattr(self, "btn_mp", None) is None:
            return False
        try:
            has_mp = lic.is_mp_product(
                self._license_info(lic.PRODUCT_MP_ARTICLE))
        except Exception:
            has_mp = False
        try:
            self.btn_mp.config(
                text="📄 公众号视频" if has_mp else "📄 公众号视频 🔒",
                style="Mp.TButton" if has_mp else "MpLocked.TButton",
                state="normal")
        except Exception:
            pass
        return has_mp

    def _on_mp_article(self):
        """「📄 公众号视频」入口：未授权给引导，已授权开清单窗口。"""
        if not self._refresh_mp_button():
            if mb.askyesno(
                    "公众号视频（未授权）",
                    "「公众号文章视频下载」是**独立产品**，与视频号分开销售。\n\n"
                    "区别：\n"
                    "  · 视频号：微信「发现 → 视频号」里的视频（嗅探捕获）\n"
                    "  · 公众号：公众号文章正文里的视频（粘贴链接解析）\n"
                    "  两者是不同入口，授权码也分开：视频号码不能下公众号，\n"
                    "  公众号码也不能抓视频号。\n\n"
                    "如需使用本功能，请联系发布方购买「公众号视频版」授权码，\n"
                    "拿到后在「🔑 授权管理」粘贴激活即可（立即生效）。\n\n"
                    "要去「🔑 授权管理」查看当前授权吗？"):
                self._on_license_input()
            return
        self._open_mp_window()

    def _open_mp_window(self):
        """公众号文章解析窗口（v2.0.19）。

        ★ 设计变更（用户要求）：**不再有独立清单**。
          解析出来的视频统一进入主清单（与视频号共用一张表），
          靠「来源」列区分（🎬 视频号 / 📄 公众号）；双击来源列可筛选。
          本窗口只负责"粘链接 → 解析 → 加入主清单"。
        """
        from sphdl import mp_article as mpmod

        win = tk.Toplevel(self.root)
        win.title("公众号文章视频下载")
        win.transient(self.root)
        win.geometry("820x440")
        win.minsize(700, 400)

        pad = ttk.Frame(win, padding=14)
        pad.pack(fill="both", expand=True)

        ttk.Label(pad, text="① 粘贴公众号文章链接",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        ttk.Label(pad,
                  text="在微信里打开文章 → 右上角「…」→ 复制链接 → 粘到下面。\n"
                       "解析出的视频会直接加入主清单（列表里「来源」列显示 📄 公众号），"
                       "和视频号视频一起管理、排序、下载。",
                  foreground="#6b7280", wraplength=760,
                  justify="left").pack(anchor="w", pady=(2, 8))

        row = ttk.Frame(pad)
        row.pack(fill="x")
        url_var = tk.StringVar()
        ent = ttk.Entry(row, textvariable=url_var)
        ent.pack(side="left", fill="x", expand=True)
        btn_paste = ttk.Button(row, text="📋 粘贴", width=9,
                               command=lambda: _do_paste())
        btn_paste.pack(side="left", padx=(6, 0))
        self._tt(btn_paste, "从剪贴板粘贴链接（先在微信里复制文章链接）")
        btn_parse = ttk.Button(row, text="解析并加入清单", width=15,
                               command=lambda: _do_parse())
        btn_parse.pack(side="left", padx=(6, 0))
        self._tt(btn_parse,
                 "抓取文章页、解析出里面所有视频，并加入主清单。\n"
                 "同一文章重复解析不会重复添加（按视频标识去重）。\n"
                 "大文章可能需要 10-30 秒。")

        # ---- 解析结果预览（只读）----
        ttk.Label(pad, text="② 解析结果",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w",
                                                                pady=(12, 4))
        cols = ("idx", "vid", "quality")
        tv = ttk.Treeview(pad, columns=cols, show="headings", height=9)
        tv.heading("idx", text="序号")
        tv.heading("vid", text="视频标识")
        tv.heading("quality", text="可用清晰度")
        tv.column("idx", width=55, anchor="center")
        tv.column("vid", width=460, anchor="w")
        tv.column("quality", width=220, anchor="w")
        tv.pack(fill="both", expand=True, pady=(0, 6))
        tv.insert("", "end",
                  values=("—", "还没有解析，先粘贴链接并点「解析并加入清单」", "—"),
                  tags=("hint",))
        tv.tag_configure("hint", foreground="#9ca3af")

        # ---- 底部状态 + 跳转按钮 ----
        bot = ttk.Frame(pad)
        bot.pack(fill="x")
        status = ttk.Label(bot, text="等待解析…", foreground="#6b7280")
        status.pack(side="left")
        btn_view = ttk.Button(bot, text="在主清单中查看 ▼", width=16,
                              command=lambda: _goto_main("公众号"))
        btn_view.pack(side="right")
        self._tt(btn_view, "关闭本窗口，回到主清单并筛选出所有「公众号」来源的视频")

        # ★ v2.2.3：解析进度条（默认隐藏，解析时才出现）
        #
        #   客户实测反馈（2026-10-23）：
        #   「点『解析并加入清单』后没有视频出现，以为故障了」
        #   实际是 — 大文章 HTML 有 3.5MB，抓取+解析要 10-30 秒，
        #   而旧版只在窗口底部显示一行小灰字，容易被忽略 → 以为卡死。
        #
        #   三条可见反馈：
        #     ① 按钮文字变「⏳ 解析中…」（眼睛最常看的地方）
        #     ② 数据表出现「正在抓取…」占位行
        #     ③ 底部进度条 + 每秒更新的秒数
        #   ★ 必须放进已显示的 bot 框架：放进 pad 末尾会分不到空间（实测 1x1/mapped=0）
        prog = ttk.Progressbar(bot, mode="indeterminate", length=150)
        _watch = {"id": None, "n": 0}

        def _watch_start():
            """开始解析 → 三条可见反馈全部亮起。"""
            _watch["n"] = 0
            btn_parse.config(text="⏳ 解析中…", state="disabled")
            status.config(text="⏳ 正在抓取文章页…", foreground="#1d4ed8")
            # 数据表里放一行占位，让"有反应"这件事在结果区也看得见
            for i in tv.get_children():
                tv.delete(i)
            tv.insert("", "end", values=("…", "正在抓取文章并解析视频，请稍等…", "—"),
                      tags=("busy",))
            tv.tag_configure("busy", foreground="#2563eb")
            try:
                prog.pack(side="left", fill="x", expand=True, padx=(10, 10))
                prog.start(12)
            except Exception:
                pass

            def _tick():
                _watch["n"] += 1
                n = _watch["n"]
                try:
                    if n <= 30:
                        status.config(
                            text="⏳ 正在抓取文章页…已 %d 秒（大文章约 10-30 秒）" % n,
                            foreground="#1d4ed8")
                    else:
                        status.config(
                            text="⏳ 仍在抓取…已 %d 秒，网络较慢或文章很大，请再等等" % n,
                            foreground="#b45309")
                    _watch["id"] = self.root.after(1000, _tick)
                except Exception:
                    # 窗口已关闭 → 静默停止计时，别在控制台喷异常
                    _watch["id"] = None
            _tick()

        def _watch_stop():
            """解析结束（成功/失败）→ 全部复原。"""
            if _watch["id"]:
                try:
                    self.root.after_cancel(_watch["id"])
                except Exception:
                    pass
                _watch["id"] = None
            try:
                prog.stop()
                prog.pack_forget()
            except Exception:
                pass
            try:
                btn_parse.config(text="解析并加入清单", state="normal")
            except Exception:
                pass


        def _do_paste():
            try:
                s = self.root.clipboard_get()
                if s and s.strip():
                    url_var.set(s.strip())
                    status.config(text="已粘贴链接，点「解析并加入清单」")
            except Exception:
                status.config(text="剪贴板里没有文本")

        def _do_parse():
            u = url_var.get().strip()
            if not u:
                status.config(text="请先粘贴公众号文章链接")
                return
            if not mpmod.is_mp_article_url(u):
                status.config(text="✗ 这不是公众号文章链接（应形如 "
                                    "https://mp.weixin.qq.com/s/xxxxx）")
                return
            # ★ v2.2.3：三条可见反馈（按钮文字+表格占位+进度条秒数）
            _watch_start()

            def _work():
                try:
                    h = mpmod.fetch_article(u)
                    title = mpmod.article_title(h)
                    vids = mpmod.parse_article(h)
                except Exception as e:                   # noqa: BLE001
                    self.push_event(("mp_parse_done", None, None,
                                     f"✗ 解析失败：{type(e).__name__}: {e}", u))
                    return
                self.push_event(("mp_parse_done", vids, title, "", u))

            import threading
            threading.Thread(target=_work, daemon=True).start()

        def _on_parse_done(vids, title, err, article_url=""):
            _watch_stop()          # ★ 复原按钮文字 + 隐藏进度条 + 停计时
            if err:
                status.config(text=err, foreground="#b91c1c")
                for i in tv.get_children():
                    tv.delete(i)
                return
            if not vids:
                status.config(text="✗ 没解析到视频。可能原因：文章里没有视频、"
                                   "需要登录/付费、或链接已失效。",
                              foreground="#b91c1c")
                for i in tv.get_children():
                    tv.delete(i)
                return
            # 清空预览表
            for i in tv.get_children():
                tv.delete(i)
            added = 0
            multi = len(vids) > 1
            for i, v in enumerate(vids, 1):
                qmap = {lbl: u2 for _f, u2, lbl in v.renditions}
                labels = [lbl for _f, _u, lbl in v.renditions]
                best = labels[-1] if labels else ""
                tv.insert("", "end", values=(
                    i, v.vid, "、".join(labels) or "未知"))
                # ★ 写入主清单（platform=公众号）
                rec = Record(
                    id=f"mp{int(time.time()*1000)%10**9}{i}{uuid.uuid4().hex[:4]}",
                    title=(title or "公众号视频") + (f" #{i}" if multi else ""),
                    url=v.url, decode_key="", size=0,
                    source="公众号解析", created=time.strftime("%Y-%m-%d %H:%M:%S"),
                    status="waiting", platform="公众号",
                    video_id=v.vid, seq=self._next_seq(),
                    renditions=[{"url": u2, "label": lbl, "size": 0}
                                for _f, u2, lbl in v.renditions],
                    quality_note=("、".join(labels) or ""))
                # ★ v2.0.19：公众号视频不占用视频号的档位名额 —— 这一点已在
                #   RecordStore.is_full() / _trim_to_limit() 里统一处理
                #   （只统计 platform=="视频号" 的记录），此处直接入库即可。
                if self.store.add(rec):
                    self._add_row(rec)
                    added += 1
            # 若当前在筛选视图，重绘以保持一致
            if getattr(self, "_platform_filter", ""):
                self._render_filtered_tree()
            self._dirty = True
            self._force_save()
            self._update_status_bar()
            status.config(text=f"✅ 解析到 {len(vids)} 个视频，"
                               f"新加入主清单 {added} 条"
                               + ("（已在清单里的自动跳过）" if added < len(vids)
                                  else ""))
            self.push_log("ok", f"📄 公众号：{title[:30]} → 加入 {added} 个视频"
                                f"（来源标记为「公众号」）")

        def _goto_main(plat):
            try:
                win.destroy()
            except Exception:
                pass
            self._filter_by_platform(plat)
            try:
                self.root.deiconify()
                self.root.lift()
            except Exception:
                pass

        def _handle(item):
            kind = item[0] if item else ""
            if kind == "mp_parse_done":
                _on_parse_done(item[1], item[2], item[3],
                               item[4] if len(item) > 4 else "")
                return True
            return False

        self._mp_event_handler = _handle

        def _on_close():
            try:
                self._mp_event_handler = None
            except Exception:
                pass
            try:
                win.destroy()
            except Exception:
                pass
        win.protocol("WM_DELETE_WINDOW", _on_close)

        ent.focus_set()
        self.push_log("ok", "📄 公众号窗口已打开：粘贴文章链接 → 解析 → "
                            "视频会进入主清单（来源列标为「公众号」）")

    def _hook_watchdog(self):
        """钩子存活看门狗：视频正在播放（206 流经过代理）但长时间收不到
        任何钩子数据（心跳/数据）→ 页面大概率已重载/被回收、钩子丢失，
        捕获处于静默停摆 → 打醒目日志引导用户重新进入页面，替代以前
        "无日志、只能靠重启引擎碰运气"的状态。"""
        eng = self.engine
        if not eng.running:
            self._hook_warned = False
            return
        a = self.addon
        now = time.time()
        bridge_age = now - a.last_bridge_ts if a.last_bridge_ts else 1e9
        stream_age = now - a.last_stream_ts if a.last_stream_ts else 1e9
        streaming = stream_age < 90  # 90s 内有视频流 = 用户正在播放
        # ★ v3.4.12：原来只要「有流 + 从没收到钩子」就立刻报「90 秒以上没钩子」，
        #   而 bridge_age 在从未收到时是 1e9 → **启动后刚有流就报**（用户 11-23 日志
        #   21:38:10 启动、21:38:27 就报「90 秒以上」，其实只过了 17 秒）。
        #   客户被这句不存在的「90 秒」催着重启，白折腾。现改为：流持续 90 秒
        #   仍无钩子才报，文案和时间才一致。
        if streaming:
            if not getattr(self, "_play_started", 0.0):
                self._play_started = now
        else:
            self._play_started = 0.0
        _played_for = (now - self._play_started) if self._play_started else 0.0
        if (streaming and bridge_age > 90 and _played_for > 90
                and not self._hook_warned):
            self._hook_warned = True
            self.push_log(
                "warn",
                "⚠️ 视频在播放，但连续 90 秒没有收到视频号页面的钩子数据"
                "——页面里没有捕获钩子（多半是页面从本地缓存加载的，"
                "或钩子被页面刷新/回收）。\n"
                "处理：「完全关闭视频号窗口」再重新打开（右上角 ×，不是最小化），"
                "让页面重新走网络加载、代理自动注入钩子；\n"
                "新版会自动把缓存页面改成重新加载，日志里会看到"
                "「🧩 视频号页面命中本地缓存 → 已改为强制重新加载」。")
        if not streaming or bridge_age < 90:
            self._hook_warned = False
        # ★ v2.0.19「零流量」主动诊断：启动嗅探 60s 后仍无任何流量经过代理。
        # 依据 2026-10-17 真实日志（用户 4 次重试、页面注入 0 次 / 流活动 无）：
        # 客户只会看到"软件没反应"，却不知道是流量压根没走代理。
        # 这里直接给出可操作的原因清单，减少客服往返。
        self._diagnose_no_traffic(now, a)
        # 周期性心跳日志（60s 一条）：引擎/钩子健康状态可追溯
        if now - self._last_hb_log >= 60:
            self._last_hb_log = now

            def _age(t):
                return "无" if not t else f"{int(now - t)}s前"

            batch_txt = ""
            if a.batch_mode:
                batch_txt = (f" | 批量 {_age(a.last_batch_ts)}"
                             f"·新增{a.batch_count}条")
            # ★ v2.0.18：批量「已停」且久无新捕获 → 明确提示可操作原因。
            # 这是客户最常遇到的"清单不动"场景：视频号窗口失焦 → 页面拿不到
            # 滚动授权 → 不再翻页。日志必须说清怎么办，不能让客户干等。
            stall_txt = ""
            if a.batch_mode and a.last_batch_ts and now - a.last_batch_ts > 60:
                idle = now - (a.last_capture_ts or a.last_batch_ts)
                if idle > 60:
                    stall_txt = (
                        f"\n⚠ 批量已停 {int(now - a.last_batch_ts)}s"
                        f" 且 {int(idle)}s 无新捕获 —— 若视频号列表还在翻但清单不增，"
                        "请【点一下视频号窗口】让它重新获得焦点（自动翻页需要焦点）；"
                        "仍不行则点「停止批量」再「开始批量」。")
            self.push_log(
                "info",
                f"💓 嗅探运行中 | 钩子数据 {_age(a.last_bridge_ts)} "
                f"(心跳×{a.hb_count} / 数据×{a.bridge_count}) | "
                f"流活动 {_age(a.last_stream_ts)} | "
                f"连接×{getattr(a, 'conn_count', 0)}/隧道×{getattr(a, 'connect_count', 0)} | "
                f"循环延迟 {a.loop_delay_ms}ms | "
                f"页面注入 {a.bridge_hooked_pages} 次 | 捕获 {a.capture_count} 个"
                f"{batch_txt}{stall_txt}")

    def _poll(self):
        # ★ P64-④：整个泵体包在 try/finally 里，**finally 一定重新排期**。
        #   原来 `_handle_event` 只兜住已知事件类型，一旦在别处（状态栏刷新、
        #   看门狗、某个新事件分支）抛一次异常，`after(...)` 就再也排不上 →
        #   事件泵永久停摆：捕获不显示、下载进度不动、日志不再刷新，
        #   表面看像"程序卡了"，其实线程都活着。这类故障极难自查。
        try:
            try:
                while True:
                    lvl, msg = self.log_q.get_nowait()
                    self._append_log(lvl, msg)
            except queue.Empty:
                pass
            try:
                while True:
                    self._handle_event(self.ui_q.get_nowait())
            except queue.Empty:
                pass
            # 落盘节流（v2.0.17）：至尊 records.json 可达 13MB，每 300ms 全量
            # 重写会造成 I/O 抖动。改为最多每 SAVE_MIN_INTERVAL 秒一次；退出/上限
            # 变更/Done 等关键点仍会强制落盘（见 _force_save）。
            if self._dirty and (time.time() - self._last_save) >= self.SAVE_MIN_INTERVAL:
                self._force_save()
            self._hook_watchdog()
            self._update_status_bar()
        except Exception as e:                     # noqa: BLE001
            try:
                logger.warn(f"UI 事件泵单轮异常（已继续）：{type(e).__name__}: {e}")
            except Exception:                      # noqa: BLE001
                pass
        finally:
            self.root.after(self.POLL_MS, self._poll)

    def _force_save(self):
        """立即落盘（原子写）。失败不抛异常——落盘失败不能影响界面。"""
        self._last_save = time.time()
        self._dirty = False
        self.store.save()

    # ---------------- 退出 ----------------
    def _on_close(self):
        if self.engine.running:
            if not mb.askyesno("退出确认",
                                       "嗅探引擎正在运行。\n停止嗅探（并恢复系统代理）并退出？"):
                return
            self.btn_engine.config(state="disabled", text="退出中…")
            self.engine.stop()
        # ★ v2.0.19：先停水印循环，避免窗口销毁后 tick 继续跑
        try:
            if getattr(self, "_wm_after_id", None):
                self.root.after_cancel(self._wm_after_id)
                self._wm_after_id = None
            if getattr(self, "_wm_win", None) is not None:
                self._wm_win.destroy()
                self._wm_win = None
        except Exception:
            pass
        self.cfg.save()
        self.store.save()   # 退出强制落盘（节流窗口内也要写）
        self.root.destroy()

    def run(self):
        # 启动时按授权决定点赞列是否解锁
        try:
            self._like_stats_ok = self._has_like_stats()
            self._refresh_like_column()
        except Exception:
            pass
        # ★ v2.3.0：启动授权码吊销校验（方案 B）
        #   作废后客户端才会知道 → 立即降档 + 停下载 + 醒目提示
        try:
            self._start_revoke_watch()
        except Exception as _e:                     # noqa: BLE001
            self.push_log("warn", f"吊销校验启动失败（不影响使用）：{_e}")
        self.push_log("info", "欢迎使用 sphdl 视频号下载器")
        self.push_log("info", "① 点『启动嗅探』→ 打开微信视频号播放视频")
        # ★ v2.2.9：这句必须跟着实际开关状态说，不能硬编码
        #
        #   客户报障（2026-10-23）：「2.2.8 当前启动了『自动下载』为何没有自动下载」
        #   查下来自动下载其实是好的，问题在于**启动日志无论开关状态都写
        #   「不会自动下载」** —— 用户看到这句就以为开关没生效，
        #   后面真出了别的问题也归因到"自动下载坏了"。
        #   顺带把「自动下载」的真实状态明确打出来，便于排查。
        if getattr(self.addon, "auto_download", False):
            self.push_log(
                "info",
                "② 视频被捕获后进入列表并「自动下载」（当前自动下载已开启）")
            self.push_log("ok", "⚙ 自动下载状态：开启（可在按钮处随时关闭）")
        else:
            self.push_log(
                "info",
                "② 视频被捕获后进入列表（状态=待下载，不会自动下载）")
            self.push_log("info", "⚙ 自动下载状态：关闭（需要它请点亮「自动下载」按钮）")
        self.push_log("info", "③ 选中要下载的视频（可多选）→ 点『⬇ 下载选中』或双击该行")
        self.root.mainloop()


def main():
    # Windows 单实例：命名互斥量。防止重复启动多个 GUI
    # 抢同一个 8899 端口 / 反复改写系统代理。
    if platform.system().lower() == "windows":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        mutex = kernel32.CreateMutexW(None, False, "Local\\sphdl_single_instance")
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(mutex)
            root = tk.Tk()
            root.withdraw()
            mb.showwarning(
                "已在运行",
                "sphdl 已经在运行中。\n请找到已有窗口继续使用，不要重复启动多个实例。")
            root.destroy()
            return
        # 句柄须存活至进程结束（GC 回收会提前释放互斥量）
        globals()["_SINGLE_INSTANCE_MUTEX"] = mutex
    App().run()


if __name__ == "__main__":
    main()
