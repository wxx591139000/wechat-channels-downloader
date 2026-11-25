"""微信 4.2 LiteApp（视频号小程序渲染）注入 —— 借鉴 ltaoo/wx_channels_download #611。

**为什么需要这个模块**

v3.4.18 的解法是「把 `featureSwitch.handleFinder` 改成 false，让视频号回落网页
渲染」，确实能抓，但那是**改微信自己的配置**：客户升级微信会被重新下发，
每次都要再改一遍。

上游 ltaoo 走了另一条路（2026-11-23 合并，commit `faf36a3` / PR #611）：
**不碰配置，直接给 LiteApp 的运行时打补丁**。他观察到的关键事实是：

1. LiteApp 页面的 origin 是 `https://liteapp.weixin.qq.com`，路径形如
   `/a/finder/wxalite<hash>/...`；
2. 这个页面会从 `res.wx.qq.com` 加载 libpag SDK：
   `^/t/wx_fed/cdn_libs/res/libpag/[^/]+/libpag(?:\\.min)?\\.js$`
   —— **这个请求走代理，且响应体是纯 JS，可以放心改写**；
3. 页面里业务 API 挂在 webpack 模块上（`window.webpackChunk` + `#app.__vue_app__`），
   方法名稳定：`finderInit` / `finderGetCommentDetail` / `finderPcFlow` / …
   `finderGetCommentDetail` 返回的 `result.data.object` 就是当前这条视频，
   里面带 `objectDesc`（也就带了解密要用的 key）。

**我们融合了什么、没融合什么**

- 融合：SDK 注入点 + 「只包不改」的方法包装 + 通过 `res.wx.qq.com` 上的
  假路径把数据送回代理（跨域由我们自己的响应头放行，和上游同一套路）。
- 没融合：上游那套把网页版 App 重新挂进 LiteApp 页面再画下载按钮的
  完整前端（runtime.js + components.js + 项目资源 bootstrap，几万行）。
  我们只需要**拿数据**，不需要在微信界面里画按钮 —— 界面是我们自己的 Tk。

**边界（照实说）**

- 微信随时可能改 webpack 结构/方法名；包装失败时 JS 会静默 `giveup`，
  日志里只留一行 debug。所以 `handleFinder=false` 仍然是兜底方案，
  两条路并存。
- 不打包票：这个模块只负责「把 LiteApp 里的 objectDesc 捞出来」，
  后面的下载/解密复用原有管线（Isaac64 + decode_key）。
"""
import re

#: LiteApp 页面 origin（JS 里也用这个值做前置判断，防止往普通网页乱注入）
LITEAPP_ORIGIN = "https://liteapp.weixin.qq.com"

#: LiteApp 从 res.wx.qq.com 拉 libpag SDK 的路径（上游用的同一条正则）
SDK_PATH_RE = re.compile(
    r"^/t/wx_fed/cdn_libs/res/libpag/[^/]+/libpag(?:\.min)?\.js$")

#: 我们自己的数据回传端点（挂在 res.wx.qq.com 上，靠代理直接 mock 掉）
CAPTURE_PATH = "/__sphdl/liteapp/capture"

#: 注入标记：已经注入过就别再叠一层
MARKER = "__sphdl_liteapp__"


def is_sdk_request(host: str, path: str) -> bool:
    """这个请求是不是 LiteApp 的 libpag SDK？"""
    h = (host or "").lower()
    return (h == "res.wx.qq.com" or h.endswith(".res.wx.qq.com")) \
        and bool(SDK_PATH_RE.match(path or ""))


def is_capture_request(host: str, path: str) -> bool:
    """这个请求是不是我们注入的 JS 在回传数据？"""
    h = (host or "").lower()
    return (h == "res.wx.qq.com" or h.endswith(".res.wx.qq.com")) \
        and (path or "").startswith(CAPTURE_PATH)


def cors_headers(extra: dict | None = None) -> dict:
    """回给 LiteApp 页面的响应头。

    ★ 必须带 `Access-Control-Allow-Origin: liteapp.weixin.qq.com`：
      页面在 liteapp 域，请求发到 res.wx.qq.com，是跨域；不带就是 CORS 失败，
      fetch 静默 reject（`try{}catch{}` 里连报错都看不到）。
    """
    h = {
        "Access-Control-Allow-Origin": LITEAPP_ORIGIN,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Cache-Control": "no-store",
    }
    if extra:
        h.update(extra)
    return h


