#!/usr/bin/env python3
"""FnCloudBackup（Fn资料云备份） FPK 打包。

用法: python3 tools/build_fpk.py [version]
产物: dist/FnCloudBackup-<ver>.fpk (+ .sha256)

包结构（对齐 fnpack / build_shell_app 产物）：
  FPK 顶层   app.tgz  cmd/  config/  ICON.PNG  ICON_256.PNG  manifest  wizard/
  app.tgz    backend/pb_server.py  backend/panel.html
             ui/config  ui/index.cgi  ui/index.html  ui/gw_proxy.py  ui/images/icon_*.png
manifest.checksum = app.tgz 的 md5
"""
import hashlib
import io
import json
import os
import re
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = os.path.join(ROOT, "src")
DIST = os.path.join(ROOT, "dist")

APPNAME = "FnCloudBackup"
TITLE = "Fn资料云备份"
PORT = 18765
DESC = ("把 NAS 上的照片、文档等重要文件自动增量备份到云端，避免 NAS 硬盘突然故障导致重要文件丢失（经 OpenList WebDAV）：支持多条本地↔云端目录映射、打开软件时检查更新、"
        "立即备份、暂停/继续/停止、剩余文件数与大小、实时速率、剩余时间、上传速度趋势图，"
        "可设置每日定时与企微失败通知。桌面打开为控制面板。"
        "环境要求：需安装并运行 OpenList（或其他 rclone 支持的存储）并配置存储与 rclone remote；首次使用须在面板配置备份目录映射。")

CMD_SCRIPTS = [
    "config_callback", "config_init", "install_callback", "install_init",
    "main", "uninstall_callback", "uninstall_init",
    "upgrade_callback", "upgrade_init",
]

# 桌面入口承载页：注入 fnOS 原生标题栏按钮（刷新 / 新标签页）+ iframe 内嵌网关页面
SHELL_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
  html,body{margin:0;padding:0;height:100%;background:#f3f5f9}
  /* iframe 是 replaced element：fixed 定位时高度必须显式给 100%（否则退化为 150px） */
  #fw{position:fixed;top:0;left:0;right:0;width:100%;height:100%;border:0;display:block;background:#f3f5f9}

  /* 兜底工具条（仅当注入原生标题栏失败时才显示） */
  #bar{
    position:fixed;top:0;left:0;right:0;z-index:2147483647;height:36px;
    display:none;align-items:center;gap:10px;padding:0 10px 0 12px;
    box-sizing:border-box;
    background:rgba(20,20,24,.72);
    border-bottom:1px solid rgba(255,255,255,.12);
    font:500 13px/1 -apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;
    color:#f2f2f5;
  }
  #bar.fallback{display:flex}
  #bar .spacer{flex:1 1 auto;min-width:8px}
  #bar .btn{
    flex:0 0 auto;height:25px;padding:0 10px;border-radius:7px;box-sizing:border-box;
    display:inline-flex;align-items:center;gap:5px;
    font:500 12px/1 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;
    color:#f2f2f5;text-decoration:none;cursor:pointer;white-space:nowrap;
    background:rgba(255,255,255,.10);
    border:1px solid rgba(255,255,255,.16);
  }
</style>
</head>
<body>
<div id="bar">
  <span class="spacer"></span>
  <a id="btnReload" class="btn" href="#" title="重新加载"><span class="ico">&#8635;</span><span class="lbl">刷新</span></a>
  <a id="btnPop" class="btn" href="__TARGET__" target="_blank" rel="noopener noreferrer" title="在浏览器新标签页打开"><span class="ico">&#8599;</span><span class="lbl">新标签页</span></a>
