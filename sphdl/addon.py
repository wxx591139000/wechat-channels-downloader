"""
mitmproxy 嗅探插件。四种嗅探策略（并行生效，哪个先抓到用哪个）：

  ① JS 回调模式：向微信 web 视频号的 JS 注入钩子，
     前端播放视频时把 objectDesc POST 到 wxapp.tc.qq.com/res-downloader/wechat，
     我们拦截该请求拿到 url + decode_key。（ThinkerWen 方案，依赖注入成功）
  ② API 直嗅模式：直接扫描所有 *.qq.com 的 JSON 响应，递归查找
     object_desc/objectDesc 节点——无需注入，对微信版本变化更鲁棒。
  ③ JS 注入：钩子注入器（服务于 ①）。
  ④ bridge 钩子（2.7 方案）：往 channels.weixin.qq.com 的 HTML 页面注入
     WeixinJSBridge.invoke 包装器，把每次 bridge 调用的参数+回调结果
     POST 回代理本身（/__sphdl/bridge），request() 钩子截获解析。
     专治 PC 微信内置视频号：页面 HTML 走网络（可注入），但 objectDesc
     经原生 bridge IPC 返回（②看不见），必须靠 JS 钩子在页面内截获。
"""
import json
import queue as _queue
import re
import threading as _threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from mitmproxy import http
from mitmproxy import tls as _tls

from . import config
from . import liteapp
from . import shared
from .dedup import (PREFIX_MD5, PREFIX_NONCE, PREFIX_OID, PREFIX_URL,
                    aliases_of, is_known_in, legacy_key, short_id)
from .entities import VideoData
from .logger import logger
from .parser import (extract_from_object_desc, iter_object_descs,
                     iter_object_desc_entries, extract_comments)
from .util import mask_url, describe_capture

# ★ v3.4.11：单条请求耗时多少算「链路卡」。
#   取 3000ms —— 视频号页面首屏请求正常 100~600ms；超过 3 秒的请求
#   播放器基本已经放弃（客户 v3.4.10 的实测是 11294ms）。
SLOW_MS = 3000
# 慢流最多记多少个域名样本（防止刷屏）
_SLOW_HOSTS_MAX = 40

# ④ 注入到 HTML 的 JS：包装 WeixinJSBridge.invoke，
#    每次调用的参数与回调结果 POST 到本机代理（addon request() 截获）。
_BRIDGE_JS_TEMPLATE = """
<script>
(function () {
  if (window.__sphdl_hooked) { return; }
  window.__sphdl_hooked = true;
  function safeStr(v) {
    try { return JSON.stringify(v); } catch (e) { return String(v); }
  }
  function send(payload) {
    try {
      if (payload.length > 5000000) { return; }
      fetch("http://127.0.0.1:__PORT__/__sphdl/bridge", {
        method: "POST",
        mode: "no-cors",
        headers: { "Content-Type": "text/plain;charset=UTF-8" },
        body: payload
      });
    } catch (e) {}
  }
  function wrap() {
    var w = window;
    var bridge = w.WeixinJSBridge;
    if (!bridge || typeof bridge.invoke !== "function" || bridge.__sphdl_wrapped) { return; }
    bridge.__sphdl_wrapped = true;
    var orig = bridge.invoke;
    bridge.invoke = function (name, args, cb) {
      var a = Array.prototype.slice.call(arguments);
      if (typeof a[2] === "function") {
        var origCb = a[2];
        a[2] = function () {
          try {
            var result = arguments.length === 1 ? arguments[0] : Array.prototype.slice.call(arguments);
            var payload = JSON.stringify({
              url: w.location.href,
              cmdName: name,
              arguments: safeStr(args || {}),
              result: safeStr(result)
            });
            send(payload);
          } catch (e) {}
          return origCb.apply(this, arguments);
        };
      }
      return orig.apply(bridge, a);
    };
    send(JSON.stringify({ url: w.location.href, hb: 1 }));  // 握手：代理确认钩子存活
  }
  // 看门狗：微信可能重建 WeixinJSBridge 对象（页面重载/渲染进程回收后
  // 新 JS 上下文没有钩子 → 捕获静默停摆）。每 5s 检查一次并补包；
  // 钩子存活时每 5s 发一次心跳，代理端据此判断钩子页面是否仍存活。
  setInterval(function () {
    try {
      if (window.WeixinJSBridge && !window.WeixinJSBridge.__sphdl_wrapped) { wrap(); }
      else if (window.WeixinJSBridge && window.WeixinJSBridge.__sphdl_wrapped) {
        send(JSON.stringify({ url: window.location.href, hb: 1 }));
      }
    } catch (e) {}
  }, 5000);
  if (window.WeixinJSBridge) { wrap(); }
  else {
    var t = 0;
    var timer = setInterval(function () {
      t += 100;
      if (window.WeixinJSBridge) { clearInterval(timer); wrap(); }
      else if (t > 20000) { clearInterval(timer); }
    }, 100);
  }
})();

// ⚡ 批量拉取驱动（v2.0.11）：常驻页面，轮询代理批量状态。
// 只滚动"当前选中"的视频号窗口（代理按最近获得焦点的页面判定）；
// 即使被 Excel 等窗口遮挡也持续滚动，直到点「停止拉取」或拉到底。
(function () {
  if (window.__sphdl_batch_driver) { return; }
  window.__sphdl_batch_driver = true;
  var pageId = (Math.random() * 1e9).toString(36);
  var rounds = 0, stable = 0, maxH = 0, done = false, doneAt = 0;
  var pageActive = false;   // 本页最近是否获得过焦点（焦点事件跟踪）
  // 复位「滚动进度」但**不清 done**：用于"未授权滚动"时避免误判到底
  // （v2.0.18 修复：原来 resetState 连 done 一起清，配合失焦会永久停摆）
  function resetProgress() { rounds = 0; stable = 0; }
  function resetState() { rounds = 0; stable = 0; maxH = 0; done = false; doneAt = 0; }
  try {
    window.addEventListener("focus", function () { pageActive = true; });
    window.addEventListener("pointerdown", function () { pageActive = true; });
    window.addEventListener("blur", function () { pageActive = false; });
  } catch (e) {}
  function post(o) {
    try {
      fetch("http://127.0.0.1:__PORT__/__sphdl/batch", {
        method: "POST", mode: "no-cors", body: JSON.stringify(o)
      });
    } catch (e) {}
  }
  function scrollable() {
    var d = document.scrollingElement || document.documentElement;
    if (d && d.scrollHeight - d.scrollTop - d.clientHeight > 80) { return d; }
    var els = document.querySelectorAll('div,main,section,ul');
    var best = null, bs = 0;
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.scrollHeight > el.clientHeight + 150 && el.scrollHeight > bs) {
        bs = el.scrollHeight; best = el;
      }
    }
    return best || d;
  }
  function doScroll() {
    var el = scrollable();
    if (!el) { return {h:0,t:0,c:0}; }
    var isDoc = (el === document.scrollingElement || el === document.documentElement);
    if (isDoc) { window.scrollTo(0, el.scrollHeight); }
    else { el.scrollTop = el.scrollHeight; }
    try {
      if (el.dispatchEvent) {
        el.dispatchEvent(new WheelEvent("wheel", {deltaY: 800, bubbles: true, cancelable: true}));
      }
    } catch (e) {}
    return {h: el.scrollHeight || 0, t: el.scrollTop || 0, c: el.clientHeight || 0};
  }
  setInterval(function () {
    try {
      fetch("http://127.0.0.1:__PORT__/__sphdl/batch?status=1&id=" + pageId
            + "&f=" + (pageActive ? "1" : "0") + "&h=" + maxH, {
        method: "GET", mode: "cors", cache: "no-store"
      }).then(function (r) { return r.text(); }).then(function (t) {
        // 响应格式：'1' = 授权滚动；'0' = 未授权。
        // '1' 开头带 'r' 表示代理侧捕获数有增长（列表还有内容，要求续跑）。
        var on = !!(t && t.charAt(0) === "1");
        var grew = !!(t && t.indexOf("r") > 0);
        if (!on) {
          // 未授权滚动（本页失焦 / 非被选中页）——v2.0.18 修复：
          // ① 只复位滚动进度，**不清 done**（避免"到底了"被失焦抹掉）
          // ② 绝不把它当成"已到底"的证据（原来会因此永久停摆）
          resetProgress();
          return;
        }
        if (done) {
          // 已判定"到底"。若代理侧又有新捕获（grew），说明没到底 → 自动续跑；
          // 否则等 done 宽限期过后也自动再试一轮，绝不永久停摆。
          var waited = Date.now() - doneAt;
          if (grew || waited > 20000) {
            done = false; doneAt = 0; stable = 0; rounds = 0;
          } else {
            return;
          }
        }
        rounds++;
        var r = doScroll();
        if (r.h > maxH + 10) { maxH = r.h; stable = 0; }
        else if (r.h > 0 && r.t >= r.h - r.c - 60) { stable++; }
        else { stable = 0; }
        // 到底判定放宽：50s 无新增内容（原 30s，虚拟列表懒加载易误判）
        if (rounds > 240 || stable >= 20) {
          done = true; doneAt = Date.now();
          post({batch_done: 1, rounds: rounds, maxHeight: maxH});
        } else {
          post({batch: 1, rounds: rounds});
        }
      }).catch(function () {});
    } catch (e) {}
  }, 2500);
})();
</script>
"""

# 自然捕获（v2.0.7）：列表数据不再整页入库，播放到哪条才捕获哪条。
#  - 列表 payload 的 objectDesc 全部缓存为"候选"（不显示、不下载）
#  - 播放器请求某条视频的流/封面（stodownload URL 含同 encfilekey）→ 命中，
#    捕获"当前播放 + 紧随其后的 LOOKAHEAD 条"
#  - 新列表数据的前 ANCHOR 条作为"当前浏览锚点"先行入列（可见反馈）
_EFK_RE = re.compile(r"encfilekey=([A-Za-z0-9_\-]+)")


def _extract_encfilekey(url: str) -> str:
    m = _EFK_RE.search(url or "")
    return m.group(1) if m else ""


def _scan_stat_hits(obj, limit: int = 15) -> list:
    """扫出 payload 里像统计数的字段路径（诊断用，容错、不抛异常）。

    复用 parser.stat_schema_report 的判据（键名含 like/forward/share/
    fav/comment/count/num/stat/praise/digg/rec/thumb/view/play/collect）。
    """
    try:
        from .parser import stat_schema_report
        return stat_schema_report(obj, limit=limit)
    except Exception:
        return []


