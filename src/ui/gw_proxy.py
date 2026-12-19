#!/usr/bin/env python3
"""fnOS 桌面同源网关代理：unix socket → 本机 TCP 端口。

为什么需要它
------------
fnOS 桌面页面是 **HTTPS**（https://<host>:5443/）。浏览器规定 HTTPS 页面不能内嵌
明文 HTTP 的 iframe（混合内容）→ 直接把 `http://<nas>:8888/` 塞进 iframe 会被拦截，
只能退化成「新标签页打开」。

fnOS 自己提供了同源网关机制（FnDesk / QLink2Desktop / FnStyle 都在用）：
应用声明 `gatewaySocket` + `gatewayPrefix`，网关把 `/app/<name>/*` 整段转发到
应用自己的 unix socket → URL 始终是 `https://<host>:5443/app/<name>/`，
**与桌面同源同协议**，iframe 内嵌毫无障碍。

本脚本就是那个 unix socket 服务：接 HTTP 请求 → 转发到容器端口 → 回响应。

路径改写
--------
容器里的 SPA 用的是**绝对路径**（如 `/assets/index-xxx.js`、`/favicon.ico`），
而网关路径是 `/app/pansou/assets/xxx.js`。若原样转发，容器会 404。
→ 本代理把请求路径里的 `/app/<prefix>` 剥掉后再发给容器。

用法:
    python3 gw_proxy.py --sock <unix.sock> --target <http://127.0.0.1:PORT> \
                         --prefix /app/<name>

设计要点
--------
* **每个应用一个 socket**（网关按 app_service.gateway_socket 精确定位，
  且前缀剥离决定了不同应用无法共享同一 socket）。
* 纯标准库，NAS 上有 python3.11。
* 崩溃自愈：主线程守护，socket 文件残留时先 unlink。
"""
import argparse
import http.client
import os
import re
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.parse

# 需要透传的请求头（HOP_BY_HOP 之外的都带上）
# ⚠️ 故意**不**透传 accept-encoding：后端若返回 gzip，我们会丢掉 content-encoding
#   响应头 → 浏览器把 gzip 当明文解析 → 乱码/白屏。
#   → 请求不带 accept-encoding，后端就返回明文，content-encoding 自然不存在。
PASS_HEADERS = (
    "accept", "accept-language", "user-agent",
    "cookie", "authorization", "referer", "origin", "x-requested-with",
    "content-type", "range", "if-modified-since", "if-none-match",
)
# 不透传的响应头（Connection/Transfer-Encoding 由我们自己重写）
SKIP_RESP_HEADERS = {
    "connection", "keep-alive", "transfer-encoding", "upgrade",
    "content-length", "content-encoding", "proxy-authenticate",
    "proxy-authorization", "te", "trailer",
}

# 🔴🔴🔴 iframe 阻断头 —— 必须剥掉，否则桌面内嵌直接空白。
#    浏览器规则：X-Frame-Options: DENY/SAMEORIGIN 与 CSP 的 frame-ancestors
#    会直接**拒绝**把响应嵌进 iframe（不是警告，是拒绝）。
#    实测 trackferry(18561) 回：X-Frame-Options: DENY +
#      Content-Security-Policy: default-src 'self'; ...; frame-ancestors 'none';
#    → 不剥这两个头，桌面图标点开就是白屏。
#    同源网关（https://host:5443/app/<name>/）本来就是同源 → 剥掉是安全的。
SKIP_RESP_HEADERS |= {"x-frame-options"}

# CSP 头需要**改写**而不是整条丢弃：
#   - 整条丢掉 → 页面自身的 CSP 保护失效（不是我们想要的）
#   - 保留      → frame-ancestors 'none' 会阻止 iframe
#   → 只把 frame-ancestors 子句去掉，其余原样保留。
_CSP_FRAME_ANCESTORS_RE = re.compile(
    r";?\s*frame-ancestors\s+[^;]*", re.IGNORECASE)


def _strip_frame_ancestors(csp: str) -> str:
    """从 CSP 头里摘掉 frame-ancestors 子句，其余 directives 原样保留。"""
    if not csp or "frame-ancestors" not in csp.lower():
        return csp
    out = _CSP_FRAME_ANCESTORS_RE.sub("", csp).strip()
    # 清掉可能残留的空 directive（连续分号）
    while ";;" in out:
        out = out.replace(";;", ";")
    return out.strip(";").strip()