</div>
<iframe id="fw" src="about:blank" allow="clipboard-read; clipboard-write"></iframe>
<script>
(function(){
  var T = __TARGET_JS__;
  var fw = document.getElementById('fw');
  var bar = document.getElementById('bar');
  var btnReload = document.getElementById('btnReload');
  function load(){ try { fw.src = T; } catch(e){} }
  if (window.top === window.self){ location.replace(T); return; }
  load();
  var INJECT_ID = '__shell_actions____APPNAME__';
  var injected = false;
  var fallbackOn = false;
  function topDoc(){
    try { return window.top.document; } catch(e){ return null; }
  }
  function commonAncestor(a, b){
    var n = a, chain = [];
    while (n){ chain.push(n); n = n.parentElement; }
    var m = b;
    while (m){
      if (chain.indexOf(m) >= 0) return m;
      m = m.parentElement;
    }
    return null;
  }
  function distTo(node, anc){
    var d = 0, n = node;
    while (n && n !== anc){ n = n.parentElement; d++; }
    return n === anc ? d : 9999;
  }
  // 限定在“承载本应用 iframe 的那个窗口”的标题栏内注入：
  // fnOS 同时打开多个应用窗口时，桌面里存在多个标题栏，不能再用 document.querySelector 取第一个，
  // 否则按钮会插到别的软件窗口上。
  function findHeader(d){
    if (!d) return null;
    var fe = null;
    try { fe = window.frameElement; } catch(e){ fe = null; }
    if (!fe || !fe.isConnected) return null;
    var node = fe.parentElement;
    var hops = 0;
    var best = null, bestScore = 1e9;
    while (node && node !== d.documentElement){
      if (hops > bestScore + 2) break;
      var hs = node.querySelectorAll('.trim-ui__app-layout--header, [class*="app-layout--header"]');
      for (var i = 0; i < hs.length; i++){
        var h = hs[i];
        if (h === fe || h.contains(fe) || fe.contains(h)) continue;
        var lca = commonAncestor(h, fe);
        if (!lca) continue;
        var score = distTo(h, lca) + distTo(fe, lca);
        if (score < bestScore){ bestScore = score; best = h; }
      }
      node = node.parentElement;
      hops++;
    }
    return best;
  }
  function findCtrlZone(hdr, titleEl){
    for (var i = 0; i < hdr.children.length; i++){
      var c = hdr.children[i];
      if (c !== titleEl && c.querySelector && c.querySelector('svg')) return c;
    }
    // 兜底：标题栏结构变化时退而使用 header 最后一个子元素作为控制区
    return hdr.lastElementChild || null;
  }
  function buildActions(d){
    var wrap = d.createElement('div');
    wrap.id = INJECT_ID;
    wrap.className = 'flex items-center shrink-0';
    wrap.setAttribute('data-shell-actions', '__APPNAME__');
    function mkBtn(title, onClick, ico, text){
      var b = d.createElement('div');
      b.className = 'flex h-full items-center shrink-0 cursor-pointer px-[10px]';
      b.setAttribute('title', title);
      b.setAttribute('role', 'button');
      b.setAttribute('data-shell-btn', '1');
      b.innerHTML = '<span style="display:inline-flex;align-items:center;margin-right:4px;font-size:13px;line-height:1">' + ico + '</span>'
                  + '<span style="font-size:13px;line-height:1;white-space:nowrap">' + text + '</span>';
      b.addEventListener('click', function(e){ e.preventDefault(); e.stopPropagation(); onClick(); });
      return b;
    }
    wrap.appendChild(mkBtn('重新加载', load, '&#8635;', '刷新'));
    wrap.appendChild(mkBtn('在浏览器新标签页打开', function(){ window.open(T, '_blank', 'noopener'); }, '&#8599;', '新标签页'));
    return wrap;
  }
  function tryInject(){
    var d = topDoc();
    if (!d) return false;
    var old = d.getElementById(INJECT_ID);
    var hdr = findHeader(d);
    if (!hdr){
      // 本应用窗口已关闭/不可用：顺手清掉可能的残留节点，避免按钮留在别的窗口上
      if (old && old.parentNode) old.parentNode.removeChild(old);
      return false;
    }
    var titleEl = hdr.querySelector('.trim-ui__app-layout--header-title')
               || hdr.querySelector('[class*="header-title"]');
    var ctrlZone = findCtrlZone(hdr, titleEl);
    if (!ctrlZone) return false;
    if (old && old.parentNode === ctrlZone && old.getAttribute('data-shell-ready') === '1') return true;
    if (old && old.parentNode) old.parentNode.removeChild(old);
    var wrap = buildActions(d);
    wrap.setAttribute('data-shell-ready', '1');
    ctrlZone.insertBefore(wrap, ctrlZone.firstChild);
    return true;
  }
  function setFallback(on){
    if (on === fallbackOn) return;
    fallbackOn = on;
    if (on){
      bar.classList.add('fallback');
      fw.style.top = '36px';
      fw.style.height = 'calc(100% - 36px)';
    } else {
      bar.classList.remove('fallback');
      fw.style.top = '0';
      fw.style.height = '100%';
    }
  }
  function ensure(){
    var ok = false;
    try { ok = tryInject(); } catch(e){ ok = false; }
    if (ok){
      injected = true;
      setFallback(false);
    }
    return ok;
  }
  function cleanup(){
    var d = topDoc();
    if (!d) return;
    var old = d.getElementById(INJECT_ID);
    if (old && old.parentNode) old.parentNode.removeChild(old);
  }
  // 1) 首屏快速重试：桌面壳标题栏可能晚于承载页就绪
  var tries = 0;
  function boot(){
    tries++;
    if (ensure()) return;
    if (tries < 40){ setTimeout(boot, 150); return; }
    if (!injected) setFallback(true);
  }
  setTimeout(boot, 30);
  // 2) 常驻守护：标题栏后续插入/重建（首次打开窗口、桌面刷新、切换应用）时自动补回按钮
  setInterval(function(){
    if (ensure()) return;
    if (!injected) setFallback(true);
  }, 800);
  // 3) 监听桌面壳 DOM 变化，及时重新注入
  var moTimer = null;
  function onDomChange(){
    if (moTimer) return;
    moTimer = setTimeout(function(){ moTimer = null; ensure(); }, 200);
  }
  try {
    var d0 = topDoc();
    var root = d0 && (d0.body || d0.documentElement);
    if (root && window.MutationObserver){
      new MutationObserver(onDomChange).observe(root, { childList: true, subtree: true });
    }
  } catch(e){}
  window.addEventListener('pagehide', cleanup);
  window.addEventListener('beforeunload', cleanup);
  btnReload.addEventListener('click', function(e){ e.preventDefault(); load(); });
})();
</script>
</body>
</html>
"""


def render_shell_html():
    return (SHELL_HTML
            .replace("__TITLE__", TITLE)
            .replace("__TARGET_JS__", json.dumps("/app/%s/" % APPNAME))
            .replace("__TARGET__", "/app/%s/" % APPNAME)
            .replace("__APPNAME__", APPNAME))


def render_index_cgi():
    body = render_shell_html()
    assert "HTMLEOF" not in body
    cgi = ("#!/bin/bash\n"
           "# 桌面入口承载页：fnOS 把 /cgi/ThirdParty/%s/index.cgi 路由到这里（root 执行）。\n"
           "# 页面与桌面同源，iframe 内嵌网关路径 /app/%s/ → 全程 HTTPS 同源。\n"
           "printf 'Content-Type: text/html; charset=utf-8\\r\\n'\n"
           "printf 'Cache-Control: no-store\\r\\n\\r\\n'\n"
           "cat <<'HTMLEOF'\n"
           "%s\n"
           "HTMLEOF\n"
           "exit 0\n") % (APPNAME, APPNAME, body)
    return cgi, body


def render_ui_config():
    entry = {
        ".url": {
            "%s.main" % APPNAME: {
                "title": TITLE,
                "icon": "images/icon_{0}.png",
                "type": "iframe",
                "width": 1280,
                "height": 900,
                "url": "/cgi/ThirdParty/%s/index.cgi" % APPNAME,
                "allUsers": True,
                "noDisplay": False,
                "control": {"showRoute": 1},
                "gatewaySocket": "%s.sock" % APPNAME,
                "gatewayPrefix": "/app/%s" % APPNAME,
            }
        }
    }
    return json.dumps(entry, ensure_ascii=False, indent=2) + "\n"


def add_file(tf, name, data, mode=0o644):
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    ti.mtime = 1750000000
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    tf.addfile(ti, io.BytesIO(data))


def add_dir(tf, name, mode=0o755):
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE
    ti.mode = mode
    ti.mtime = 1750000000
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    tf.addfile(ti)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def build(version="1.0.0"):
    os.makedirs(DIST, exist_ok=True)
    cgi, shell_html = render_index_cgi()

    # -------- app.tgz --------
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        add_dir(tf, "backend")
        add_file(tf, "backend/pb_server.py", read(os.path.join(SRC, "backend", "pb_server.py")), 0o755)
        add_file(tf, "backend/panel.html", read(os.path.join(SRC, "backend", "panel.html")))
        add_dir(tf, "ui")
        add_dir(tf, "ui/images")
        add_file(tf, "ui/images/icon_256.png", read(os.path.join(SRC, "ui", "images", "icon_256.png")))
        add_file(tf, "ui/images/icon_64.png", read(os.path.join(SRC, "ui", "images", "icon_64.png")))
        add_file(tf, "ui/gw_proxy.py", read(os.path.join(SRC, "ui", "gw_proxy.py")), 0o755)
        add_file(tf, "ui/config", render_ui_config().encode("utf-8"))
        add_file(tf, "ui/index.cgi", cgi.encode("utf-8"), 0o755)
        add_file(tf, "ui/index.html", shell_html.encode("utf-8"))
    app_tgz = buf.getvalue()
    checksum = hashlib.md5(app_tgz).hexdigest()

    manifest = "\n".join([
        "appname               = %s" % APPNAME,
        "version               = %s" % version,
        "display_name          = %s" % TITLE,
        "desc                  = %s" % DESC,
        "platform              = x86",
        "source                = thirdparty",
        "maintainer            = xandy",
        "maintainer_url        = https://github.com/xandy0209",
        "distributor           = xandy",
        "developer             = xandy",
        "publisher             = local",
        "os_min_version        = 0.9.0",
        "install_type          = root",
        "service_port          = %d" % PORT,
        "checkport             = false",
        "desktop_uidir         = ui",
        "desktop_applaunchname = %s.main" % APPNAME,
        "ctl_stop              = true",
        "checksum              = %s" % checksum,
        "",
    ]).encode("utf-8")

    fpk = os.path.join(DIST, "%s-%s.fpk" % (APPNAME, version))
    if os.path.exists(fpk):
        os.unlink(fpk)
    with tarfile.open(fpk, "w:gz", format=tarfile.GNU_FORMAT) as tf:
        add_file(tf, "app.tgz", app_tgz)
        add_dir(tf, "cmd")
        for name in CMD_SCRIPTS:
            body = read(os.path.join(SRC, "cmd", name))
            add_file(tf, "cmd/%s" % name, body, 0o755)
        add_dir(tf, "config")
        add_file(tf, "config/privilege", read(os.path.join(SRC, "config", "privilege")))
        add_file(tf, "config/resource", read(os.path.join(SRC, "config", "resource")))
        add_file(tf, "ICON.PNG", read(os.path.join(SRC, "ICON.PNG")))
        add_file(tf, "ICON_256.PNG", read(os.path.join(SRC, "ICON_256.PNG")))
        add_file(tf, "manifest", manifest)
        add_dir(tf, "wizard")
        add_file(tf, "wizard/config", read(os.path.join(SRC, "wizard", "config")))
        wiz_install = os.path.join(SRC, "wizard", "install")
        if os.path.isfile(wiz_install):
            add_file(tf, "wizard/install", read(wiz_install))

    sha = hashlib.sha256(read(fpk)).hexdigest()
    with open(fpk + ".sha256", "w") as f:
        f.write("%s  %s\n" % (sha, os.path.basename(fpk)))
    print("OK %s  %d B" % (fpk, os.path.getsize(fpk)))
    print("app.tgz md5=%s  fpk sha256=%s" % (checksum, sha))
    return fpk


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "1.0.0")