class SphAddon:
    # ★ v2.2.4：只拦截微信域名，其余流量**原样透传**（不 MITM）
    #
    #   客户报障（2026-10-23）：
    #     「启动嗅探后，优酷播不了，视频号也提示
    #      『暂无法观看此视频，可尝试切换网络或检查是否配置了代理』」
    #     关闭嗅探后两者都恢复正常 → 确认是代理的问题。
    #
    #   根因两条叠加：
    #     ① mitmproxy 拦截**全系统**流量。视频类大流量走 MITM 后
    #        握手/流式播放容易中断（优酷、视频号都是重视频站点）。
    #     ② 本机 IPv6 不通，但微信域名有 AAAA 记录，
    #        mitmproxy 连 IPv6 卡死（直连有 Happy Eyeballs 会自动回退）。
    #
    #   修法：
    #     · 本类新增 tls_clienthello：非微信域名 → ignore_connection（裸 TCP 隧道，
    #       证书透传，等同没装代理）→ 优酷/浏览器/其他 App 完全不受影响。
    #     · `sphdl/netfix.py`：IPv6 不通时让 getaddrinfo 只回 IPv4。
    #
    #   ★ 白名单只放**本工具真的要抓**的域名，别图省事写 "qq.com" ——
    #     那会把腾讯视频(v.qq.com)也拦进来，同样会播不了。
    INTERCEPT_HOST_PATTERNS = (
        r"(^|\.)weixin\.qq\.com$",        # mp./channels./open.weixin.qq.com
        r"(^|\.)wx\.qq\.com$",            # res.wx.qq.com 等
        r"(^|\.)qpic\.cn$",               # mmbiz.qpic.cn / mpvideo.qpic.cn
        r"(^|\.)weixin\.com$",
        r"(^|\.)weixinbridge\.com$",
        r"(^|\.)tc\.qq\.com$",            # wxapp.tc.qq.com（钩子回传）
        r"^finder\.video\.qq\.com$",      # 视频号视频 CDN
        r"(^|\.)wxqcloud\.qq\.com$",
        r"(^|\.)qlogo\.cn$",              # 头像
        # ★★★ v2.2.15：整个 qq.com 都拦（评论等接口散落在各个子域）
        #
        #   客户反馈（2026-10-23）：「有些视频我看有评论，但工具里显示没拉到」
        #   根因：我们的拦截白名单只有 9 条，而视频号的**评论接口**
        #   散落在 wxa.wxs.qq.com / mmfinder.qq.com / finder.qq.com /
        #   wxis.qq.com / wss.qq.com ... 这些都不在白名单里 →
        #   tls_clienthello 直接把连接**裸透传**，一个字节都看不到。
        #   评论区能显示多少，取决于评论接口恰好走没走白名单 → 时好时坏。
        r"(^|\.)qq\.com$",
        r"(^|\.)gtimg\.cn$",              # 微信图片 CDN（体量小）
        # ★★★ v2.7.6：小程序（短剧）相关域名 —— 实测客户播放「绿泡泡短剧」时
        #   日志出现 `33wozf743525a.vodpreview.wxamedia.com` 但被**透传**，
        #   一个字节都看不到。wxamedia 是小程序视频 CDN（wxa = 微信小程序）。
        r"(^|\.)wxamedia\.com$",         # 小程序视频 CDN（含 vodpreview）
        r"(^|\.)qq\.com\.cn$",           # ★ 小程序 COS（实测 wxaintpcos.wxqcloud.qq.com.cn 被透传）
        r"(^|\.)servicewechat\.com$",    # 小程序 API 网关
        r"(^|\.)wxs\.qq\.com$",          # 小程序接口（部分场景）
    )

    # ★ v2.2.15：这些重型媒体域名**不拦**（MITM 大流量视频会卡/断流）
    #   注：放 qq.com 之后判定，优先级更高。
    PASSTHROUGH_HOST_PATTERNS = (
        r"(^|\.)v\.qq\.com$",             # 腾讯视频（整站）
        # ★ 只排除腾讯视频 CDN 的 vv 子域，**不能写 video.qq.com 通配** ——
        #   那会把 finder.video.qq.com（视频号视频 CDN）一起透传掉，
        #   视频号就抓不到了（v2.2.15 自查时抓到的问题）。
        r"(^|\.)vv\.video\.qq\.com$",
        r"(^|\.)live\.qq\.com$",
        r"(^|\.)now\.qq\.com$",
    )

    def __init__(self, pipeline, on_capture=None, auto_download: bool = True,
                 allow_images: bool = False, allow_miniapp: bool = True):
        """auto_download=False 时（GUI 模式）：只捕获进列表，
        不自动提交下载队列，由用户点选后再下载。
        allow_images=False 时（v2.0.4「🖼 下载图片」开关关闭；
        **v2.0.19 起为默认值**）：图片不捕获、不显示、不下载——直接跳过
        （不占去重名额，重新开启后同一图片可再次被捕获）。

        allow_miniapp=False 时（v3.4.6「小程序短剧」独立授权）：小程序播放器的
        媒体流**不落盘、不建文件、不进清单** —— 这条产品线是独立售卖的，
        没买就不能白用。默认 True 只为兼容脚本/自检；GUI 必须显式传授权结果。"""
        self._intercept_re = [re.compile(p, re.I)
                              for p in self.INTERCEPT_HOST_PATTERNS]
        self._passthrough_re = [re.compile(p, re.I)
                                for p in self.PASSTHROUGH_HOST_PATTERNS]
        # 透传开关（诊断用：设为 False 可恢复"拦截全部"的旧行为）
        self.passthrough_others = True
        self._passthrough_logged = set()
        self.pipeline = pipeline
        self.on_capture = on_capture  # 可选回调 fn(vd, source)（GUI 用于更新列表）
        # ★ v3.4.4：重复命中回调 fn(vd, canonical_key)。
        #   旧版在 _handle 里判重后直接 return，GUI 收不到这次新报文 →
        #   列表里那条永远是第一次抓到的旧统计数。现在重复也通知 GUI 一次，
        #   由 GUI 把点赞/转发等累计数按 max 刷新（不插新行）。
        self.on_duplicate = None
        # ★ v2.7.8：小程序短剧
        # ★ v3.4.6：独立产品线闸门。False = 未授权 → _save_miniapp_media 直接返回
        self.allow_miniapp = bool(allow_miniapp)
        self._miniapp_denied_logged = False
        self.out_dir = None           # 下载根目录（GUI 按用户配置注入）
        self.on_miniapp = None        # 回调 fn(ep_id, path, size)（GUI 加入清单）
        # ★ v2.8.6：小程序短剧集号跨会话持久化
        #   问题（客户 2026-10-30）：从第 27 集开始播放，清单却显示第01/02/03集。
        #   根因：_miniapp_saved 每次启动重置为 0，与真实集数无关。
        #   小程序 URL 只含哈希、不含集号，拿不到真实剧集号，
        #   所以至少要做到：**接着上次的编号继续，不覆盖、不倒退**。
        self._mp_seq_file = None      # Path：序号状态文件（由 out_dir 推出）
        self._mp_seq = 0              # 已用到的最大序号
        # ★ v2.8.2：小程序短剧连播抓取（实测 2026-10-30）
        #   小程序一集播完会**自动跳下一集**，新视频必然重新请求 mp4
        #   → 只要一直挂着嗅探，"边播边存"就能连续抓完整季，无需任何额外操作。
        #   实测证据：第02集 10:12:35 → 第03集 10:12:45（仅隔 10 秒，
        #   客户未手动操作，是小程序自动跳的）。
        self.miniapp_saved_total = 0  # 累计保存集数（连播统计）
        # ★ v3.4.10：本次会话已落盘的集（幂等键）——防止同一集重复写盘/重复入清单
        self._mp_done = set()
        self.auto_download = auto_download
        self.allow_images = allow_images
        # ★ v3.4.16 裸流兜底：微信 4.2 起视频号首页/播放页是原生渲染（实测 0 次
        #   channels.weixin.qq.com 请求、注入 0 次），没有 HTML ⇒ 拿不到 object_desc。
        #   这条开关决定「只剩流可抓时，要不要把没标题的那条也收进清单」。
        #   GUI 里不做开关（用户要的就是"能抓到"），留属性是给测试与排障关掉用。
        self.bare_capture = True
        self._bare_seen = set()       # 已收过的裸流（encfilekey），去重
        self._bare_lock = _threading.Lock()
        # 可选 fn(vd)->bool：GUI 跨会话去重（records.json 已有该视频/链接则 True）。
        # 在自动下载提交前拦截，避免"列表去重跳过了、文件却重复下载"（v2.0.5 修复）
        self.duplicate_check = None
        # ★ v2.2.5：自动下载的授权门禁回调（GUI 传 self._has_download_license）。
        #   None = 不做校验（命令行/测试场景）；GUI 模式必须设置。
        self.license_check = None
        # ★ v2.2.11：bridge 全量诊断（定位评论等非视频数据走哪个 cmdName）
        self._bridge_diag = False
        self._bridge_diag_dir = None
        self._bridge_diag_seen = {}
        # ★ v2.2.12：评论抓取
        #   comments_enabled：总开关（GUI 可关，默认开）
        #   on_comments：GUI 回调 fn(video_key, comments, total) 把评论写进清单
        #   _cur_video_key：当前正在播放的视频标识（评论挂它身上）
        self.comments_enabled = True
        self.on_comments = None
        # ★ v2.2.16：由 GUI 注入 —— 给定一组候选 ID，返回该视频的记录键
        self.resolve_video_by_ids = None
        self._cur_video_key = ""
        self._comment_seen = {}       # video_key -> set(cid 或 content)，去重
        # ★ v2.2.16：全局 cid → video_key 归属表
        #   实测事故：72 条评论串到 3 个不同视频上（同一 cid 出现在多条记录）。
        #   根因：评论挂在「最后捕获的视频」，而不是 payload 自己所属的视频。
        #   兜底：一个 cid 只能属于一个视频，已归属的绝不重复挂到别处。
        self._cid_owner = {}
        # ★ v2.2.23：静默失败诊断计数器（"抓不到"看门狗用）
        self.stat_channels_hits = 0      # 微信域名请求数（含公众号等）
        self.stat_channels_page_hits = 0  # ★ v3.4.9：其中**视频号页面**（channels.*）
        self.stat_wx_other_hits = 0      # ★ v3.4.9：其余微信流量（公众号/埋点/CDN）
        self._wx_host_hits = {}          # ★ v3.4.9：微信域名命中次数（弹窗展示）
        self.stat_tls_fail = 0           # 微信域名连接/TLS 失败数
        self.stat_captured = 0           # 本次会话捕获到的视频数
        self.stat_comment_payloads = 0   # 收到的评论 payload 数
        self.stat_last_hit_ts = 0.0      # 最近一次微信页面请求时间
        # ★ v3.4.11：**连接级**统计 —— 补上「连上了但没走通」这一格
        #
        #   背景（2026-11-16 客户 v3.4.10 报障，日志见 tests/fixtures/）：
        #     · 代理自检 **通过**，但耗时 **11294ms**（正常 <1s）
        #     · 画面提示「已运行 60 秒，但没有任何流量经过代理」
        #     · 客户那边视频号 **打不开**（「暂无法观看此视频…」）
        #   这三条同时成立只有一种解释：**微信确实连了代理，但每条请求都卡在
        #   mitmproxy 连上游（IPv6 半通/劣化）**，最后超时。
        #   而旧统计只看「视频流 206 / 页面注入 / 捕获」——
        #   卡住的 CONNECT 三项都不计，于是把「连上了但全卡住」
        #   报成「没有流量经过代理」，把客户推向"重启微信"这条错误的路。
        #   → 现在 client_connected / http_connect 单独计数，慢流单独计时。
        self.conn_count = 0              # 客户端 TCP 连接到代理的次数
        self.connect_count = 0           # 其中 HTTPS 隧道（CONNECT）请求数
        self._conn_hosts = {}            # CONNECT 目标域名榜（弹窗展示，≤40）
        self.stat_upstream_err = 0       # 上游连接失败/超时次数（error 钩子，全量）
        self.stat_slow_flows = 0         # 完成但耗时 >SLOW_MS 的请求数
        self.stat_slowest_ms = 0         # 最慢一次请求耗时
        self.stat_slowest_host = ""      # 最慢那次的域名
        self._t0_meta_key = "sphdl_t0"   # flow.metadata 里的起始时间键
        self.seen = set()          # 兼容旧契约：canonical key = video_id 或 (url, decode_key)
        # ★ v3.4.4：别名索引 —— 同一条视频的 oid/md5/nonce/url 全部指到同一个
        #   canonical key。任一别名命中即判重（详见 sphdl/dedup.py）。
        #   _alias_owner: alias -> canonical；_owner_aliases: canonical -> set(alias)
        self._alias_owner = {}
        self._owner_aliases = {}
        self._dedup_logged = set()  # 已提示过的重复视频 key（同一视频只提示一次，防刷屏）
        self._multi_payload_logged = False  # 多视频 payload 诊断提示只打一次
        # ---- 自然捕获（v2.0.7）----
        self.natural_capture = True   # GUI「🎯 自然捕获」开关：False = 整页列表捕获
        self.ANCHOR = 2               # 新列表数据前几条先入列（当前浏览锚点）
        self.LOOKAHEAD = 2            # 播放命中后，紧随其后的几条一起捕获
        self.PENDING_CAP = 200        # 候选缓存上限
        # ★ v2.6.6：长视频（直播回放）整页全抓
        #   背景：博主的「直播回放」列表一个 payload 带 8 条，每条都有完整
        #   下载地址（file_size 2~3GB、video_play_len 1.8~7 小时）。
        #   但老逻辑只抓前 2 条 → 245 条回放要滑 122 次才抓完。
        #   现在：同一 payload 里**时长 ≥ 10 分钟**的全部入列（最多 60 条/页），
        #   短视频仍只抓 2 条 —— 避免推荐流把无关视频灌进列表。
        self.LONG_VIDEO_SEC = 600     # ≥10 分钟算长视频（回放/讲座）
        self.LONG_PER_PAGE_CAP = 60   # 单页最多补抓多少条长视频
        self.PENDING_EXPIRE = 1800    # 候选缓存过期（秒）
        self._pending = []            # [{efk, key, vd, ts, source}] 按列表顺序
        self._pending_lock = _threading.Lock()
        # ---- ⚡ 批量拉取（v2.0.8）----
        self.batch_mode = False       # GUI「⚡ 批量拉取」开关
        self.scroll_height = 0        # ★ v2.7.4 页面上报的 scrollHeight
        self.batch_done_at = 0.0      # ★ v2.7.5 JS 判定"到底"的时间戳
        self.batch_count = 0          # 批量期间新增捕获数
        self.rejected_count = 0       # 列表满档被 GUI 拒收（未加载）的视频数（v2.0.17）
        self._batch_active = False    # 页面滚动驱动是否在跑
        self._batch_seen_count = 0     # 上次下发续跑信号时的捕获计数（v2.0.18）
        self.last_batch_ts = 0.0      # 最近一次批量心跳
        self._batch_page = None       # 当前选中的视频号页面 id（最近获得焦点者）
        self.injected = False      # JS 是否已注入
        self.bridge_hooked_pages = 0  # ④ 已注入的 HTML 页面数
        # ★ v3.4.12：视频号页面 HTML 到底有没有"重新走网络"
        #   注入的前提是这条 HTML 响应有 body；webview 走缓存时服务器回 304
        #   （无 body）→ 注入没机会，但视频流照样走代理，表现为
        #   「有流量有播放、页面注入 0 次、捕获 0 个」。
        self.stat_bridge_html = 0      # 收到 text/html 的视频号页面数
        self.stat_bridge_refresh = 0   # 剥掉条件请求头、强制服务器回 200 的次数
        # ---- 钩子存活跟踪（防"捕获静默停摆"：页面重载/回收后钩子丢失，
        #      以前无任何日志，用户只能靠重启引擎碰运气恢复）----
        self.last_bridge_ts = 0.0  # 最近一次收到任何 bridge POST（含心跳）
        self.last_capture_ts = 0.0  # 最近一次成功捕获视频
        self.last_stream_ts = 0.0  # 最近一次视频流（206）经过代理
        self.bridge_count = 0      # 非心跳 bridge 数据条数
        self.hb_count = 0          # 心跳条数
        self.capture_count = 0     # 累计捕获数（含去重跳过前的命中）
        # ---- 解析卸载（v1.2.5）：request() 在事件循环上只做 O(1) 的事，
        #      json.loads + 递归扫描 + 字符串二次解码搬进独立工作线程
        #      （sphdl-parse）——无论 payload 多大、循环多忙，捕获链路
        #      都不可能再被本工具自己的代码堵死（24h+ 连续播放结构保证）
        self.loop_delay_ms = 0     # 事件循环延迟（引擎每 5s 自测，供心跳日志）
        self._parse_q = _queue.Queue()
        self._parse_worker = _threading.Thread(target=self._parse_worker_loop,
                                               name="sphdl-parse", daemon=True)
        self._parse_worker.start()
        self._seen_lock = _threading.Lock()  # seen 去重集：request 解析（worker 线程）
        #                                    与 response API 直嗅（事件循环线程）
        #                                    都会调 _handle，加锁防并发竞态
        self.media_regex = re.compile(r"get\s+media\(\)\{", re.MULTILINE)
        self.comment_regex = re.compile(
            r"async\s+finderGetCommentDetail\((\w+)\)\s*\{return(.*?)\s*\}\s*async",
            re.MULTILINE | re.DOTALL,
        )
        self.bridge_js = _BRIDGE_JS_TEMPLATE.replace("__PORT__", str(config.PROXY_PORT))
        self._bridge_port = config.PROXY_PORT  # 注入 JS 实际使用的端口（可被 set_bridge_port 覆盖）
        logger.ok("嗅探插件已就绪")

    def set_bridge_port(self, port: int):
        """引擎以非默认端口启动时重建注入 JS（否则钩子仍回传 8899，
        bridge 捕获会静默失效——2026-08-26 审查发现）。"""
        try:
            port = int(port)
        except (TypeError, ValueError):
            return
        if port != self._bridge_port:
            self.bridge_js = _BRIDGE_JS_TEMPLATE.replace("__PORT__", str(port))
            self._bridge_port = port
            logger.debug(f"bridge 钩子端口已更新为 {port}")

    def _dump_bridge_diag(self, body: bytes):
        """把一条 bridge 调用落盘（仅诊断模式）。

        输出：diag_bridge/bridge_calls.jsonl，每行一个调用，
        含 cmdName / arguments / result 的头部片段。
        同时把 cmdName 种类汇总打到日志（每种只打一次），
        跑一次就能看出「评论」是哪个 cmdName。
        """
        try:
            obj = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        cmd = obj.get("cmdName") or "(无 cmdName)"
        args = obj.get("arguments")
        res = obj.get("result")
        try:
            if self._bridge_diag_dir is None:
                base = Path(config.BASE_DIR) if hasattr(config, "BASE_DIR") else Path(".")
                d = base / "diag_bridge"
                d.mkdir(parents=True, exist_ok=True)
                self._bridge_diag_dir = d
            rec = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "cmd": cmd,
                "args_len": len(str(args)),
                "result_len": len(str(res)),
                "args_head": str(args)[:400],
                "result_head": str(res)[:1200],
                # ★ v2.5.3：扫描**完整请求体**里所有像统计数的字段。
                #   背景（2026-10-27）：客户报「点赞列全是「—」」，
                #   实测 objectDesc 里根本没有点赞字段（只有 video_play_len
                #   这类技术字段）→ 说明点赞数来自**另一个接口**。
                #   有了这个字段，扫一遍 bridge_calls.jsonl 就能定位是哪个
                #   cmdName 携带点赞数，不用再猜。
                "stat_hits": _scan_stat_hits(obj),
            }
            with (self._bridge_diag_dir / "bridge_calls.jsonl").open(
                    "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        # 每种 cmdName 只在日志里报一次，避免刷屏
        n = self._bridge_diag_seen.get(cmd, 0)
        self._bridge_diag_seen[cmd] = n + 1
        if n == 0:
            try:
                logger.info(
                    f"🔬 bridge诊断：新命令 {cmd} "
                    f"(args={len(str(args))}B result={len(str(res))}B)")
            except Exception:
                pass
        # ★ v2.5.3：只要某条命令带疑似统计字段，立刻打一条显眼日志
        #   （客户报「点赞列全是—」，需要定位点赞数到底来自哪个接口）
        try:
            _hits = _scan_stat_hits(obj, limit=6)
            if _hits:
                seen = getattr(self, "_stat_cmd_logged", None)
                if seen is None:
                    self._stat_cmd_logged = set()
                    seen = self._stat_cmd_logged
                if cmd not in seen:
                    seen.add(cmd)
                    logger.info(
                        f"📊 【找到疑似统计字段】cmdName={cmd} → "
                        + " ｜ ".join(_hits))
        except Exception:
            pass

    def _diag_on(self) -> bool:
        """诊断开关是否开启（★动态读取，改文件即时生效，不用重启）。

        v2.6.5：原来 `_bridge_diag` 在 GUI 初始化时读一次，
        客户每次都要重启程序才能开/关诊断 —— 实测太折腾。
        这里按 3 秒 TTL 重新读开关文件，兼顾即时性与开销。
        """
        now = time.time()
        cached = getattr(self, "_diag_cache", None)
        if cached and now - cached[0] < 3.0:
            return cached[1]
        try:
            base = Path(config.BASE_DIR) if hasattr(config, "BASE_DIR") else Path(".")
            on = (base / "开启原始数据记录.txt").exists()
        except Exception:
            on = False
        self._diag_cache = (now, on)
        return on

    def _dump_full_body(self, body: bytes):
        """把含 objectDesc 的完整 bridge body 存一份（仅诊断模式，v2.5.4）。

        目的：看清 objectDesc **之外**的兄弟字段里有没有点赞/转发数。

        落盘：diag_full_body/<时间戳>_<字节数>.json（最多 20 个，超了不写）
        日志：每条打一行「顶层字段 + 疑似统计字段」，一眼定位。
        """
        try:
            if len(body) > 4 * 1024 * 1024:      # 超大 body 跳过
                return
            base = Path(config.BASE_DIR) if hasattr(config, "BASE_DIR") else Path(".")
            d = base / "diag_full_body"
            if not d.exists():
                d.mkdir(parents=True, exist_ok=True)
            if len(list(d.glob("*.json"))) >= 20:
                return
            # 先看结构（诊断要的是字段名，不是内容）
            try:
                obj = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                obj = None
            keys = list(obj.keys())[:12] if isinstance(obj, dict) else []
            hits = _scan_stat_hits(obj, limit=20) if isinstance(obj, dict) else []
            fn = d / f"{time.strftime('%H%M%S')}_{len(body)}.json"
            fn.write_bytes(body)
            if not getattr(self, "_full_body_logged", False):
                self._full_body_logged = True
                logger.info(
                    f"🧾 完整body已存 {fn.name}｜顶层字段={keys}")
                if hits:
                    logger.info("📊 完整body里的疑似统计字段："
                                + " ｜ ".join(hits[:12]))
                else:
                    logger.info("📊 完整body里也没扫到像统计数的字段"
                                "（点赞可能来自别的接口，需再抓）")
        except Exception:
            pass

    # ---------- ⓿ TLS 握手前：非微信域名一律裸透传（v2.2.4）----------
    def tls_clienthello(self, data: _tls.ClientHelloData):
        """在 MITM 接管 TLS 之前决定「拦还是透」。

        ★ 为什么必须有（2026-10-23 客户报障）：
          启动嗅探后优酷播不了、视频号提示「检查是否配置了代理」，
          关掉嗅探就都好了 —— 是 mitmproxy 把**全系统**流量都 MITM 了。
          视频类大流量走 MITM 很容易中断（握手/分片/长连接都可能踩坑）。

        做法：只有白名单里的微信域名才 MITM；
        其余（优酷、B站、浏览器、其他 App）设 `ignore_connection = True`
        → mitmproxy 退化成裸 TCP 隧道，证书不替换、不解析内容，
        对客户端来说「等于没装代理」。

        ★ 这个钩子只在 CONNECT/TLS 阶段触发，O(1) 正则匹配，不阻塞事件循环。
        """
        if not getattr(self, "passthrough_others", True):
            return
        host = (getattr(data, "client_hello", None)
                and getattr(data.client_hello, "sni", None)) or ""
        host = (host or "").strip().lower().rstrip(".")
        if not host:
            # 无 SNI（如直接用 IP 连）→ 不拦，避免把未知流量弄坏
            try:
                data.ignore_connection = True
            except Exception:
                pass
            return
        # ① 重型媒体一律透传（腾讯视频等，MITM 会卡）
        if any(rx.search(host) for rx in self._passthrough_re):
            try:
                data.ignore_connection = True
            except Exception:
                pass
            return
        # ② 微信生态域名 → 正常 MITM，继续嗅探
        if any(rx.search(host) for rx in self._intercept_re):
            return
        try:
            data.ignore_connection = True
        except Exception:
            pass
        # 每个域名只记一次，避免刷屏
        if host not in self._passthrough_logged and len(self._passthrough_logged) < 200:
            self._passthrough_logged.add(host)
            try:
                logger.debug(f"↪ 透传（不拦截）{host}")
            except Exception:
                pass

    # ---------- ★ v3.4.11 连接级探针（把「零流量」口径补真）----------
    def client_connected(self, client):
        """任何 TCP 连到代理的客户端都计一次 —— 包括还没发出请求就断开的。

        ★ 为什么不能用 request() 代替：客户报「零流量」时，我们真正要知道的是
          「微信到底连没连我们」。如果只剩 request() 计数，那么
          「连上了、但 CONNECT 卡在上游超时」会显示为 0，
          和「微信压根没连」在日志里长得一模一样，
          而这两者的解法完全相反（一个改网络，一个重启微信）。
        """
        try:
            self.conn_count += 1
        except Exception:                             # noqa: BLE001
            pass

    def http_connect(self, flow):
        """HTTPS 隧道请求（CONNECT host:443）—— 微信走代理的铁证。

        在 mitmproxy 里这个钩子早于建上游连接触发，所以
        **即使上游完全连不通**，这里也会留下计数。
        """
        try:
            self.connect_count += 1
            h = (flow.request.pretty_host or "").lower()
            c = self._conn_hosts
            if h and (h in c or len(c) < _SLOW_HOSTS_MAX):
                c[h] = c.get(h, 0) + 1
            # CONNECT 的耗时 = 「建隧道去上游」花了多久 —— IPv6 半通就卡在这一步，
            # 所以这里也要起始时刻（error() 会把差值记成慢流/最慢）。
            if flow.metadata is None:
                flow.metadata = {}
            flow.metadata[self._t0_meta_key] = time.time()
        except Exception:                             # noqa: BLE001
            pass

    def _note_latency(self, flow, t0_key=None):
        """记一条请求的耗时；超过 SLOW_MS 计入慢流统计（O(1)，异常全吞）。"""
        try:
            t0 = (flow.metadata or {}).get(t0_key or self._t0_meta_key)
            if not t0:
                return
            ms = int((time.time() - t0) * 1000)
            if ms > self.stat_slowest_ms:
                self.stat_slowest_ms = ms
                self.stat_slowest_host = (flow.request.pretty_host or "")[:80]
            if ms > SLOW_MS:
                self.stat_slow_flows += 1
        except Exception:                             # noqa: BLE001
            pass

    # ---------- ① JS 回调通道 + ④ bridge 钩子回传 ----------
    def request(self, flow: http.HTTPFlow):
        """运行在 mitmproxy asyncio 事件循环上 —— 只做 O(1) 的事，绝不阻塞！
        重解析（json.loads + 递归扫描 + 字符串二次解码）卸载到独立工作线程
        sphdl-parse（v1.2.5）：钩子 = 字节预检 + 回 OK + 入队，实测 5MB
        payload 钩子耗时 ~4ms。无论 payload 多大、循环多忙，捕获链路
        都不可能再被本工具自己的代码堵死（24h 连续播放需求）。"""
        req = flow.request
        # ★ v3.4.11：记起始时刻（O(1)），response()/error() 用差值算耗时，
        #   用于识别「代理收到了请求、但每条都要 10 秒」这种链路劣化。
        try:
            if flow.metadata is None:
                flow.metadata = {}
            flow.metadata[self._t0_meta_key] = time.time()
            # 客户端建连到发出请求的时间差 = 握手/排队耗时（也能暴露卡顿）
        except Exception:                             # noqa: BLE001
            pass
        # ★ v2.2.23：统计微信域名请求（供"抓不到"看门狗判断页面是否在活动）
        #
        # ★ v3.4.9（客户 2026-11-15 报障）：原来所有 *.qq.com 都算「视频号页面活动」，
        #   于是客户只在公众号/微信后台心跳时也会被告知「视频号在活动，但抓不到」，
        #   弹窗把人引向"重启微信、重开视频号"，白折腾一轮。
        #   现在拆成两条：**视频号页面**（channels.weixin.qq.com，注入只认它）
        #   与**其它微信流量**（mp.weixin.qq.com 埋点、地图定位、CDN…）。
        #   只有前者 >0 才谈得上"页面在活动"。
        try:
            _h = (req.pretty_host or "").lower()
            _is_wx = ("weixin.qq.com" in _h or "qq.com" in _h
                      or "weixinbridge.com" in _h)
            if _is_wx:
                self.stat_channels_hits += 1
                self.stat_last_hit_ts = time.time()
                if any(_h == b or _h.endswith("." + b)
                       for b in config.BRIDGE_HOOK_HOSTS):
                    self.stat_channels_page_hits += 1
                else:
                    self.stat_wx_other_hits += 1
                # 域名命中榜（弹窗给客户看，客服一眼定位"他到底在刷什么"）
                _cnt = self._wx_host_hits
                if _h in _cnt or len(_cnt) < 40:
                    _cnt[_h] = _cnt.get(_h, 0) + 1
        except Exception:
            pass
        # 顺带捕获微信 webview 的 UA：CDN 对含 MicroMessenger 的 UA 限速更宽，
        # 下载器复用（shared 同进程共享，无需回调）。
        if "wxhls" in req.host or req.host.endswith("wxapp.tc.qq.com") or "live" in req.host:
            ua = (req.headers.get("User-Agent") or "").strip()
            if "micromessenger" in ua.lower():
                shared.set_wechat_ua(ua)
        logger.debug(f"📡 → {req.method} {req.host}{mask_url(req.path)}")

        # ★ v3.4.12（用户 2026-11-23 报「3.4.11 抓不到」）：
        #   视频号窗口的 webview 会用 If-None-Match / If-Modified-Since 发**条件请求**，
        #   服务器回 304 —— 304 **没有 body**，我们就没有可改写的 HTML，
        #   钩子挂不上 → 页面里没有捕获通道；但视频流照样走代理
        #   （日志里 finder.video.qq.com 有流量），于是表现为
        #   「有流量 / 有播放 / 页面注入 0 次 / 捕获 0 个」，客户按提示重启微信也没用
        #   （缓存在，重开还是 304）。
        #   实测（tests/_probe_inject_v11.py）：同一路径不带条件头请求 → 200 + 注入成功，
        #   所以这里剥掉条件头，强制服务器回 200 全量页面 —— 钩子必然有地方落。
        if req.method == "GET":
            try:
                _bh = (req.pretty_host or "").lower()
                if any(_bh == b or _bh.endswith("." + b)
                       for b in config.BRIDGE_HOOK_HOSTS):
                    _stripped = False
                    for _hn in ("If-None-Match", "If-Modified-Since", "If-Range"):
                        if _hn in req.headers:
                            del req.headers[_hn]
                            _stripped = True
                    if _stripped:
                        self.stat_bridge_refresh += 1
                        logger.info(
                            "🧩 视频号页面命中本地缓存（条件请求）→ 已改为强制重新"
                            f"加载：{req.path[:60]}")
            except Exception:                        # noqa: BLE001
                pass

        # ★ v3.4.20：LiteApp（微信 4.2 的小程序渲染）两条口子 ——
        #   ① 注入运行时后，它会把 objectDesc POST 到这个**假路径**（挂在
        #      res.wx.qq.com 上，由我们直接 mock 回包，不再出网）；
        #   ② SDK 本身是 GET JS，剥掉条件头强制回源，才有 body 可追加钩子。
        #   为什么走 res.wx.qq.com 而不是 127.0.0.1：页面 origin 是 https，
        #   同源 https 资源最稳（上游同样做法），省掉混合内容/CORS 的坑。
        try:
            _lh = (req.pretty_host or "").lower()
            if liteapp.is_capture_request(_lh, req.path):
                _hdr = liteapp.cors_headers({"Content-Type": "text/plain"})
                if req.method == "OPTIONS":
                    flow.response = http.Response.make(204, b"", _hdr)
                    return
                _lb = req.content or b""
                flow.response = http.Response.make(200, b"OK", _hdr)
                if b'"kind":"status"' in _lb or b'"kind": "status"' in _lb:
                    logger.debug(f"🛰️ LiteApp 运行时状态: {_lb[:160]!r}")
                    return
                self._touch_bridge(hb=False)
                self._parse_q.put((_lb, "LiteApp钩子"))
                return
            if req.method == "GET" and liteapp.is_sdk_request(_lh, req.path):
                _stripped = False
                for _hn in ("If-None-Match", "If-Modified-Since", "If-Range"):
                    if _hn in req.headers:
                        del req.headers[_hn]
                        _stripped = True
                if _stripped:
                    logger.debug("🛰️ LiteApp SDK 命中条件请求 → 已强制回源，准备注入")
        except Exception:                            # noqa: BLE001
            pass

        is_js_callback = req.host.endswith(config.CALLBACK_HOST) and config.CALLBACK_PATH in req.path
        is_bridge = config.BRIDGE_CALLBACK_PATH in req.path
        is_batch = config.BATCH_CALLBACK_PATH in req.path
        if not (is_js_callback or is_bridge or is_batch):
            return
        # ⚡ 批量拉取心跳/完成回传（页面自动滚动驱动）
        if is_batch:
            if req.method == "OPTIONS":
                flow.response = http.Response.make(
                    204, b"", {
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                        "Access-Control-Allow-Headers": "*",
                    })
                return
            if req.method == "GET":
                # 状态轮询：页面驱动每 2.5s 请求一次，带 ?id=页ID&f=1|0
                #  f=1（本页有焦点）→ 设为"当前选中页"；只有选中页返回 1
                q = parse_qs(urlparse(req.path).query)
                pid = (q.get("id") or [""])[0]
                focused = (q.get("f") or [""])[0] == "1"
                # ★ v2.7.4：记录页面上报的 scrollHeight（h 参数）。
                #   判「到底」用它比「有没有新捕获」可靠得多：
                #   页面还在变长 = 还在加载；高度不再增长 = 真到底了。
                try:
                    _h = (q.get("h") or ["0"])[0]
                    self.scroll_height = int(_h)
                except Exception:
                    pass
                if self.batch_mode:
                    if focused and pid:
                        self._batch_page = pid
                    chosen = bool(self._batch_page) and pid == self._batch_page
                else:
                    self._batch_page = None
                    chosen = False
                # v2.0.18：把「上次查询之后是否有新捕获」作为续跑信号下发。
                # 页面据此判断"列表还有内容"→ 即使已判到底也自动续跑；
                # 同时把 scrollHeight 上报回来用于诊断（h 参数仅记录，不参与判定）。
                grew = False
                if chosen:
                    grew = self.capture_count > self._batch_seen_count
                    self._batch_seen_count = self.capture_count
                payload = ("1" if chosen else "0") + ("r" if grew else "")
                flow.response = http.Response.make(
                    200, payload.encode(),
                    {"Content-Type": "text/plain",
                     "Access-Control-Allow-Origin": "*",
                     "Cache-Control": "no-store"})
                return
            body = req.content or b""
            self.last_batch_ts = time.time()
            if b"batch_done" in body:
                # ★ v2.7.5：记下 JS 判"到底"的时间。GUI 的滚轮兜底看到它
                #   就立刻停手 —— 否则 JS 已判完，兜底还会白滚 11 次（实测）。
                self.batch_done_at = time.time()
                if self._batch_active:
                    self._batch_active = False
                    logger.ok(f"⚡ 批量拉取完成：已滚动到列表末尾"
                              f"（本次新增 {self.batch_count} 条）")
            flow.response = http.Response.make(
                200, b"OK", {"Content-Type": "text/plain"})
            return
        source = "bridge钩子" if is_bridge else "JS回调"
        body = req.content or b""
        if is_bridge:
            # 任何 bridge POST（含心跳）都证明钩子页面存活 → 更新存活时间戳。
            # 心跳：直接回 OK，不解析、不落日志（每 5s 一条，解析会白白占事件循环）。
            if b'"hb"' in body:
                self._touch_bridge(hb=True)
                flow.response = http.Response.make(
                    200, b"OK", {"Content-Type": "text/plain"})
                return
            self._touch_bridge(hb=False)
            # 字节预检（C 级快扫，v1.2.1）：body 里根本没有 objectDesc 字样时
            # 跳过解析入队。视频号页面每秒会 POST 多条无 objectDesc 的
            # bridge 调用（log/心跳/finderH5ExtTransfer 等），零漏报
            # （解析器只按这两个字面键搜索，凡能捕获的 body 必含字面键）。
            if b"object_desc" not in body and b"objectDesc" not in body:
                # ★ v2.2.12：先试评论提取（客户需求）
                #
                #   评论数据不含 objectDesc，会被下面这条预检丢弃。
                #   所以在丢弃前先跑一次评论提取 —— 提取器是纯结构识别
                #   （不看 cmdName），找到评论就挂到「当前播放的视频」上。
                #
                #   ★ 为什么在事件循环里做：
                #     评论 body 一般几 KB~几十 KB，extract_comments 是
                #     一次线性遍历，比视频 objectDesc 的小得多。
                #     但为稳妥仍先做字节预检（必须有昵称/内容类键之一），
                #     不含才跳过，避免每条 bridge 都全量 json.loads。
                if (b"nick" in body or b"content" in body or b"comment" in body) \
                        and self.comments_enabled:
                    self._parse_q.put((body, "__comment__"))
                # ★ v2.2.11：诊断模式下记录「非视频」的 bridge 调用
                if self._bridge_diag or self._diag_on():
                    self._dump_bridge_diag(body)
                flow.response = http.Response.make(
                    200, b"OK", {"Content-Type": "text/plain"})
                return
        # ★ v2.5.4：诊断模式下把**含 objectDesc 的完整 body** 也存一份。
        #   为什么（2026-10-27 实测结论）：
        #     客户要的点赞数**不在 objectDesc 里**（objectDesc 只有 12 个字段：
        #     description/media/media_type/location/ext_reading/topic/
        #     mentioned_user/feed_location/mentioned_musics/short_title/
        #     finder_newlife_desc/mod_feed_info —— 没有一个统计数）。
        #     所以点赞必然在**同一响应体的兄弟字段**里，
        #     必须存完整 body 才能看到（旧的 bridge 诊断只记录"不含 objectDesc"
        #     的调用，正好把这条跳过了）。
        # ★ v2.6.5：诊断范围扩大
        #   原来只存「含 objectDesc」的 body，但**直播回放列表不含 objectDesc**
        #   （它是 pc_finderinit + scope=finderLive，23KB），正好被跳过。
        #   现在：含 objectDesc 的存，**或者** body > 8KB 的也存（大响应基本都是数据）。
        if (self._bridge_diag or self._diag_on()) and is_bridge:
            try:
                if len(body) > 8000 or b"object_desc" in body or b"objectDesc" in body:
                    self._dump_full_body(body)
            except Exception:
                pass
        # 先回 OK（微信侧不受任何延迟影响），再把 body 交给工作线程解析。
        # 钩子全程 O(1)：预检 + 回包 + 入队，无 json.loads、无递归扫描。
        flow.response = http.Response.make(200, b"OK", {"Content-Type": "text/plain"})
        self._parse_q.put((body, source))

    def _handle_comment_payload(self, body: bytes):
        """处理评论 payload：解析 → 去重 → 回调 GUI 写进清单（v2.2.12）。

        ★ 挂在「当前正在播放的视频」上：
          视频号里翻评论必然是在看某条视频，所以评论 payload 到达时，
          最近一次捕获的视频就是它的宿主（`_cur_video_key`）。

        ★ 去重：同一个视频反复翻评论会重复收到同一批。
          按 (cid 或 content) 去重，只把新评论交给 GUI 追加。
        """
        if not self.comments_enabled:
            return
        try:
            obj = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return
        try:
            comments, total = extract_comments(obj)
        except Exception:
            return
        if not comments:
            return
        # ★ v2.2.16：先尝试从评论 payload 里认出「这条评论属于哪个视频」
        #
        #   视频号的评论接口会在 payload 里带上对象的 nonce/objectId，
        #   用它匹配记录比「最后捕获的视频」可靠得多。
        #   找不到才退回 _cur_video_key（老行为）。
        key = ""
        try:
            ids = self._collect_video_ids(obj)
            if ids and self.resolve_video_by_ids is not None:
                key = self.resolve_video_by_ids(ids) or ""
        except Exception:
            key = ""
        if not key:
            key = self._cur_video_key
        if not key:
            # 还没捕获过视频（比如先翻评论后播视频）→ 先放着不挂
            return
        seen = self._comment_seen.setdefault(key, set())
        fresh = []
        for c in comments:
            ident = c.get("cid") or (c.get("nick", "") + "\x00" + c.get("content", ""))
            # ★ 兜底防串：这个 cid 已经归属别的视频 → 跳过
            owner = self._cid_owner.get(ident)
            if owner is not None and owner != key:
                continue
            if ident in seen:
                continue
            seen.add(ident)
            self._cid_owner[ident] = key
            fresh.append(c)
        if not fresh:
            return
        try:
            if self.on_comments is not None:
                self.on_comments(key, fresh, total)
        except Exception as e:                      # noqa: BLE001
            try:
                logger.debug(f"评论回调异常: {e}")
            except Exception:
                pass

    # 评论 payload 里可能出现的「视频标识」字段名
    _VIDEO_ID_KEYS = ("objectId", "object_id", "objectNonceId", "object_nonce_id",
                      "nonceId", "nonce_id", "exportId", "export_id",
                      "feedId", "feed_id", "md5sum", "md5_sum", "vid")

    def _collect_video_ids(self, obj, depth: int = 0, out=None):
        """从评论 payload 里收集所有可能的「视频标识」值。

        ★ 不认识 payload 具体结构 → 按字段名递归找，
          找到就交给 GUI 去匹配记录（匹配不上自然退回老行为）。
        """
        if out is None:
            out = set()
        if depth > 8 or obj is None:
            return out
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in self._VIDEO_ID_KEYS and isinstance(v, (str, int)):
                    sv = str(v).strip()
                    if sv and len(sv) <= 128:
                        out.add(sv)
                elif isinstance(v, (dict, list)):
                    self._collect_video_ids(v, depth + 1, out)
                elif isinstance(v, str) and v.strip()[:1] in ("{", "["):
                    try:
                        dv = json.loads(v)
                        self._collect_video_ids(dv, depth + 1, out)
                    except Exception:
                        pass
        elif isinstance(obj, list):
            for v in obj[:200]:
                self._collect_video_ids(v, depth + 1, out)
        return out

    def set_current_video(self, key: str):
        """设置「当前播放的视频」，评论会挂到它身上。

        key 用 video_id（md5sum）优先，没有就用 url。
        """
        if key:
            self._cur_video_key = key

    def _parse_worker_loop(self):
        """独立解析线程（sphdl-parse）：json.loads + 递归扫描 + 字符串
        二次解码都在这里跑，事件循环保持零解析开销。
        _handle 内的 on_capture（GUI 队列）与 pipeline.submit（队列）
        均线程安全；seen 去重集由 _seen_lock 保护（API 直嗅路径在
        事件循环线程也会调 _handle）。"""
        while True:
            body, source = self._parse_q.get()
            try:
                # ★ v2.2.12：评论 payload 走单独分支（不含 objectDesc）
                if source == "__comment__":
                    self._handle_comment_payload(body)
                    continue
                obj = json.loads(body)
                # ★ v2.5.5（真机实测修正）：统计数据在 objectDesc 的**兄弟位置**
                #   （like_count / forward_count / comment_count / fav_count
                #    都在含 object_desc 的那个条目对象上）。
                #   所以必须用「带条目」的迭代器，把 entry 一起传下去。
                _entries = list(iter_object_desc_entries(obj))
                if _entries:
                    odes = [d for d, _e in _entries]
                    _entries_map = {id(d): e for d, e in _entries}
                else:
                    odes = [obj]  # 可能直接就是 object_desc 本体 / media 列表
                    _entries_map = {}
                if len(odes) > 1 and not self._multi_payload_logged:
                    # 诊断（一次）：bridge 回传的列表数据含多个视频 objectDesc。
                    # v2.0.6 逐个处理；v2.0.7 自然捕获模式下只缓存为候选。
                    self._multi_payload_logged = True
                    logger.info(f"📋 {source} payload 含 {len(odes)} 个 objectDesc"
                                "（列表数据）")
                found_any = False
                if len(odes) > 1 and self.natural_capture:
                    # 自然捕获：整页只缓存为候选，置顶锚点先入列，
                    # 其余等播放器请求到对应流/封面时再捕获
                    self._capture_anchor(odes, source, _entries_map)
                    self._buffer_pending(odes, source, _entries_map)
                    found_any = True
                else:
                    handled = set()
                    for od in odes:
                        vd = extract_from_object_desc(
                            od, entry=_entries_map.get(id(od)))
                        if not vd:
                            continue
                        key = vd.video_id or (vd.url, vd.decode_key)
                        if key in handled:
                            continue
                        handled.add(key)
                        self._handle(vd, source=source)
                    found_any = bool(handled)
                if not found_any:
                    if source == "LiteApp钩子":
                        # ★ v3.4.20：结构不认识时留证据 —— LiteApp 回的可能是
                        #   `{url, key, ...}` 这种归一化 feed，而不是 objectDesc。
                        #   没有样本就没法适配，所以 debug 模式下原文落盘。
                        if logger.debug_enabled and len(body) < 524288:
                            try:
                                _dump = (Path(logger._log_path).parent
                                         / "liteapp_payload.jsonl")
                                with open(_dump, "a", encoding="utf-8") as _f:
                                    _f.write(body.decode("utf-8", "replace") + "\n")
                                logger.debug(f"🛰️ LiteApp 样本已落盘: {_dump.name}")
                            except Exception:            # noqa: BLE001
                                pass
                        # ★ v3.4.24：内部信号只落文件日志，不弹到界面日志
                        logger.log_file("info",
                                        "LiteApp 回传已收到，但里面没有 objectDesc"
                                        "（这条可能不是视频详情）")
                        continue
                    cmd = obj.get("cmdName") if isinstance(obj, dict) else None
                    if cmd:
                        logger.info(f"🌉 bridge捕获: cmdName={cmd} | object_desc=✗ 未含")
                    else:
                        logger.debug(f"{source}：未识别到 media 信息")
            except Exception as e:
                logger.error(f"{source} 解析失败: {e}")

    def _touch_bridge(self, hb: bool):
        self.last_bridge_ts = time.time()
        if hb:
            self.hb_count += 1
        else:
            self.bridge_count += 1

    # ---------- ② API 直嗅 + ③④ JS 注入 ----------
    def error(self, flow: http.HTTPFlow):
        """连接/TLS 错误统计（v2.2.23）。

        ★ 用于"抓不到"看门狗判断证书是否生效：
          微信域名出现 TLS 握手失败 → 证书没装、或装了但**微信没重启**
          （微信在进程启动时读取系统证书信任，运行中不会重新读取）。
        """
        try:
            h = (flow.request.pretty_host or "").lower()
            if ("weixin.qq.com" in h or "qq.com" in h
                    or "weixinbridge.com" in h):
                self.stat_tls_fail += 1
                logger.warn(f"微信域名连接失败 {h}: "
                            f"{(flow.error or '')[:120]}")
        except Exception:
            pass
        # ★ v3.4.11：上游失败全量计数 + 耗时 —— 「连了代理但走不通」的直接证据。
        #   与 stat_tls_fail 的区别：那个只数微信域名（判证书用），
        #   这个数所有域名（判链路用），并且记下最慢/失败的那条。
        try:
            self.stat_upstream_err += 1
            self._note_latency(flow)
        except Exception:                             # noqa: BLE001
            pass

    def reset_sniff_stats(self):
        """开始新一轮嗅探时清零诊断计数（v3.4.9）。

        ★ 为什么必须清零：这些计数原来只在构造时初始化一次，进程内跨多轮
          嗅探一直累加。上一轮抓到过视频号页面 → page_hits 永远 >0，
          下一轮客户没打开视频号时仍会被告知"页面在活动、钩子没挂上"，
          与事实相反，客户按提示重启微信也修不好（2026-11-15 实例）。

          stat_captured 故意**不重置**：它是"本次进程抓到过视频"的宽松语义，
          保留它可以抑制"已经抓到过还反复弹诊断"的打扰。
        """
        self.stat_channels_hits = 0
        self.stat_channels_page_hits = 0
        self.stat_wx_other_hits = 0
        self.stat_tls_fail = 0
        self.stat_last_hit_ts = 0.0
        # ★ v3.4.12：页面 HTML 到达情况每轮清零 —— 否则上一轮"收到过 HTML"
        #   会让本轮"页面根本没重新加载"被误判成"注入代码坏了"
        self.stat_bridge_html = 0
        self.stat_bridge_refresh = 0
        # ★ v3.4.11：连接级统计同样每轮清零（否则上一轮的"隧道 N 个"
        #   会让本轮"微信没连代理"被误判成"链路卡"，诊断又回到猜）
        self.conn_count = 0
        self.connect_count = 0
        self.stat_upstream_err = 0
        self.stat_slow_flows = 0
        self.stat_slowest_ms = 0
        self.stat_slowest_host = ""
        try:
            self._conn_hosts.clear()
        except Exception:                            # noqa: BLE001
            self._conn_hosts = {}
        try:
            self._wx_host_hits.clear()
        except Exception:                            # noqa: BLE001
            self._wx_host_hits = {}

    def sniff_diagnostics(self) -> dict:
        """给 GUI 看门狗用的诊断快照（v2.2.23）。

        ★ v3.4.9：把「微信活跃」拆成「视频号页面」与「其它微信流量」，
          并附最近命中的域名榜 —— 客户报"抓不到"时，客服看榜就知道
          他当时到底在刷视频号还是在公众号/后台心跳，不用再猜。
        """
        import time as _t
        age = (_t.time() - self.stat_last_hit_ts) if self.stat_last_hit_ts else -1
        _top = sorted(getattr(self, "_wx_host_hits", {}).items(),
                      key=lambda kv: -kv[1])[:6]
        _top_conn = sorted(getattr(self, "_conn_hosts", {}).items(),
                           key=lambda kv: -kv[1])[:6]
        return {
            "channels_hits": self.stat_channels_hits,
            "channels_page_hits": self.stat_channels_page_hits,
            "wx_other_hits": self.stat_wx_other_hits,
            "wx_hosts": _top,
            # ★ v3.4.11：连接级（区分"没连代理"与"连了但全卡住"）
            "conn_count": self.conn_count,
            "connect_count": self.connect_count,
            "conn_hosts": _top_conn,
            "upstream_err": self.stat_upstream_err,
            "slow_flows": self.stat_slow_flows,
            "slowest_ms": self.stat_slowest_ms,
            "slowest_host": self.stat_slowest_host,
            "injected": self.bridge_hooked_pages,
            # ★ v3.4.12：注入前提是否具备（HTML 到达数 / 强制刷新次数）
            "bridge_html": self.stat_bridge_html,
            "bridge_refresh": self.stat_bridge_refresh,
            "tls_fail": self.stat_tls_fail,
            "captured": self.stat_captured,
            "comments": self.stat_comment_payloads,
            "last_hit_age": age,
            # 注：addon 本身没有 running 属性（由 engine 管），
            #     这里只暴露统计，是否在嗅探由 GUI 自己判断
            "sniffing": bool(getattr(self, "running", False)),
        }

    # ────────── 小程序接口深挖（v2.7.9）──────────
    def _dump_miniapp_json(self, flow):
        """把 JSON 响应按域名落盘：diag_miniapp/<host>.jsonl

        用途（2026-10-30 客户需求「深挖剧集 + 文件名对齐剧集名」）：
          小程序播放短剧时，剧集标题/集数/整季列表一定在某个 JSON 接口里。
          把全部 JSON 抓下来，就能找到它，从而：
            · 实现真正的批量（一次拿全季地址）
            · 给下载的文件起名「剧集名_第N集.mp4」

        只记 URL + body，单条上限 512KB，每域名最多 200 条（防爆盘）。
        """
        import json as _json
        from pathlib import Path as _P
        try:
            root = _P(getattr(self, "out_dir", None) or ".")
            d = root / "diag_miniapp"
            d.mkdir(parents=True, exist_ok=True)
            host = flow.request.host
            f = d / f"{host}.jsonl"
            # 限流
            cnt = getattr(self, "_mpjson_cnt", None)
            if cnt is None:
                cnt = self._mpjson_cnt = {}
            n = cnt.get(host, 0)
            if n >= 200:
                return
            cnt[host] = n + 1
            body = (flow.response.content or b"").decode("utf-8", "replace")
            rec = {"url": flow.request.path, "len": len(body), "body": body[:200000]}
            with open(f, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ────────── 小程序短剧「边播边存」（v2.7.7）──────────
    def _save_miniapp_media(self, flow):
        """把小程序视频响应体落盘（支持 Range 分片拼装）。

        ★ 为什么这么做（2026-10-30 实测结论）：
          · 地址形如 `xxx.vodpreview.wxamedia.com/<vod>/<episode_id>/f0.mp4?t=..&us=..`
          · `t=` 是时间戳签名，几分钟后必然 403
          · 用微信 UA + Referer + Range 等 5 种组合外部重下，**全部 403**
            → 说明还依赖小程序会话（cookie / 设备指纹），外部下载走不通
          · 但流经代理的响应是**明文可用**的 → 直接 tee 落盘最可靠

        分片处理：播放器用 Range 请求（206）。按 Content-Range 的 start/total
        定位写入，凑满 total 即完成，然后改名去掉 .part。
        """
        import os as _os
        import re as _re
        from pathlib import Path as _P

        # ★ v3.4.6：**未授权 → 一律不落盘**（产品线独立售卖）。
        #   闸门放在最前面：不解码、不建目录、不占空间，连日志也只提示一次。
        if not getattr(self, "allow_miniapp", True):
            if not getattr(self, "_miniapp_denied_logged", False):
                self._miniapp_denied_logged = True
                logger.info("🔒 小程序短剧：未授权，已跳过落盘"
                            "（「小程序短剧/绿泡泡」是独立产品，需专用授权码）")
            return

        resp = flow.response
        path = flow.request.path or ""
        if ".mp4" not in path.lower():
            return
        if resp.status_code not in (200, 206):
            return
        # v3.4.1：流式响应拿不到 body（responseheaders 已尽量把它改回缓冲，
        # 这里再兜一层，避免超大文件被误判为「空 body」反复重试）
        if getattr(resp, "stream", False):
            return
        body = resp.content or b""
        if not body:
            return

        # 集号：路径里 `/<vod>/<episode_id>/f0.mp4`
        m = _re.search(r"/([a-f0-9]{20,})/f0\.mp4", path)
        ep = m.group(1) if m else str(abs(hash(path)) % 10**12)

        # ★ v2.7.8：必须用**用户配置的下载目录**（GUI 传进来的），
        #   不能用 config.DOWNLOAD_DIR —— 那是模块默认值（程序目录/downloads），
        #   导致客户在 E:\视频号下载 里找不到文件（实测 2026-10-30）。
        try:
            root = getattr(self, "out_dir", None)
            if not root:
                from . import config as _cfg
                root = getattr(_cfg, "DOWNLOAD_DIR", ".")
            base = _P(root) / "小程序短剧"
        except Exception:
            base = _P("小程序短剧")
        base.mkdir(parents=True, exist_ok=True)

        # ★ v2.8.6：集序改为**跨会话持久化**（客户 2026-10-30 反馈）
        #   原逻辑 seq = _miniapp_saved + 1，每次启动归零 → 从第 27 集开始播
        #   也会写成「第01集」，还会与旧文件重名冲突（旧文件被跳过 → 看起来"没抓到"）。
        #   现在：
        #     ① 从 <下载目录>/小程序短剧/.seq.json 恢复上次最大序号
        #     ② 同时扫描已有「第NN集_」文件名，取最大值兜底（防状态文件丢）
        #     ③ 同一集哈希复用时沿用原序号（幂等）
        #   注：小程序 URL 只有哈希、不含真实剧集号，无法拿到「第27集」这个数字，
        #      所以这里是「接着上次继续编号」，不是"真实集号"。
        name_map = getattr(self, "_mp_names", None)
        if name_map is None:
            name_map = self._mp_names = {}
        if not name_map and getattr(self, "_mp_names_loaded", False) is False:
            self._mp_names_loaded = True
            try:
                import json as _j
                sf = base / ".seq.json"
                if sf.exists():
                    d = _j.loads(sf.read_text(encoding="utf-8"))
                    if isinstance(d, dict):
                        name_map.update({str(k): int(v) for k, v in d.items()})
            except Exception:
                pass
        if not name_map:
            pass
        # 扫已有文件名兜底
        if not getattr(self, "_mp_scanned", False):
            self._mp_scanned = True
            mx = 0
            try:
                import re as _re
                for f in base.glob("第*集_*.mp4"):
                    mm = _re.match(r"第(\d+)集_", f.name)
                    if mm:
                        mx = max(mx, int(mm.group(1)))
            except Exception:
                pass
            self._mp_seq = max(getattr(self, "_mp_seq", 0), mx)
            for k, v in name_map.items():
                self._mp_seq = max(self._mp_seq, v)

        if ep in name_map:
            seq = name_map[ep]          # 同一集复用原序号（幂等）
        else:
            self._mp_seq = max(getattr(self, "_mp_seq", 0),
                               getattr(self, "_miniapp_saved", 0)) + 1
            seq = self._mp_seq
            name_map[ep] = seq
            try:
                import json as _j
                (base / ".seq.json").write_text(
                    _j.dumps(name_map, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        short = ep[:8]
        final = base / f"第{seq:02d}集_{short}.mp4"
        # ★ v3.4.10：幂等判定改成「本次会话已存过」集合 + 「文件非空」。
        #   旧实现是 `final.exists() and size > 1024` ——
        #   一集若真的只有几百字节（异常短片段/占位），玩家每次 seek 重放都会
        #   重新写一遍、重新记一集、重新入一次清单（2026-11-16 实测：回调触发 2 次）。
        #   现在：内存集合兜住本次会话的重复请求，落盘文件非空即视为已完成。
        #   注意：不完整的文件仍在 `.part` 里，不会被误判成已完成
        #   （改名只发生在字节区间覆盖满之后）。
        _done = getattr(self, "_mp_done", None)
        if _done is None:
            _done = self._mp_done = set()
        if ep in _done:
            return                                    # 本次会话已存过
        if final.exists() and final.stat().st_size > 0:
            _done.add(ep)
            return                                    # 上一次运行已存过

        part = base / f"第{seq:02d}集_{short}.mp4.part"
        cr = resp.headers.get("content-range") or ""
        total = 0
        start = 0
        if cr:
            mm = _re.match(r"bytes\s+(\d+)-(\d+)/(\d+)", cr)
            if mm:
                start, _end, total = int(mm.group(1)), int(mm.group(2)), int(mm.group(3))
        elif resp.status_code == 200:
            total = len(body)

        mode = "r+b" if part.exists() else "wb"
        with open(part, mode) as f:
            if start:
                f.seek(start)
            else:
                f.seek(0)
            f.write(body)

        # ★ 完成判定必须按「字节区间覆盖」算，不能看文件大小。
        #   实测教训：分片可能乱序到达（先到 2000 段），seek 写完后文件大小
        #   就已经等于 total，但 0~2000 还是空洞 → 提前改名产生残缺文件。
        ranges = getattr(self, "_mp_ranges", None)
        if ranges is None:
            ranges = self._mp_ranges = {}
        rec = ranges.setdefault(ep, {"total": 0, "got": []})
        if total:
            rec["total"] = total
        # 记录本次写入的区间
        seg_end = start + len(body) - 1
        rec["got"].append((start, seg_end))

        covered = 0
        if rec["total"]:
            # 合并区间，算连续覆盖长度
            merged = []
            for a, b in sorted(rec["got"]):
                if merged and a <= merged[-1][1] + 1:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            covered = sum(b - a + 1 for a, b in merged)
            complete = (len(merged) == 1 and merged[0][0] == 0
                        and merged[0][1] >= rec["total"] - 1)
        else:
            complete = True        # 没有 total 信息（200 全量）→ 视为完成

        got = part.stat().st_size
        if complete:
            # ★ v3.4.10：改名失败必须留痕并退出，绝不能吞掉
            try:
                _os.replace(part, final)
            except Exception as e:                    # noqa: BLE001
                logger.warn(f"小程序短剧改名失败：{final.name} → {e}")
                return

            # ★ v3.4.10：**入清单的回调紧跟在改名之后**。
            #   旧实现把回调放在 logger.ok / 连播提示 / 计数器之后，整段外面套
            #   一个 `except Exception: pass` —— 任何一步抛异常（日志、计数、
            #   宿主对象缺属性）都会让「文件已经存好、清单却没有这条」静默发生，
            #   这正是 v2.7.8 客户报的「没有捕获到清单，下载路径也是空的」。
            #   清单可见性优先于日志和统计，所以它必须先执行。
            _done = getattr(self, "_mp_done", None)
            if _done is None:
                _done = self._mp_done = set()
            _done.add(ep)
            cb = getattr(self, "on_miniapp", None)
            if cb:
                try:
                    cb(ep, str(final), got)
                except Exception as e:                # noqa: BLE001
                    logger.debug(f"小程序短剧清单回调异常：{e}")

            # 以下只承担日志与计数：失败也不影响已落盘文件与清单条目
            try:
                logger.ok(f"🎬 小程序短剧已保存：{final.name} "
                          f"（{got / 1048576:.1f} MB）→ {final.parent}")
                # ★ v2.8.6：区分「自动跳集」与「手动换集」，给不同提示
                #   依据两次保存的时间间隔：若 ≈ 上一集时长，说明是自动连播；
                #   间隔明显更长（>3 分钟）说明中途停过/手动点的。
                _prev = getattr(self, "_mp_prev_ts", None)
                _gap = (time.time() - _prev) if _prev else None
                self._mp_prev_ts = time.time()
                if _gap is not None and _gap <= 180:
                    logger.info(
                        f"　　▶ 自动连播中（距上一集 {int(_gap)} 秒）"
                        "—— 保持嗅探运行即可继续抓")
                elif _gap is not None:
                    logger.info(
                        f"　　⏸ 距上一集 {int(_gap // 60)} 分钟（可能是手动选集，"
                        "或中途暂停）。如需连续抓取：让小程序自己往下播，别关播放页")
                else:
                    logger.info(
                        "　　💡 小程序一集播完会自动跳下一集，保持嗅探运行即可连续抓取")
                self._miniapp_saved = getattr(self, "_miniapp_saved", 0) + 1
                self.miniapp_saved_total = getattr(
                    self, "miniapp_saved_total", 0) + 1
                ranges.pop(ep, None)
                # ★ 连播进度提示（每 5 集一次，避免刷日志）
                if self.miniapp_saved_total % 5 == 0:
                    logger.ok(
                        f"🎬 小程序短剧已连续保存 "
                        f"{self.miniapp_saved_total} 集"
                        "（小程序自动跳集时无需人工操作，挂着即可）")
            except Exception as e:                    # noqa: BLE001
                logger.debug(f"小程序短剧统计/日志异常（不影响文件）：{e}")
        else:
            logger.debug(f"🎬 小程序短剧分片 {ep[:10]}… "
                         f"{covered / 1048576:.1f}/"
                         f"{rec['total'] / 1048576:.1f} MB")

    # ---------- ⓿1 响应头：给「必须读 body」的个别域名关掉流式 ----------
    def responseheaders(self, flow: http.HTTPFlow):
        """★ v3.4.1：大响应默认流式转发（阈值在 SniffEngine 里设 1m）。

        mitmproxy 的执行顺序是
            check_body_size() → HttpResponseHeadersHook → start_response_stream()
        即 `check_body_size` **先**按 stream_large_bodies 把 `resp.stream` 置 True，
        随后本钩子执行 —— 所以这里改回 False 是有效的（实测过，不是推理）。

        目前只有一处需要 body：小程序短剧 mp4 的「边播边存」（v2.7.7），
        它必须拿到完整字节才能 tee 落盘。单集 3~7MB，全缓冲可接受。
        """
        resp = getattr(flow, "response", None)
        if resp is None:
            return
        host = (flow.request.pretty_host or "").lower()

        # ★ v3.4.12：视频号页面是注入钩子的唯一入口，**绝不能走流式**
        #   （流式时 response() 里 `if streaming: return` 会跳过注入，
        #    页面于是完全没有钩子 —— 和"没打开页面"的表现一模一样）。
        #   首页实测 11KB，但保险起见：只要是 text/html 就改回全缓冲，
        #   超过 2MB 才放弃（避免病态页面吃内存）。
        if any(host.endswith(b) for b in config.BRIDGE_HOOK_HOSTS):
            _ct = (resp.headers.get("content-type") or "").lower()
            if "text/html" in _ct and getattr(resp, "stream", False):
                try:
                    _cl = int(resp.headers.get("content-length") or 0)
                except (TypeError, ValueError):
                    _cl = 0
                if _cl <= 2 * 1024 * 1024:
                    resp.stream = False
                    logger.debug(f"视频号页面改回缓冲以便注入：{_cl}B")
            if "text/html" in _ct:
                # ★ v3.4.12 第二道闸：让 webview **不要**缓存这页 HTML。
                #   只剥请求头只能救"已经存了旧缓存"的第一次；不删缓存头的话
                #   下一次打开又是 304，问题会周期性复发（客户重开微信就好、
                #   过两天又坏，正是这种间歇性表现）。
                #   HTML 主文档才 11KB，每次全量拉取代价可忽略；
                #   子资源（JS/CSS）不动，不影响页面性能。
                try:
                    resp.headers["Cache-Control"] = (
                        "no-store, no-cache, must-revalidate, max-age=0")
                    resp.headers["Pragma"] = "no-cache"
                    for _hn in ("ETag", "Last-Modified", "Expires", "Age"):
                        if _hn in resp.headers:
                            del resp.headers[_hn]
                except Exception:                    # noqa: BLE001
                    pass

        if not host.endswith("wxamedia.com"):
            return
        # 超大文件不硬扛（万一挂了长视频，全缓冲会把内存吃掉）
        try:
            cl = int(resp.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            cl = 0
        if cl > 64 * 1024 * 1024:
            logger.debug(f"小程序媒体 {cl / 1048576:.0f}MB 过大，放弃落盘改流式")
            return
        if resp.stream:
            resp.stream = False
            logger.debug(f"小程序媒体改回缓冲以便落盘：{host} {cl / 1048576:.1f}MB")

    def response(self, flow: http.HTTPFlow):
        resp = flow.response
        if resp is None:
            return
        # ★ v3.4.11：先算耗时（含流式响应 —— 流式照样能暴露链路劣化）
        self._note_latency(flow)
        # ★ v3.4.1：流式响应不保存 body（这是流式的定义）。
        #   下面所有基于 content 的判断对它都是空转，而且 `len(content)` 会
        #   恒为 0 —— 日志会误报「0B」。所以分开处理：先记流活动，再返回。
        streaming = bool(getattr(resp, "stream", False))
        logger.debug(
            f"📡 ← {resp.status_code} {flow.request.host}{mask_url(flow.request.path)} | "
            f"{'流式' if streaming else str(len(resp.content or b'')) + 'B'} | "
            f"{(resp.headers.get('content-type') or '')[:40]}"
        )
        # ★ v3.4.12：视频号页面 HTML 的到达情况必须留痕 —— 它是注入的前提。
        #   304 = webview 命中本地缓存（无 body）→ 注入没机会；
        #   若客户日志里这条一直是 304/0 次，就是"页面没重新走网络"，
        #   而不是"钩子代码坏了"。以前这种情况日志里一片空白，只能靠猜。
        _host0 = (flow.request.host or "")
        _ctype0 = (resp.headers.get("content-type") or "").lower()
        if ("text/html" in _ctype0
                and any(_host0.endswith(b) for b in config.BRIDGE_HOOK_HOSTS)):
            self.stat_bridge_html += 1
            if resp.status_code != 200:
                logger.warn(
                    f"⚠ 视频号页面返回 {resp.status_code}（无页面内容可注入）"
                    "—— 这条来自本地缓存。请「完全关闭视频号窗口」再重新打开，"
                    "只重启微信可能仍命中缓存")
        # ★ v3.4.17：原来的白名单是 (200, 206)，把 201 挡在门外。
        #   视频号分享页（`/finder-preview/pages/sph`）拿数据的接口是
        #   `POST /finder-preview/api/feed/get_feed_info`，**返回 201**
        #   → 整个响应被这里 return 掉，「API 直嗅」一次都看不到它，
        #   于是明明页面已经带着 object_desc（含 decode_key）回来了，
        #   工具却只能退化成「裸流兜底 → 加密无钥匙 → 失败」。
        #   实测（2026-11-24 00:20）：201 / application/json / 1412B。
        #   收口改成 2xx 通吃（204、202 同理），非 2xx（含 304/4xx/5xx）照旧返回。
        if not (200 <= resp.status_code < 300):
            return
        host = flow.request.host
        # 206 = Range 分片流，视频号 CDN 拉流特征 → 用于看门狗判断"正在播放"
        # ★ v3.4.16：把 200 也算上。CDN 对不带 Range 的请求直接回 200 全量，
        #   原来只认 206 → 「视频明明在播，心跳却一直写『流活动 77s前』」，
        #   看门狗据此判定"没在播"，把用户往错误方向引。
        _ctype_m = (resp.headers.get("content-type") or "").lower()
        if resp.status_code == 206 or (resp.status_code == 200
                                       and ("video/" in _ctype_m)):
            self.last_stream_ts = time.time()
        # 自然捕获（v2.0.7）：播放器请求某条视频的流/封面 → 命中候选并捕获
        #   ★ 只依赖 request.path，不需要 body → 流式下同样有效
        if "stodownload" in flow.request.path:
            hit = self._maybe_capture_from_stream(flow.request.path)
            if not hit:
                # ★ v3.4.16 裸流兜底：微信 4.2 把视频号首页/播放页改为**原生渲染**，
                #   `channels.weixin.qq.com` 的 HTML 一次都不请求（日志实测：注入 0 次、
                #   心跳 0、但 finder.video.qq.com 的 stodownload 有 206/200 流）——
                #   没有 HTML 就没有钩子，object_desc 拿不到。此时**只凭播放流本身**
                #   把视频收进清单（标题留空，界面显示「未取到标题」），
                #   否则用户看到的就是「视频在播、清单一条没有」。
                self._capture_bare_stream(flow, resp)
        if streaming:
            return

        # ★★★ v3.4.17：视频号分享页（finder-preview）的数据接口落盘。
        #   背景（2026-11-24 00:22 实测）：分享链接页 `/finder-preview/pages/sph?id=`
        #   会请求 `POST /finder-preview/api/feed/get_feed_info`，返回 201 + JSON，
        #   但 `iter_object_descs` 认不出里面的结构（object_desc=✗ 未含）。
        #   要把这条链路做成"能用"，必须先看清它到底回了什么。
        #   只在 SPHDL_DEBUG=1 时落盘，生产不写盘。
        try:
            if logger.debug_enabled and "finder-preview" in flow.request.path:
                _ct = (resp.headers.get("content-type") or "").lower()
                _body = resp.content or b""
                if _body and len(_body) < 524288 and ("json" in _ct or "html" in _ct):
                    # 注意：`_log_dir()` 是 logger 模块级函数，不是实例方法
                    #（写成 logger._log_dir(...) 会 AttributeError 被 except 吞掉，
                    #  第一次写这里就踩了）。直接用已算好的 _log_path 的父目录。
                    _dump = Path(logger._log_path).parent / "finder_preview_dump.jsonl"
                    with open(_dump, "a", encoding="utf-8") as _f:
                        _f.write(json.dumps({
                            "path": flow.request.path[:300],
                            "req_body": (flow.request.get_text() or "")[:2000],
                            "status": resp.status_code,
                            "body": _body.decode("utf-8", "replace"),
                        }, ensure_ascii=False) + "\n")
                    logger.debug(f"🧾 finder-preview 响应已落盘: {_dump.name}")
        except Exception:                             # noqa: BLE001
            pass

        # ★★★ v2.7.9：小程序接口深挖 —— 诊断模式下把所有 JSON 响应落盘。
        #   目的：找出「剧集列表 / 剧集标题」接口（客户要求文件名对齐剧集名）。
        #   只记 <512KB 的 JSON（视频本体是 mp4，不走这里）。
        try:
            if getattr(self, "_bridge_diag", False) or self._diag_on():
                ctype = (resp.headers.get("content-type") or "").lower()
                if "json" in ctype and len(resp.content or b"") < 524288:
                    self._dump_miniapp_json(flow)
        except Exception:
            pass

        # ★★★ v2.7.7：小程序短剧「边播边存」
        #   实测（2026-10-30）：小程序视频在 `*.wxamedia.com/.../f0.mp4`，
        #   是**完整 MP4**（单集 3~7MB），但 URL 带 `t=` 时间戳签名，
        #   几分钟就 403；而且外部重下（换任何 headers）也都 403。
        #   → 唯一可靠办法：**把流经代理的响应体直接落盘**，
        #     不需要 cookie、不需要签名、不担心过期。
        if host.endswith("wxamedia.com"):
            try:
                self._save_miniapp_media(flow)
            except Exception as e:                    # noqa: BLE001
                logger.warn(f"小程序短剧保存失败：{e}")

        # ★ v3.4.20：LiteApp 的 libpag SDK —— 末尾追加运行时钩子。
        #   放在 ③④ 之前：同一台 res.wx.qq.com 上还有别的注入点，
        #   这条只认 libpag 的确切路径，不会互相抢。
        if liteapp.is_sdk_request(host, flow.request.path):
            self._inject_liteapp_loader(flow)
            return

        # ③ 注入点：web-finder 页面的 svg-icons-register JS
        if host.endswith("res.wx.qq.com") and config.INJECT_JS_MARKER in flow.request.path:
            self._inject_js(flow)
            return

        # ④ bridge 钩子：视频号网页 HTML 页面（PC 微信 webview 走网络加载）
        ctype = (resp.headers.get("content-type") or "").lower()
        if any(host.endswith(h) for h in config.BRIDGE_HOOK_HOSTS) and "text/html" in ctype:
            self._inject_bridge_hook(flow)
            return

        # ② 只嗅探 qq.com 域名的 JSON 响应
        if not host.endswith(config.SNIFF_HOST_SUFFIXES):
            return
        if "json" not in ctype:
            return
        body = resp.content or b""
        if not body:
            return
        try:
            obj = json.loads(body)
        except Exception:
            return
        # ★ v3.4.2：这里原来只取了 odes，却在下面引用 `_entries_map`
        #   → 每次 bridge 回传都抛 NameError（日志里刷「bridge钩子 解析失败:
        #   name '_entries_map' is not defined」），**自然捕获整条链路实际失效**，
        #   只是 JS 回调路径把视频补上了，所以没人察觉。
        #   改成与 bridge 钩子（v2.5.5）同一写法：带 entry 一起迭代，
        #   统计数据（点赞/转发）就在 object_desc 的兄弟字段上。
        _entries = list(iter_object_desc_entries(obj))
        if _entries:
            odes = [d for d, _e in _entries]
            _entries_map = {id(d): e for d, e in _entries}
        else:
            odes = list(iter_object_descs(obj))
            _entries_map = {}
        logger.info(f"🔍 API直嗅: {host} {flow.request.path[:60]} | {len(body)}B"
                    f" | object_desc={'✓ 命中×' + str(len(odes)) if odes else '✗ 未含'}")
        if not odes:
            return
        source = f"API直嗅({host})"
        if len(odes) > 1 and self.natural_capture:
            self._capture_anchor(odes, source, _entries_map)
            self._buffer_pending(odes, source, _entries_map)
        else:
            handled = set()
            for od in odes:
                vd = extract_from_object_desc(
                    od, entry=_entries_map.get(id(od)))
                if not vd:
                    continue
                key = vd.video_id or (vd.url, vd.decode_key)
                if key in handled:
                    continue
                handled.add(key)
                self._handle(vd, source=source)

    # ---------- 自然捕获：候选缓存 / 置顶锚点 / 播放命中 ----------
    def _buffer_pending(self, odes, source: str, entries_map=None):
        """列表数据缓存为候选（自然捕获）。不显示、不下载，
        等播放器请求到对应流/封面时由 _maybe_capture_from_stream 捕获。"""
        now = time.time()
        added = 0
        with self._pending_lock:
            self._pending = [p for p in self._pending
                             if now - p["ts"] < self.PENDING_EXPIRE]
            seen = {p["key"] for p in self._pending}
            for od in odes:
                vd = extract_from_object_desc(
                    od, entry=(entries_map or {}).get(id(od)))
                if not vd:
                    continue
                key = vd.video_id or (vd.url, vd.decode_key)
                # ★ v3.4.4：候选也要按别名判重（同一对象换清晰度 md5 会变）
                if key in seen or is_known_in(self, vd):
                    continue
                efk = _extract_encfilekey(vd.url)
                if not efk:
                    continue  # 无法用流/封面 URL 匹配 → 不缓存（详情/锚点路径仍可捕获）
                seen.add(key)
                self._pending.append({"efk": efk, "key": key,
                                      "vd": vd, "ts": now, "source": source})
                added += 1
            if len(self._pending) > self.PENDING_CAP:
                self._pending = self._pending[-self.PENDING_CAP:]
        if added:
            logger.info(f"🧲 自然捕获：已缓存 {added} 条候选"
                        "（播放到哪条才捕获哪条）")

    def _capture_anchor(self, odes, source: str, entries_map=None):
        """置顶锚点：新列表数据的前 ANCHOR 条先入列表
        （对应「当前浏览 + 随后的几个缓存」，保证有可见反馈）。

        ★ v2.6.6：长视频（直播回放）**整页全抓**。
        博主的「直播回放」列表一个 payload 带 8 条回放（每条 1.8~7 小时、
        2~3GB），老逻辑只抓前 2 条 → 245 条要滑 122 次。
        现在长视频全部入列（单页上限 LONG_PER_PAGE_CAP）。
        """
        if entries_map is None:
            entries_map = {}

        def _dur(od) -> int:
            try:
                m = (od or {}).get("media") or []
                return int((m[0] or {}).get("video_play_len") or 0) if m else 0
            except Exception:
                return 0

        grabbed = 0
        long_added = 0
        # ① 先按老逻辑抓前 ANCHOR 条（保证「当前浏览」立刻可见）
        for od in odes:
            if grabbed >= self.ANCHOR:
                break
            vd = extract_from_object_desc(od, entry=entries_map.get(id(od)))
            if not vd:
                continue
            key = vd.video_id or (vd.url, vd.decode_key)
            if is_known_in(self, vd):
                continue
            grabbed += 1
            self._handle(vd, source=source)
        if grabbed:
            logger.ok(f"🎯 自然捕获：新列表前 {grabbed} 条已入列表"
                      "（当前浏览+随后的缓存）")

        # ② 再补抓本页所有长视频（直播回放场景）
        for od in odes:
            if long_added >= self.LONG_PER_PAGE_CAP:
                break
            if _dur(od) < self.LONG_VIDEO_SEC:
                continue
            vd = extract_from_object_desc(od, entry=entries_map.get(id(od)))
            if not vd:
                continue
            key = vd.video_id or (vd.url, vd.decode_key)
            if is_known_in(self, vd):
                continue
            long_added += 1
            self._handle(vd, source=source)
        if long_added:
            logger.ok(f"📺 长视频整页捕获：本页另入 {long_added} 条"
                      f"（时长 ≥{self.LONG_VIDEO_SEC // 60} 分钟，多为直播回放）")

    def _maybe_capture_from_stream(self, url: str) -> bool:
        """播放器请求某条视频的流/封面 → 捕获命中的候选 + 后续 LOOKAHEAD 条。

        返回值：**真的捕获到了**才 True（v3.4.16 起需要它来判「要不要走裸流兜底」）。
        """
        if not self.natural_capture:
            return False
        efk = _extract_encfilekey(url)
        if not efk:
            return False
        with self._pending_lock:
            if not self._pending:
                return False
            idx = next((i for i, p in enumerate(self._pending)
                        if p["efk"] == efk), -1)
            if idx < 0:
                return False
            end = min(len(self._pending), idx + 1 + self.LOOKAHEAD)
            batch = self._pending[idx:end]
            del self._pending[idx:end]
        if batch:
            logger.info(f"🎯 播放命中：捕获当前播放 + 后续 {len(batch) - 1} 条缓存")
            for p in batch:
                self._handle(p["vd"], source=p["source"])
            return True
        return False

    def _capture_bare_stream(self, flow: http.HTTPFlow, resp) -> None:
        """（v3.4.16）裸流兜底：只凭播放流 URL 收一条，专治「页面没有可注入的 HTML」。

        为什么必须有这条路：
          微信 4.2 起视频号首页/播放页变成**原生渲染**（实测：全程 0 次
          `channels.weixin.qq.com` 请求、注入 0 次、心跳 0，但 `finder.video.qq.com`
          的 `stodownload` 有 200/206 流）。没有 HTML ⇒ 钩子无处可挂 ⇒ object_desc
          永远拿不到。这条路至少把**能下下来的东西**收进清单，而不是让用户看着
          「视频在播、清单一条没有」。
        代价（必须让用户看得见）：
          拿不到标题/点赞等字段 —— 描述留空（界面显示「未取到标题」），
          身份用 URL 里的 encfilekey 去重（同一视频反复播只收一条）。
        """
        if not self.bare_capture:
            return
        # ★ v3.4.18：页面钩子**已经在工作**时，不再走裸流兜底。
        #   裸流是「页面没有可注入 HTML」时的应急通道：它拿不到 object_desc，
        #   也就没有 decode_key —— 收进来只是清单里多一行「无描述」，
        #   下到 100% 再报「加密无钥匙」，纯噪音。
        #   2026-11-24 实测（微信 4.2 + handleFinder=false）：同一次会话里
        #   bridge 钩子注入后，裸流兜底仍收了 9 条，其中 4 条最终解密失败。
        if self.stat_bridge_html > 0:
            logger.debug("🩹 裸流兜底跳过（视频号页面钩子已注入，"
                         "等 bridge 回传带 decode_key 的完整数据）")
            return
        path = flow.request.path or ""
        # ★ 只有**真视频**才收：`stodownload` 这个路径也用于封面/缩略图
        #   （实测 image/jpg 27KB 也会命中），不加这道闸表里会塞满「0.0MB 的 mp4」。
        ctype = (resp.headers.get("content-type") or "").lower()
        if not ctype.startswith("video/"):
            logger.debug(f"🩹 裸流兜底跳过（不是视频响应：{ctype or '无类型'}）")
            return
        efk = _extract_encfilekey(path)
        key = efk or path[:120]
        with self._bare_lock:
            if key in self._bare_seen:
                return
            self._bare_seen.add(key)
        try:
            qs = parse_qs(urlparse(path).query)
        except Exception:                                    # noqa: BLE001
            qs = {}
        dk = ""
        for k in ("decode_key", "decodekey", "decodeKey"):
            v = qs.get(k)
            if v:
                dk = v[0]
                break
        try:
            size = int(resp.headers.get("content-length") or 0)
        except Exception:                                    # noqa: BLE001
            size = 0
        url = f"https://{flow.request.host}{path}"
        vd = VideoData(url=url, decode_key=dk, size=size)
        logger.info("🩹 未取到标题：该页面没有可注入的 HTML（微信 4.2 原生渲染），"
                    "改按播放流捕获 —— 清单里这条没有标题/点赞数")
        self._handle(vd, source="裸流兜底")

    # ---------- v3.4.4 别名去重（调用方需持有 _seen_lock 的部分见注释） ----------
    def _owner_of_aliases(self, aliases):
        """任一别名已归属的 canonical key；无则 None。**调用方持 _seen_lock**。"""
        for a in aliases:
            owner = self._alias_owner.get(a)
            if owner is not None:
                return owner
        return None

    def _register_aliases(self, aliases, key):
        """把本条视频的全部别名登记到 canonical key。**调用方持 _seen_lock**。"""
        self._owner_aliases.setdefault(key, set()).update(aliases)
        for a in aliases:
            self._alias_owner[a] = key

    def _release_owner_locked(self, key):
        """释放一个 canonical key 及其全部别名。**调用方持 _seen_lock**。"""
        self.seen.discard(key)
        self._dedup_logged.discard(key)
        for a in self._owner_aliases.pop(key, ()):
            if self._alias_owner.get(a) == key:
                self._alias_owner.pop(a, None)

    def _handle(self, vd, source: str):
        # v2.0.4「🖼 下载图片」关闭时：图片直接跳过（不显示、不下载）。
        # 放在去重之前：不占 seen 名额，重新开启开关后同一图片可再捕获。
        if vd.is_image and not self.allow_images:
            logger.info(f"🖼 跳过图片（下载图片已关闭）: {vd.description or '(无描述)'}")
            return
        # ★ v3.4.4：去重不再只看 md5sum/URL。
        #   md5sum 是「某一路转码文件」的哈希，同一条视频换清晰度就变；
        #   feed 对象 ID（oid）才是这一条视频的身份。任一别名命中即同一条。
        key = legacy_key(vd)
        aliases = aliases_of(vd)
        with self._seen_lock:
            owner = key if key in self.seen else None
            if owner is None:
                owner = self._owner_of_aliases(aliases)
            if owner is None:
                self.seen.add(key)
                self._register_aliases(aliases, key)
            else:
                # 重复命中也把新别名补进归属组（下次再换一路清晰度也认得出）
                self._register_aliases(aliases, owner)
        if owner is not None:
            if owner not in self._dedup_logged:
                self._dedup_logged.add(owner)
                logger.info(f"⏭ 重复视频（已捕获过），跳过插行: "
                            f"{vd.description or '(无描述)'}")
            else:
                logger.debug("重复视频，跳过插行")
            # 统计数按 max 刷新（旧版直接 return，列表永远停在第一次的旧值）
            if self.on_duplicate:
                try:
                    self.on_duplicate(vd, owner)
                except Exception:
                    pass
            return
        self.capture_count += 1
        self.last_capture_ts = time.time()
        if self.batch_mode:
            self.batch_count += 1
        logger.info(
            f"🎬 捕获到视频（{source}）: {vd.description or '(无描述)'} "
            f"| oid={short_id(getattr(vd, 'object_id', ''))} "
            f"md5={short_id(getattr(vd, 'video_id', ''))} "
            f"赞={int(getattr(vd, 'like_count', 0) or 0)}")
        logger.debug(f"🧬 捕获结构: {describe_capture(vd)}")
        accepted = True
        if self.on_capture:
            try:
                accepted = self.on_capture(vd, source)
                # ★ v2.2.23：捕获成功计数（供"抓不到"看门狗对比）
                self.stat_captured += 1
            except Exception:
                accepted = True
        if accepted is False:
            # 列表已满被 GUI 拒收（v2.0.17：满档 = 不再加载后续视频）。
            # 关键：撤回「已见」标记 —— 否则用户调高档位后重新拉取时，
            # 这条会被内存去重永远挡掉，等于白拉。
            with self._seen_lock:
                self._release_owner_locked(key)
            self.rejected_count += 1
            if self.rejected_count in (1, 10, 50) or self.rejected_count % 100 == 0:
                logger.warn(f"📵 列表已满，本条未加载"
                            f"（累计未加载 {self.rejected_count} 条；"
                            "调高「列表上限」后重新拉取即可加载）")
            return
        if self.auto_download:
            # ★ v2.2.5：自动下载也必须过授权门禁
            #
            #   客户报障（2026-10-23）：「当前 2.2.4 显示未授权，为何还能下载视频」
            #   根因：这里直接 self.pipeline.submit(vd)，
            #   **绕过了 GUI 的 _submit_record() 授权门禁** ——
            #   未授权时只要 auto_download 为真就能下载。
            #   现在加一道 license_check 回调（GUI 传 _has_download_license），
            #   未授权一律不提交，并只提示一次（自动下载不能刷屏）。
            if self.license_check is not None:
                try:
                    _ok = bool(self.license_check())
                except Exception:
                    _ok = False
                if not _ok:
                    if not getattr(self, "_unlic_skip_logged", False):
                        self._unlic_skip_logged = True
                        logger.warn("🔒 未授权：可捕获但不会下载（自动下载已跳过）。"
                                    "激活授权码后自动恢复。")
                    return
            if self.duplicate_check and self.duplicate_check(vd):
                if key not in self._dedup_logged:
                    self._dedup_logged.add(key)
                    logger.info(f"⏭ 重复视频（列表中已有），跳过自动下载: "
                                f"{vd.description or '(无描述)'}")
            else:
                self.pipeline.submit(vd)
        else:
            logger.info("已加入待下载列表（GUI 模式不自动下载，请在界面点选后下载）")

    def release_seen(self, video_ids):
        """删记录后释放 seen 名额，使这些视频可被**重新捕获**（v2.0.18 修复）。

        背景（2026-10-16 用户报告的真实故障）：
          客户在旗舰版下抓到 3000 条 → 删掉所有记录 → 重新打开视频号
          → 清单不动。根因是 `seen` 是内存集合、只增不减，而删记录只清了
          GUI 侧索引，没通知 addon；于是同一批视频全部命中 seen 被跳过。

        与既有的「满档拒收撤回已见标记」（见 _handle 里 accepted is False 分支）
        是同一根因的另一个入口：**凡是把记录从列表移除，都要释放 seen**。
        """
        ids = [v for v in (video_ids or []) if v]
        if not ids:
            return 0
        released = 0
        with self._seen_lock:
            for vid in ids:
                # ★ v3.4.4：调用方可能传裸 video_id（旧契约），也可能传带前缀
                #   的别名（GUI 删记录时会把整组别名一起传）。两种都要能释放。
                owner = None
                for cand in (vid, PREFIX_MD5 + str(vid),
                             PREFIX_OID + str(vid),
                             PREFIX_NONCE + str(vid),
                             PREFIX_URL + str(vid)):
                    if cand in self.seen:
                        owner = cand
                        break
                    if cand in self._alias_owner:
                        owner = self._alias_owner[cand]
                        break
                if owner is not None:
                    if owner in self.seen:
                        released += 1
                    self._release_owner_locked(owner)
                else:
                    self._dedup_logged.discard(vid)
        return released

    def clear_seen(self):
        """清空全部 seen（「删除全部记录」时调用）——返回清掉的条目数。

        比逐个 release_seen 更彻底：`seen` 里可能残留**列表里已无**的 key
        （例如满档被拒后又被其他路径留在 seen 的、或候选缓存过的），
        只按记录逐个释放清不掉它们，会导致后续拉取被静默跳过。
        """
        with self._seen_lock:
            n = len(self.seen)
            self.seen.clear()
            self._alias_owner.clear()
            self._owner_aliases.clear()
            self._dedup_logged.clear()
        return n

    def _rewrite_plain_body(self, resp, raw: bytes):
        """改写响应体为**明文**，并保证 Content-Length 与实际发送字节一致。

        ★★★ P68（2026-11-13，客户报「开嗅探视频号完全播不了」）：
        mitmproxy 的 `resp.content` setter 会按残留的 `Content-Encoding` 头
        把写入的明文**重新压缩**。若此时再把 Content-Length 设成「明文长度」，
        就会出现「声明 9431B / 实发 3686B(gzip)」—— 客户端一直等那多出来的
        字节，HTTP 响应永久挂起：`domcontentloaded` 不触发、播放器不初始化、
        一个视频流请求都不会发。关掉嗅探走直连就恢复正常。

        实测（channels.weixin.qq.com/finder-preview/pages/sph，Accept-Encoding: gzip）：
            修复前  content-length=9431  content-encoding=gzip  实收=3686  ✗
            经 Clash content-length=1100  content-encoding=gzip  实收=1100  ✓

        修法：先删压缩/分块声明 → 再写明文 → 长度按最终明文算。
        客户端发过 Accept-Encoding 也不要求服务端必须压缩，返回明文是合法的。
        """
        for h in ("Content-Encoding", "Transfer-Encoding"):
            if h in resp.headers:
                del resp.headers[h]
        resp.content = raw
        resp.headers["Content-Length"] = str(len(raw))

    # ---------- ③' LiteApp 运行时注入（微信 4.2 小程序渲染） ----------
    def _inject_liteapp_loader(self, flow: http.HTTPFlow):
        """给 LiteApp 的 libpag SDK 追加运行时钩子（v3.4.20）。

        与 `_inject_js` 的区别：这里**不改原代码、只在末尾追加**。
        SDK 是第三方压缩过的 JS，正则替换风险太大；追加一个自执行函数，
        即使我们的钩子写错，也顶多是「钩子不生效」，不会让视频号白屏。
        """
        resp = flow.response
        if resp is None:
            return
        if resp.status_code != 200:
            logger.debug(f"🛰️ LiteApp SDK 返回 {resp.status_code}（无 body，跳过注入）")
            return
        if getattr(resp, "stream", False):
            logger.debug("🛰️ LiteApp SDK 走流式转发（异常），跳过注入")
            return
        ctype = (resp.headers.get("content-type") or "").lower()
        if "javascript" not in ctype and "text/" not in ctype:
            logger.debug(f"🛰️ LiteApp SDK content-type 异常（{ctype[:30]}），跳过注入")
            return
        try:
            body = resp.content or b""
            if not body:
                return
            if liteapp.MARKER.encode() in body:
                return
            new_body = liteapp.append_loader(body)
            # 追加后必须重算长度，并让浏览器**不要**再缓存旧 SDK ——
            # 否则下次直接命中缓存，钩子又没了（与页面 HTML 的 P77 同源问题）。
            for h in ("ETag", "Last-Modified", "Expires"):
                if h in resp.headers:
                    del resp.headers[h]
            resp.headers["Cache-Control"] = "no-store"
            self._rewrite_plain_body(resp, new_body)
            if not getattr(self, "_liteapp_hooked", False):
                self._liteapp_hooked = True
                # ★ v3.4.24：用户要求「新旧微信后台自动适配」—— 成功信号
                #   不再弹到界面日志（对客户没有可执行信息），只落文件日志。
                logger.log_file("ok", liteapp.summary_line())
        except Exception as e:                       # noqa: BLE001
            # 同理：注入失败也不打 warn 吓人（它不影响正常播放），留档即可。
            logger.log_file("warn",
                            f"LiteApp 钩子注入失败（不影响正常播放）: {e}")

    # ---------- ③ JS 注入 ----------
    def _inject_js(self, flow: http.HTTPFlow):
        if self.injected:
            return
        # 流式响应没有 body 可改（v3.4.1）；HTML 正常远小于 1MB，走到这里
        # 说明是异常大的页面，宁可放弃注入也别把它读坏
        if getattr(flow.response, "stream", False):
            logger.warn("JS 注入跳过：该页面走了流式转发（体积过大）")
            return
        try:
            content = flow.response.content.decode("utf-8", errors="ignore")

            media_hook = (
                "get media(){\n"
                "    if(this.objectDesc){\n"
                '        fetch("https://wxapp.tc.qq.com/res-downloader/wechat?type=1", {\n'
                '          method: "POST",\n'
                '          mode: "no-cors",\n'
                "          body: JSON.stringify(this.objectDesc)\n"
                "        });\n"
                "    };\n"
            )
            comment_hook = (
                "\nasync finderGetCommentDetail(\\1) {\n"
                "    var res = await\\2;\n"
                "    if (res?.data?.object?.objectDesc) {\n"
                '        fetch("https://wxapp.tc.qq.com/res-downloader/wechat?type=2", {\n'
                '          method: "POST",\n'
                '          mode: "no-cors",\n'
                "          body: JSON.stringify(res.data.object.objectDesc)\n"
                "        });\n"
                "    }\n"
                "    return res;\n"
                "}async\n"
            )
            new_content, n_media = self.media_regex.subn(media_hook, content)
            new_content, n_comment = self.comment_regex.subn(comment_hook, new_content)

            if n_media or n_comment:
                self._rewrite_plain_body(flow.response,
                                         new_content.encode("utf-8"))
                self.injected = True
                logger.ok(f"✅ JS 注入成功（media 钩子 {n_media} 处 / 评论钩子 {n_comment} 处），JS 回调嗅探已激活")
            else:
                logger.warn("未找到 JS 注入点（微信版本可能已变化）——自动回退到 API 直嗅模式")
        except Exception as e:
            logger.error(f"JS 注入失败: {e}")

    # ---------- ④ bridge 钩子注入（2.7 方案） ----------
    def _inject_bridge_hook(self, flow: http.HTTPFlow):
        """往 HTML 页面的 </head> 前注入 WeixinJSBridge.invoke 包装器。"""
        # 流式响应没有 body 可改（v3.4.1）
        if getattr(flow.response, "stream", False):
            logger.warn("bridge 注入跳过：该页面走了流式转发（体积过大）")
            return
        try:
            content = flow.response.content.decode("utf-8", errors="ignore")
            if "__sphdl_hooked" in content:
                return  # 已注入（理论上不会重复）
            if "</head>" in content:
                new_content = content.replace("</head>", self.bridge_js + "\n</head>", 1)
            else:
                new_content = content + self.bridge_js
            if new_content != content:
                self._rewrite_plain_body(flow.response,
                                         new_content.encode("utf-8"))
                self.bridge_hooked_pages += 1
                logger.ok(
                    f"🌉 bridge 钩子已注入 #{self.bridge_hooked_pages}: "
                    f"{flow.request.host}{flow.request.path[:60]}"
                )
        except Exception as e:
            logger.error(f"bridge 钩子注入失败: {e}")