#: 注入到 libpag SDK 末尾的运行时（自执行，幂等）。
#:
#: 设计原则：**只包不改** —— 保留原函数、原 closure，只在拿到结果后旁听一份。
#: 任何一步失败都不抛给页面（页面要是被我们弄挂，用户就看不到视频号了）。
LOADER_JS = r"""
;(function () {
  try {
    if (typeof window === "undefined" || typeof document === "undefined") return;
    // 只在 LiteApp 页面生效：普通视频号网页加载这个 SDK 时什么都不做。
    if (location.origin !== "https://liteapp.weixin.qq.com") return;
    if (window.__sphdl_liteapp__) return;
    var st = window.__sphdl_liteapp__ = {stage: "waiting", methods: 0, tries: 0};
    var ENDPOINT = "https://res.wx.qq.com" + "/__sphdl/liteapp/capture";
    function post(obj) {
      try {
        var s = JSON.stringify(obj);
        if (s.length > 4 * 1024 * 1024) return;   // 超大 payload 不发，别拖慢播放
        fetch(ENDPOINT, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: s
        }).catch(function () {});
      } catch (e) {}
    }
    function status(stage, extra) {
      st.stage = stage;
      var body = {kind: "status", stage: stage, methods: st.methods, tries: st.tries};
      if (extra) for (var k in extra) body[k] = extra[k];
      post(body);
    }
    // 抓到的 feed 原样送回代理，交给 Python 侧的 objectDesc 解析器
    function send_feed(method, obj) {
      if (!obj || typeof obj !== "object") return;
      var od = obj.objectDesc || obj.object_desc || null;
      if (od) post({method: method, objectDesc: od});
      else post({method: method, raw: obj});     // 结构不认识时留证据给日志
    }
    function find_proto(req) {
      var proto = null;
      Object.keys(req.m || {}).forEach(function (id) {
        if (proto) return;
        var src = "";
        try { src = req.m[id].toString(); } catch (e) { return; }
        if (src.indexOf("finderGetCommentDetail") < 0) return;
        var exp = null;
        try { exp = req(id); } catch (e) { return; }
        Object.keys(exp || {}).forEach(function (k) {
          var v = exp[k];
          if (typeof v === "function" && v.prototype
              && v.prototype.finderGetCommentDetail) proto = proto || v.prototype;
        });
      });
      return proto;
    }
    var NAMES = [
      "finderGetCommentDetail", "finderPcFlow", "finderGetRecommend",
      "finderGetInteractionedFeedList", "finderGetFeedH5Url",
      "finderUserPage", "finderLiveUserPage", "finderGetLiveInfo"
    ];
    function grab() {
      var app = document.querySelector("#app");
      if (!app || !app.__vue_app__) return false;
      if (!window.webpackChunk) return false;
      var req = null;
      try {
        window.webpackChunk.push([["__sphdl_" + Date.now()], {},
          function (r) { req = r; }]);
      } catch (e) { return false; }
      if (!req || !req.m) return false;
      var proto = find_proto(req);
      if (!proto) return false;
      var n = 0;
      NAMES.forEach(function (name) {
        var d = Object.getOwnPropertyDescriptor(proto, name);
        if (!d || typeof d.value !== "function" || !d.configurable) return;
        var orig = d.value;
        try {
          Object.defineProperty(proto, name, {
            configurable: d.configurable,
            enumerable: d.enumerable,
            writable: d.writable,
            value: async function () {
              var r = await orig.apply(this, arguments);
              try {
                var data = r && r.data;
                send_feed(name, data && (data.object || data));
              } catch (e) {}
              return r;
            }
          });
          n++;
        } catch (e) {}
      });
      st.methods = n;
      if (n > 0) { status("installed"); return true; }
      return false;
    }
    var timer = setInterval(function () {
      st.tries++;
      try {
        if (grab()) {
          clearInterval(timer);
          status("ready");
          return;
        }
      } catch (e) {}
      // 150 秒还找不到就放弃（页面可能根本不是 LiteApp 的视频号）
      if (st.tries >= 600) { clearInterval(timer); status("giveup"); }
    }, 250);
  } catch (e) {}
})();
"""


def append_loader(js: bytes) -> bytes:
    """把运行时追加到 SDK 源码末尾（幂等）。

    ★ 追加而不是替换：SDK 自己的代码一个字节都不动，出问题最多是
      「我们的钩子没生效」，不会把页面搞坏。
    """
    if not js:
        return js
    if MARKER.encode() in js:
        return js
    tail = LOADER_JS.encode("utf-8")
    sep = b"\n;" if not js.endswith(b"\n") else b";"
    return js + sep + tail


def summary_line() -> str:
    """给 GUI/日志用的一句话。"""
    return ("🛰️ LiteApp 钩子已就绪：微信 4.2 小程序渲染下也能取到 objectDesc"
            "（无需改微信配置；取不到时仍可用【🔧 微信 4.2 兼容】兜底）")


def selftest() -> list[tuple[str, bool, str]]:
    """离线自检（打包自检 + 回归都用它，不碰网络）。"""
    out = []

    def ck(name, cond, detail=""):
        out.append((name, bool(cond), detail))

    real = "/t/wx_fed/cdn_libs/res/libpag/3.4.9/libpag.min.js"
    ck("SDK 路径命中（min）", is_sdk_request("res.wx.qq.com", real))
    ck("SDK 路径命中（非 min）",
       is_sdk_request("res.wx.qq.com",
                      "/t/wx_fed/cdn_libs/res/libpag/1.0/libpag.js"))
    ck("别的 res.wx.qq.com 资源不误伤",
       not is_sdk_request("res.wx.qq.com", "/t/wx_fed/cdn_libs/res/other.js"))
    ck("别的域名不误伤", not is_sdk_request("channels.weixin.qq.com", real))
    ck("回传路径识别", is_capture_request("res.wx.qq.com", CAPTURE_PATH))
    ck("回传路径带查询串也认",
       is_capture_request("res.wx.qq.com", CAPTURE_PATH + "?t=1"))
    ck("普通路径不误判", not is_capture_request("res.wx.qq.com", "/t/x.js"))

    src = b'console.log("libpag");'
    got = append_loader(src)
    ck("注入后原字节仍在", src in got)
    ck("注入带标记", MARKER.encode() in got)
    ck("重复注入不叠加", append_loader(got) == got)
    ck("空 body 不炸", append_loader(b"") == b"")
    ck("运行时只认 liteapp 域", "liteapp.weixin.qq.com" in LOADER_JS)
    ck("运行时把数据发回代理", CAPTURE_PATH in LOADER_JS)
    ck("运行时包 finderGetCommentDetail",
       "finderGetCommentDetail" in LOADER_JS)
    ck("CORS 放行 liteapp 域",
       cors_headers().get("Access-Control-Allow-Origin") == LITEAPP_ORIGIN)
    return out