class ProxyHandler(socketserver.StreamRequestHandler):
    """一个连接一个线程，读完请求 → 转发 → 回响应。"""

    # 由 serve() 注入
    target_host = "127.0.0.1"
    target_port = 0
    prefix = ""
    target_scheme = "http"
    timeout = 60
    debug = False
    # HTML 改写：给绝对路径资源加前缀（让它们落到网关前缀下）
    rewrite_html = True
    # 🔴 默认**不**注入 <base>：<base> 会改变 CSS 内相对 url() 的解析基准，
    #    导致 Next.js 的 ../media/x.woff2 解析成 /media/x.woff2 → 404。
    inject_base = False

    def _log(self, *a):
        if self.debug:
            print("[gw]", *a, flush=True)

    # 🔴 入站路径日志（排查用）：每个进来的请求路径记一行。
    #    定位「浏览器请求了无前缀路径」这类问题的唯一可靠手段 ——
    #    因为 404 是浏览器侧发起的，代理侧只能看到「我收到了什么」。
    access_log = None

    def _alog(self, line):
        if not self.access_log:
            return
        try:
            with open(self.access_log, "a") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _read_request(self):
        """读请求行 + 头 + body。返回 (method, path, headers, body) 或 None。"""
        line = self.rfile.readline()
        if not line:
            return None
        line = line.decode("latin1", "replace").strip()
        if not line:
            return None
        parts = line.split(" ", 2)
        if len(parts) < 2:
            return None
        method, target = parts[0], parts[1]
        version = parts[2] if len(parts) > 2 else "HTTP/1.1"

        headers = {}
        while True:
            h = self.rfile.readline()
            if not h or h in (b"\r\n", b"\n"):
                break
            s = h.decode("latin1", "replace")
            if ":" in s:
                k, v = s.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        body = b""
        if headers.get("content-length"):
            try:
                n = int(headers["content-length"])
            except ValueError:
                n = 0
            if n > 0:
                body = self.rfile.read(n)
        elif headers.get("transfer-encoding", "").lower() == "chunked":
            while True:
                sz = self.rfile.readline().strip()
                try:
                    size = int(sz, 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(size)
                self.rfile.readline()
        return method, target, version, headers, body

    def _strip_prefix(self, path):
        """剥掉网关前缀，容器只认根路径。"""
        if self.prefix and path.startswith(self.prefix):
            rest = path[len(self.prefix):]
            return rest if rest.startswith("/") else "/" + rest
        return path

    # 🔴 需要加前缀的**绝对路径根**。
    #    容器产物里的路径以这些根开头时，一律加上网关前缀 → 代理剥前缀后
    #    容器收到的就是它原本认识的路径。
    _ASSET_ROOTS = (
        "/assets/", "/_next/", "/static/", "/_app/", "/favicon.ico",
        "/manifest.json", "/manifest.webmanifest", "/robots.txt",
        "/icons/", "/images/", "/img/", "/_nuxt/", "/sw.js",
        "/service-worker.js", "/workbox-", "/apple-touch-icon",
        # API 类：PanSou 的 /api/health、OpenList 的 /api/fs/list
        "/api/", "/upload", "/uploads/", "/pub/", "/dav/", "/d/", "/s/",
        # 🔴 应用内路由（LunaTV 的 /register、/login、/admin 等）
        #    这些是 SPA 的前端路由，必须带前缀 → 剥前缀后容器收到 /register ✅
        "/login", "/register", "/admin", "/dashboard", "/settings",
        "/user", "/users", "/profile", "/logout", "/search", "/video",
        "/favicon",
    )

    # 🔴🔴🔴 Vite/Rolldown 产物的「相对资源路径」（**无前导斜杠**）。
    #
    #    OpenList 的 bundle 里字面量是 "assets/xxx.js"（不带 /），
    #    preload-helper 运行时用：
    #        `${window.__dynamic_base__}/` + e
    #    拼出绝对 URL。__dynamic_base__ 来自 OPENLIST_CONFIG.cdn（默认空）
    #    → 拼成 "/assets/xxx.js" → 少网关前缀 → 404。
    #
    #    🔴 正确做法（实测最优）：**改 __dynamic_base__**，而不是改字面量。
    #       改字面量会双重前缀（__dynamic_base__ 已经带前缀了）。
    #       见 _patch_dynamic_base()。
    _REL_ASSET_ROOTS = (
        "assets/", "_next/", "static/", "icons/", "images/", "img/",
        "_nuxt/", "favicon.ico", "manifest.json",
    )

    def _needs_prefix(self, u):
        """判断这个绝对路径是否需要加网关前缀。"""
        if not u or not u.startswith("/") or u.startswith("//"):
            return False
        if u.startswith(self.prefix + "/") or u == self.prefix:
            return False
        return any(u.startswith(r) for r in self._ASSET_ROOTS)

    def _rewrite_text_paths(self, txt):
        """🔴 通用路径重写：把文本里所有**字符串字面量形式的绝对路径**加前缀。

        为什么必须做（三种载体都要覆盖）：
        ① HTML 属性：src="/assets/x.js" → src="/app/pansou/assets/x.js"
        ② JSON 字面量（OpenList 的 preloads 数组）：
           {"attrs":{"src":"/assets/index-xxx.js"}} → 同样替换
        ③ 内联 JS 字符串（LunaTV 的 __next_f.push）：
           "[\"/_next/static/chunks/a.js\"]" → 同样替换

        ⚠️ 只改**以 / 开头且命中已知路径根**的字符串，
           避免误伤普通文本（如 "abc/def"、正则、URL 片段）。

        🔴🔴🔴 **绝不能改「无前导斜杠」的相对路径**（如 "assets/xxx.js"）：
           Vite 的 preload-helper 会用
               `${window.__dynamic_base__}/` + "assets/xxx.js"
           拼 URL。__dynamic_base__ 由 _patch_dynamic_base() 设成带前缀的值，
           若这里再改字面量 → 双重前缀 → /app/openlist/app/openlist/assets/...
           → 又 404。
           → 正确解法见 _patch_dynamic_base()。
        """
        import re
        pfx = self.prefix

        def _fix_str(m):
            # group(1)=引号, group(2)=可能存在的反斜杠, group(3)=路径
            q, esc, val = m.group(1), m.group(2) or "", m.group(3)
            if self._needs_prefix(val):
                return "%s%s%s%s" % (q, esc, pfx + val, q)
            return m.group(0)

        # 字符串字面量："/xxx" 或 '/xxx' 或 `xxx`
        # 兼容 JSON 内联 JS 里的转义形式：\"/xxx\"
        # 🔴🔴🔴 **必须包含反引号**（模板字面量）：
        #    实测 LunaTV 的 chunk: fetch(`/api/cache?key=${encodeURIComponent(e)}`)
        #    漏了反引号 → /api/cache 不加前缀 → 请求打到 fnOS → 405
        #    ⚠️ 路径里可能含模板表达式 ${...}，要**整体跳过**，
        #       否则 $ 会被当成路径终止符 → 匹配失败。
        return re.sub(r'(["\'`])(\\?)(/(?!/)(?:[^"\'`\s<>]|\$\{[^}]*\})*)\1',
                      _fix_str, txt)

    def _patch_dynamic_base(self, txt):
        """🔴🔴🔴 设置 Vite 的 __dynamic_base__ / OPENLIST_CONFIG.cdn → 带网关前缀。

        这是 OpenList 41 个资源 404 的**单点修复**。

        实测证据：
          · OpenList 的 preload-helper-DYcUnP3D.js：
                var e = e => `${window.__dynamic_base__}/` + e
          · index.html 内联脚本：
                window.OPENLIST_CONFIG = { cdn: '', base_path: '/', ... }
                window.__dynamic_base__ = window.OPENLIST_CONFIG.cdn || ""
          · __vite__mapDeps 数组里全是 "assets/xxx.js"（无前导斜杠）
          · 浏览器实际请求：https://host:5443/assets/entry-D0lyh5Zr.js（无前缀）→ 404

        → 把 cdn 设成 '/app/openlist' 后，
          preload-helper 拼出 '/app/openlist/assets/xxx.js' ✅

        🔴 为什么要改 **cdn** 而不是直接改 __dynamic_base__：
           HTML 里是**间接赋值** `__dynamic_base__ = OPENLIST_CONFIG.cdn || ""`，
           改字面量不会生效（每次读取都从 cdn 取）→ 必须改 cdn。
           同时也改**直接赋值**的情况（兜底）。
        """
        import re
        pfx = self.prefix
        n = 0

        # ① cdn: ''  →  cdn: '/app/openlist'
        #    （__dynamic_base__ 间接赋值时的真源头）
        def _fix_cdn(m):
            nonlocal n
            key, q, val = m.group(1), m.group(2), m.group(3)
            if val.startswith(pfx):
                return m.group(0)
            # 非空且不是纯根路径 → 可能是 CDN 域名，别动
            if val and not val.startswith("/"):
                return m.group(0)
            n += 1
            return "%s%s%s%s" % (key, q, pfx, q)

        pat_cdn = re.compile(r'(["\']?cdn["\']?\s*:\s*)(["\'])([^"\']*)\2', re.I)
        txt = pat_cdn.sub(_fix_cdn, txt)

        # ② window.__dynamic_base__ = "..."  （直接赋值时的兜底）
        pat_db = re.compile(
            r'(window\.__dynamic_base__\s*=\s*)(["\'])([^"\']*)\2', re.I)

        def _fix_db(m):
            nonlocal n
            val = m.group(3)
            if val.startswith(pfx):
                return m.group(0)
            if val and not val.startswith("/"):
                return m.group(0)
            n += 1
            return '%s%s%s%s' % (m.group(1), m.group(2), pfx, m.group(2))

        txt = pat_db.sub(_fix_db, txt)

        if n:
            self._log("dynamic_base patched (%d) -> %s" % (n, pfx))
        return txt

    def _prefix_asset_paths(self, txt):
        """把 HTML 里指向本站绝对路径的引用加上网关前缀（属性形式）。

        为什么必须做：<base> 只影响**相对路径**，对 "/assets/x.js" 这种
        绝对路径无效 —— 浏览器照样请求 https://host:5443/assets/x.js，
        少了 /app/<name> 前缀 → 网关无此路由 → 404 → 页面白屏。

        对照：niudao 用相对路径（styles.css / app.js）+ 服务端替换 <base>，
        所以它天生没问题；Docker 里的 SPA 是 Vite/Next 打包产物，资源全是绝对路径。
        """
        import re

        pfx = self.prefix

        def _needs_prefix(u):
            if not u.startswith("/") or u.startswith("//"):
                return False
            if u.startswith(pfx + "/") or u == pfx:
                return False
            return any(u.startswith(r) for r in self._ASSET_ROOTS)

        # src="/xxx" / href="/xxx" / src='/xxx' —— 属性名独立匹配，值里的引号单独捕获
        def _fix_attr(m):
            attr, quote, val = m.group(1), m.group(2), m.group(3)
            if _needs_prefix(val):
                val = pfx + val
            return "%s=%s%s%s" % (attr, quote, val, quote)

        txt = re.sub(r'\b(src|href)\s*=\s*(["\'])(/[^"\'\s>]*)\2', _fix_attr, txt)

        # srcset="a.png 1x, b.png 2x"
        def _fix_srcset(m):
            parts = []
            for chunk in m.group(2).split(","):
                chunk = chunk.strip()
                if not chunk:
                    continue
                bits = chunk.split(None, 1)
                u = bits[0]
                if _needs_prefix(u):
                    u = pfx + u
                parts.append((u + " " + bits[1]).strip() if len(bits) > 1 else u)
            return 'srcset="%s"' % ", ".join(parts)

        txt = re.sub(r'\bsrcset\s*=\s*(["\'])([^"\']*)\1', _fix_srcset, txt)

        # CSS 里的 url(/assets/...)
        def _fix_css_url(m):
            q, u = m.group(1), m.group(2)
            if _needs_prefix(u):
                u = pfx + u
            return "url(%s%s%s)" % (q, u, q)

        txt = re.sub(r'url\(\s*(["\']?)(/[^)"\'\s]+)\1\s*\)', _fix_css_url, txt)
        return txt

    def _rewrite_html(self, body, content_type):
        """重写 HTML：给绝对路径静态资源加前缀；按需注入 <base>。

        🔴 为什么**默认不注入 <base>**：
        <base> 会改变**所有相对 URL 的解析基准**，包括 CSS 文件内部的
        url(../media/x.woff2)。LunaTV 的字体就是这么丢的：
            CSS 在 /app/lunatv/_next/static/chunks/x.css
            无 base → ../media/x.woff2 = /app/lunatv/_next/static/media/x.woff2 ✅
            有 base=/app/lunatv/ → ../media/x.woff2 = /media/x.woff2 ❌ 404
        → 保持「HTML 里的绝对路径加前缀 + 相对路径原样保留」即可全覆盖。

        为什么必须改写绝对路径：容器里的 SPA 用绝对路径（/assets/index-xxx.js、
        /favicon.ico）。iframe 的 src 是 https://host:5443/app/pansou/，
        浏览器会把 "/assets/x.js" 解析成 https://host:5443/assets/x.js
        —— 少了前缀 → 404 → 页面白屏。

        对照：niudao 用相对路径（styles.css / app.js），所以它天然没问题。
        """
        if not self.rewrite_html:
            return body
        ct = (content_type or "").lower()
        if "html" not in ct:
            return body
        try:
            txt = body.decode("utf-8")
        except UnicodeDecodeError:
            return body
        if not txt.lstrip()[:200].lower().startswith(("<!doctype", "<html")):
            return body

        # ⓿🔴🔴🔴 保护「会被 __dynamic_base__ 二次拼接」的片段
        #    （OpenList 的 preloads 数组 + data-src）
        #    → 这些路径**不能**加前缀，否则会双重前缀。
        txt, slots = self._protect_regions(txt)

        # ① 绝对路径资源加前缀（HTML 属性形式：src= / href= / srcset= / url()）
        txt = self._prefix_asset_paths(txt)

        # ② 修 JS 里的根路径常量（OpenList: base_path:'/' → '/app/openlist'）
        txt = self._prefix_js_root_paths(txt)

        # ③ 🔴 通用路径重写：覆盖 JSON 字面量、内联 JS 字符串等**非属性**形态
        #    （OpenList 的 {"attrs":{"src":"/assets/x.js"}}、
        #      LunaTV 的 self.__next_f.push([1,"[\"/_next/static/...\"]"])）
        txt = self._rewrite_text_paths(txt)

        # ④ 🔴🔴🔴 Vite 的 __dynamic_base__ → 带前缀（OpenList 41 个 404 的单点修复）
        #    preload-helper: `${window.__dynamic_base__}/` + "assets/x.js"
        txt = self._patch_dynamic_base(txt)

        # ⑤ 🔴 恢复保护区（preloads 数组 / data-src 保持原样）
        txt = self._restore_regions(txt, slots)

        # ⑥ 可选注入 <base>（默认关闭，见上方说明）
        if self.inject_base:
            base_tag = '<base href="%s/">' % self.prefix
            if "<base" in txt.lower():
                import re
                txt = re.sub(r'<base[^>]*>', base_tag, txt, count=1, flags=re.I)
            else:
                import re
                m = re.search(r"<head[^>]*>", txt, flags=re.I)
                if m:
                    txt = txt[:m.end()] + base_tag + txt[m.end():]
                else:
                    m = re.search(r"<html[^>]*>", txt, flags=re.I)
                    if m:
                        txt = txt[:m.end()] + "<head>" + base_tag + "</head>" + txt[m.end():]
                    else:
                        txt = base_tag + txt

        self._log("html rewritten: asset prefix%s" % (" + base" if self.inject_base else ""))
        return txt.encode("utf-8")

    def _prefix_js_root_paths(self, txt):
        """把内联 JS 里的**根路径常量**改成带前缀。

        场景：OpenList 的 HTML 里有
            window.OPENLIST_CONFIG = { cdn: '', base_path: '/', api: undefined }
        base_path:'/' 会让前端所有 API 请求打向 https://host:5443/api/...
        —— 少了 /app/openlist 前缀 → 网关无此路由 → 404 → 白屏。
        → 改成 '/app/openlist' 后，前端请求 /app/openlist/api/...
        → 网关剥前缀 → 容器收到 /api/... ✅

        只改 base_path 这类**明确以 '/' 开头的根路径常量**，不碰其它字符串。
        """
        import re
        pfx = self.prefix
        # base_path: '/'  /  "base_path": "/"  /  base_path="/"
        # 正则结构：group1=键, group2=引号, [字面斜杠], group3=剩余部分, group4=引号
        # → 替换时要把 group2/group3/group4 原样拼回，斜杠由我们自己补，
        #    避免多出尾斜杠（'/app/x/'）导致前端拼成 /app/x//api → 404
        def _fix(m):
            head, q, val, tail = m.group(1), m.group(2), m.group(3), m.group(4)
            if val.startswith(pfx):
                return m.group(0)
            # 🔴 原值 '/' → group3 为空 → 新值就是 pfx 本身（不能多尾斜杠）
            #    原值 '/foo' → group3='foo' → 新值 pfx + '/foo'
            newval = pfx + ("/" + val if val else "")
            return "%s%s%s%s" % (head, q, newval, tail)

        pat = re.compile(r'(base_path\s*:\s*)(["\'])/(?!/)([^"\']*)(["\'])', re.I)
        new_txt, n = pat.subn(_fix, txt)
        if n:
            self._log("js root path patched: %d occurrence(s) -> %s" % (n, pfx))
        return new_txt

    # 🔴🔴🔴「会被 __dynamic_base__ 二次拼接」的路径片段 → 必须保护，不改。
    #
    #    OpenList 的 HTML 内联脚本：
    #        var preloads = [{"tagName":"script","attrs":{"src":"/assets/x.js"}}, ...]
    #        for (...) {
    #          setAttribute(childNode, item.attrs)
    #          if( window.__dynamic_base__) {
    #            setAttribute(childNode, { src: window.__dynamic_base__ + item.attrs.src })
    #          }
    #        }
    #    → attrs.src 会被 **__dynamic_base__ 再拼一次**。
    #    → 若这里再加前缀 → /app/openlist + /app/openlist/assets/x.js → 双重前缀 ❌
    #    → 正确：__dynamic_base__ 带前缀，而 attrs.src **保持 /assets/x.js 原样** ✅
    #
    #    同理 data-src="..."：
    #        n.src = window.__dynamic_base__ + e.getAttribute('data-src')
    _PROTECT_PATTERNS = (
        # preloads = [...];
        re.compile(r'(preloads\s*=\s*)(\[[^\]]*\])', re.I),
        # data-src="..."
        re.compile(r'(data-src\s*=\s*)(["\'])(/[^"\']*)\2', re.I),
    )

    def _protect_regions(self, txt):
        """把「会被 __dynamic_base__ 二次拼接」的片段换成占位符，返回 (txt, slots)。"""
        slots = []

        def _stash(m):
            slots.append(m.group(0))
            return "\x00GWPSLOT%d\x00" % (len(slots) - 1)

        for pat in self._PROTECT_PATTERNS:
            txt = pat.sub(_stash, txt)
        return txt, slots

    def _restore_regions(self, txt, slots):
        """把占位符换回原片段。"""
        for i, orig in enumerate(slots):
            txt = txt.replace("\x00GWPSLOT%d\x00" % i, orig)
        return txt

    def _patch_base_url(self, txt):
        """🔴 改写 HTTP 客户端的 baseURL（axios / fetch 的根路径常量）。

        场景：PanSou 的 JS bundle 里
            const tn = Ve.create({ baseURL: "/api", timeout: 1e4 })
        所有 API 请求都基于它拼成 https://host:5443/api/search
        —— 少了 /app/pansou 前缀 → 网关无此路由 → 404 → 功能不可用。

        → 改成 baseURL: "/app/pansou/api" ✅

        ⚠️ 只改**以 / 开头**的 baseURL（绝对根路径），
           相对路径（"./api"）和完整 URL（"http://..."）不动。
        """
        import re
        pfx = self.prefix

        def _fix(m):
            key, q, val = m.group(1), m.group(2), m.group(3)
            if not val.startswith("/") or val.startswith("//"):
                return m.group(0)
            if val.startswith(pfx + "/") or val == pfx:
                return m.group(0)
            return "%s%s%s%s%s" % (key, q, pfx, val, q)

        # baseURL: "/api"  /  baseURL:"/api"  /  "baseURL": "/api"
        pat = re.compile(r'(["\']?baseURL["\']?\s*:\s*)(["\'])(/[^"\']*)\2', re.I)
        new_txt, n = pat.subn(_fix, txt)
        if n:
            self._log("baseURL patched: %d occurrence(s) -> %s" % (n, pfx))
        return new_txt

    def _rewrite_css(self, body):
        """重写 CSS 内容里指向**绝对路径**的 url()。

        场景：某些 CSS 里写 url(/assets/font.woff2)（绝对），
        浏览器会请求 https://host:5443/assets/font.woff2 → 少前缀 → 404。
        → 改成 url(/app/<name>/assets/font.woff2)。

        🔴 相对路径（url(../media/x.woff2)）**不动** ——
           它相对 CSS 文件自身的 URL 解析，天然正确。
        """
        import re

        def _fix(m):
            q, u = m.group(1), m.group(2)
            if not u.startswith("/") or u.startswith("//"):
                return m.group(0)
            if u.startswith(self.prefix + "/") or u == self.prefix:
                return m.group(0)
            if any(u.startswith(r) for r in self._ASSET_ROOTS):
                return "url(%s%s%s)" % (q, self.prefix + u, q)
            return m.group(0)

        return re.sub(r'url\(\s*(["\']?)(/[^)"\'\s]+)\1\s*\)', _fix, body)

    def _rewrite_link_header(self, val):
        """🔴🔴🔴 改写响应头 `Link:` 里的裸路径。

        🔴🔴🔴 这是 LunaTV 字体/CSS 404 的**真凶**（2026-11-26 实测定位）。

        Next.js 在 HTML 响应里带一个 Link 头做资源预加载：
            Link: </_next/static/media/xxx.woff2>; rel=preload; as="font"; crossorigin=""; type="font/woff2",
                  </_next/static/chunks/0ckv5j_fni3xm.css>; rel=preload; as="style"

        浏览器收到后**立即按 rel=preload 发请求**，
        而它用的是**响应头里的原始 URL**（不是 HTML 里改写过的版本）→
            https://host:5443/_next/static/media/xxx.woff2  ← 少前缀 → 404

        证据：CDP initiator 显示这些请求 type=Font / initiator=other，
              正是 preload 的特征（不是 script 发起）。

        → 把 Link 头里的每个 <path> 加上网关前缀。
        """
        import re
        pfx = self.prefix

        def _fix(m):
            u = m.group(1)
            if self._needs_prefix(u):
                return "<%s>" % (pfx + u)
            return m.group(0)

        # <path>; rel=...   —— path 在尖括号里
        new_val = re.sub(r'<([^>]+)>', _fix, val)
        if new_val != val:
            self._log("Link header patched")
        return new_val

    def _rewrite_location(self, loc):
        """把后端返回的绝对 Location（指向容器端口）改写成同源相对路径。

        例：Location: http://127.0.0.1:8888/login?x=1
            →    Location: /app/pansou/login?x=1
        这样浏览器留在同源 HTTPS 下，不会跳出 iframe。
        """
        if not loc:
            return loc
        try:
            u = urllib.parse.urlparse(loc)
        except Exception:
            return loc
        if not u.scheme and not u.netloc:
            # 已经是相对路径 → 补前缀
            if self.prefix and not loc.startswith(self.prefix):
                return self.prefix + loc
            return loc
        # 绝对 URL 且指向本机后端 → 改成同源相对
        if u.hostname in ("127.0.0.1", "localhost", "0.0.0.0"):
            p = u.path or "/"
            if u.query:
                p += "?" + u.query
            return self.prefix + p
        return loc

    def handle(self):
        try:
            req = self._read_request()
        except Exception as e:
            self._log("read error:", e)
            return
        if not req:
            return
        method, target, version, headers, body = req

        path = target
        if path.startswith("http://") or path.startswith("https://"):
            path = urllib.parse.urlparse(path).path or "/"
        path, _, query = path.partition("?")
        if query:
            path = path + "?" + query
        upstream_path = self._strip_prefix(path.split("?")[0])
        if "?" in path:
            upstream_path += "?" + path.split("?", 1)[1]

        self._log("%s %s -> %s" % (method, path, upstream_path))
        self._alog("%s %s" % (method, path))

        try:
            conn = http.client.HTTPConnection(
                self.target_host, self.target_port, timeout=self.timeout)
            hdrs = {}
            for k, v in headers.items():
                if k in PASS_HEADERS:
                    hdrs[k] = v
            # 后端收到的是容器根路径，Host 改成后端
            hdrs["host"] = "%s:%d" % (self.target_host, self.target_port)
            # 告诉后端这是来自网关的转发
            hdrs["x-forwarded-prefix"] = self.prefix
            hdrs["x-forwarded-proto"] = "https"
            conn.request(method, upstream_path, body=body or None, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
            reason = resp.reason
            rheaders = list(resp.getheaders())
            conn.close()
        except Exception as e:
            self._log("upstream error:", e)
            msg = ("proxy error: %s" % e).encode("utf-8", "replace")
            out = [
                b"HTTP/1.1 502 Bad Gateway",
                b"Content-Type: text/plain; charset=utf-8",
                ("Content-Length: %d" % len(msg)).encode(),
                b"Connection: close",
                b"", b"",
            ]
            self.wfile.write(b"\r\n".join(out) + msg)
            return

        # 组装响应头
        out = [("HTTP/1.1 %d %s" % (status, reason)).encode("latin1", "replace")]
        ctype = ""
        for k, v in rheaders:
            lk = k.lower()
            if lk in SKIP_RESP_HEADERS:
                continue
            if lk == "content-type":
                ctype = v
            if lk == "location":
                v = self._rewrite_location(v)
            # 🔴🔴🔴 CSP 改写：摘掉 frame-ancestors（否则 iframe 被拒），
            #    其余 directives（default-src / img-src / script-src…）原样保留。
            if lk == "content-security-policy":
                v = _strip_frame_ancestors(v)
                if not v:
                    # 整条 CSP 只含 frame-ancestors → 摘干净后为空 → 整条丢掉
                    continue
            # 🔴🔴🔴 Link 头里的裸路径（Next.js 的 rel=preload）
            #    → 浏览器会直接用它发请求 → 少前缀 → 404
            if lk == "link":
                v = self._rewrite_link_header(v)
            out.append(("%s: %s" % (k, v)).encode("latin1", "replace"))
        # HTML 改写（属性 / 内联 JS / JSON 字面量里的绝对路径加前缀）
        data = self._rewrite_html(data, ctype)
        # CSS 内容里的绝对路径 url() 也要加前缀
        if ctype and "css" in ctype.lower():
            try:
                data = self._rewrite_css(data.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                pass
        # 🔴 JS bundle 里的绝对路径（PanSou 的 "/api/health"、LunaTV chunk 路径）
        #    → 加前缀，否则 fetch 打不到 /app/<name>/api/... → 404
        if ctype and ("javascript" in ctype.lower() or "ecmascript" in ctype.lower()):
            try:
                txt = data.decode("utf-8")
                new_txt = self._rewrite_text_paths(txt)
                # 🔴 axios 的 baseURL（PanSou: baseURL:"/api"）
                #    → 不改的话所有 API 请求打向 https://host:5443/api/... → 404
                new_txt = self._patch_base_url(new_txt)
                if new_txt != txt:
                    self._log("js paths prefixed")
                data = new_txt.encode("utf-8")
            except UnicodeDecodeError:
                pass
        out.append(("Content-Length: %d" % len(data)).encode())
        out.append(b"Connection: close")
        out.append(b"")
        out.append(b"")
        self.wfile.write(b"\r\n".join(out) + data)

    def log_message(self, fmt, *args):
        pass


class UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True

    # 🔴🔴🔴 listen backlog 必须放大（2026-11-26 实测踩坑）：
    #    socketserver 默认 request_queue_size = 5 → listen(5)。
    #    浏览器打开 SPA 会**一次性并发几十个资源请求**（OpenList 46 个）
    #    → backlog 溢出 → 内核拒绝/丢弃连接 → trim_http_cgi 连不上 socket
    #    → 对浏览器返回 **502 Bad Gateway**。
    #    实测：直连容器 200、经 unix socket 串行 200、20 并发直连容器 200，
    #          但浏览器 46 并发 → 502。根因就是 backlog=5。
    #    → 提到 256，足以覆盖单页最大并发资源数。
    request_queue_size = 256

    def get_request(self):
        req, _ = self.socket.accept()
        return req, ("unix", 0)

    def server_bind(self):
        # 残留 socket 文件会导致 bind 失败 → 先删
        try:
            os.unlink(self.server_address)
        except OSError:
            pass
        socketserver.ThreadingUnixStreamServer.server_bind(self)
        os.chmod(self.server_address, 0o666)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", required=True)
    ap.add_argument("--target", required=True, help="http://127.0.0.1:8888")
    ap.add_argument("--prefix", required=True, help="/app/pansou")
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--access-log", default=None,
                    help="入站请求路径日志文件（排查用）")
    args = ap.parse_args()

    u = urllib.parse.urlparse(args.target)
    host = u.hostname or "127.0.0.1"
    port = u.port or 80
    scheme = u.scheme or "http"

    ProxyHandler.target_host = host
    ProxyHandler.target_port = port
    ProxyHandler.target_scheme = scheme
    ProxyHandler.prefix = args.prefix.rstrip("/")
    ProxyHandler.timeout = args.timeout
    ProxyHandler.debug = args.debug
    ProxyHandler.access_log = args.access_log

    d = os.path.dirname(args.sock)
    if d:
        os.makedirs(d, exist_ok=True)

    srv = UnixHTTPServer(args.sock, ProxyHandler)

    def _bye(signum, frame):
        print("[gw] exit on signal %d" % signum, flush=True)
        try:
            os.unlink(args.sock)
        except OSError:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGINT, _bye)

    print("[gw] listening %s -> %s (%s)" % (args.sock, args.target, args.prefix), flush=True)
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        try:
            os.unlink(args.sock)
        except OSError:
            pass


if __name__ == "__main__":
    main()
