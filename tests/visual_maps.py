#!/usr/bin/env python3
"""多目录映射面板的端到端 UI 验证（Playwright，真实浏览器操作）。

覆盖：映射列表渲染、添加/删除/启用开关/保存、本地与云端目录选择弹窗、
运行中锁定编辑、暂停态/完成态展示、三档宽度无横向溢出、无 console 报错。

用法: python3 tests/visual_maps.py [截图输出目录]
"""
import hashlib
import json
import os
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "src", "backend", "pb_server.py")
MOCK = os.path.join(HERE, "mock_rclone.py")
PANEL = os.path.join(ROOT, "src", "backend", "panel.html")
PORT = 18872
BASE = "http://127.0.0.1:%d" % PORT
UP_PORT = 18993
UP_PAYLOAD = os.urandom(4096)
UP_STATE = {"api_hit": 0, "tag": "v1.3.1"}

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_DOCKER_STATE"]
try:
    st = json.load(open(state_path, encoding="utf-8"))
except Exception:
    st = {"mode": "not_installed"}
mode = st.get("mode", "not_installed")
data_dir = st.get("data_dir", "")
args = sys.argv[1:]
if args and args[0] == "ps":
    if mode == "not_installed":
        sys.exit(0)
    if mode == "not_running":
        print("openlist|openlistteam/openlist:latest|exited")
    else:
        print("openlist|openlistteam/openlist:latest|running")
    sys.exit(0)
if args and args[0] == "inspect":
    if args[-1] not in ("openlist", "fnstyle-dk-openlist"):
        sys.exit(1)
    running = mode not in ("not_running", "not_installed")
    print(json.dumps([{
        "State": {"Running": running},
        "Config": {"Image": "openlistteam/openlist:latest"},
        "Mounts": [{"Type": "bind", "Source": data_dir, "Destination": "/opt/openlist/data"}],
        "NetworkSettings": {"Ports": {}},
    }]))
    sys.exit(0)
sys.exit(0)
'''


def set_docker_state(state_file, mode, data_dir=""):
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({"mode": mode, "data_dir": data_dir}, f)


def set_openlist_storages(db_path, n):
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE IF NOT EXISTS x_storages (id INTEGER PRIMARY KEY, mount_path TEXT, driver TEXT)")
    con.execute("DELETE FROM x_storages")
    for i in range(n):
        con.execute("INSERT INTO x_storages(mount_path, driver) VALUES(?, ?)", ("/st%d" % i, "WebDav"))
    con.commit()
    con.close()


class MockUpdateGH(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = "http://127.0.0.1:%d" % UP_PORT
        ver = str(UP_STATE.get("tag") or "v1.3.1").lstrip("vV")
        name = "FnCloudBackup-%s.fpk" % ver
        if self.path.startswith("/repos/"):
            UP_STATE["api_hit"] += 1
            sha = hashlib.sha256(UP_PAYLOAD).hexdigest()
            rel = {
                "tag_name": "v" + ver,
                "name": "Fn资料云备份 v" + ver,
                "html_url": "https://github.com/xandy0209/FnCloudBackup/releases/tag/v" + ver,
                "body": "更新说明：\n- 新增软件自动更新\n- 软件更名为 Fn资料云备份",
                "published_at": "2026-12-19T00:00:00Z",
                "assets": [
                    {"name": name, "size": len(UP_PAYLOAD), "browser_download_url": base + "/assets/" + name},
                    {"name": name + ".sha256", "size": 80, "browser_download_url": base + "/assets/" + name + ".sha256"},
                ],
            }
            self._send(200, json.dumps(rel, ensure_ascii=False), "application/json; charset=utf-8")
            return
        if self.path == "/assets/" + name + ".sha256":
            sha = hashlib.sha256(UP_PAYLOAD).hexdigest()
            self._send(200, "%s  %s\n" % (sha, name), "text/plain; charset=utf-8")
            return
        if self.path == "/assets/" + name:
            self._send(200, UP_PAYLOAD, "application/octet-stream")
            return
        self._send(404, "not found", "text/plain")

VIS_CENTER = {"requests": [], "fpk_sha": ""}


class VisCenterHandler(socketserver.StreamRequestHandler):
    """假 fnOS 应用中心 daemon（unix socket + HTTP/1.1 JSON RPC）。"""

    def handle(self):
        line = self.rfile.readline()
        if not line:
            return
        parts = line.decode("utf-8", "replace").strip().split()
        path = parts[1] if len(parts) > 1 else ""
        headers = {}
        while True:
            ln = self.rfile.readline()
            if not ln or ln in (b"\r\n", b"\n"):
                break
            if b":" in ln:
                k, v = ln.split(b":", 1)
                headers[k.decode("utf-8", "replace").strip().lower()] = v.decode("utf-8", "replace").strip()
        try:
            n = int(headers.get("content-length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            payload = None
        VIS_CENTER["requests"].append({"path": path, "payload": payload})

        def ok(data):
            return {"code": 0, "msg": "", "data": data}

        if path == "/rpc/v1/download/task":
            fpk = str((payload or {}).get("path") or "")
            try:
                with open(fpk, "rb") as f:
                    VIS_CENTER["fpk_sha"] = hashlib.sha256(f.read()).hexdigest()
            except OSError:
                VIS_CENTER["fpk_sha"] = ""
            resp = ok({"downloadTaskId": "file_vis"})
        elif path == "/rpc/v1/download/status":
            resp = ok({"status": 2, "progress": 1, "installed": True, "packageType": "path",
                       "path": "/vol1/appcenter-downloads/FnCloudBackup-1.3.2-tpk",
                       "name": "FnCloudBackup", "version": "1.3.2"})
        elif path == "/rpc/v1/update/info":
            resp = ok({"constraint": {"isSystemVersionMatch": True},
                       "packageVerification": {"status": "unsigned", "fingerprint": "visfp",
                                               "requiresConfirmation": True},
                       "wizardInfo": {"installType": "root", "installedVolumeID": 0}})
        elif path == "/rpc/v1/update/task":
            resp = ok({"taskId": "1797-vis-FnCloudBackup"})
        else:
            resp = {"code": 10001, "msg": "unknown path", "data": None}
        body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        head = ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)).encode("ascii")
        self.wfile.write(head + body)
        try:
            self.wfile.flush()
        except OSError:
            pass


class VisAppCenter(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


FAILS = []
PASSES = []


def check(name, cond, extra=""):
    if cond:
        PASSES.append(name)
        print("PASS", name)
    else:
        FAILS.append(name + (" :: " + str(extra) if extra else ""))
        print("FAIL", name, extra)


def api(path, body=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def wait_api(pred, timeout=40, step=0.3, desc=""):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            last = api("/api/status")
            if pred(last):
                return last
        except Exception as e:
            last = "exc: %s" % e
        time.sleep(step)
    raise AssertionError("wait_api timeout: %s last=%s" % (desc, str(last)[:300]))


def wait_ui(fn, timeout=15, step=0.25, desc=""):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:
            last = "exc: %s" % e
        time.sleep(step)
    raise AssertionError("wait_ui timeout: %s last=%r" % (desc, last))


def main():
    outdir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(tempfile.gettempdir(), "pb-maps-shots")
    os.makedirs(outdir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="pb-vis2-")
    srcA = os.path.join(tmp, "srcA")
    srcB = os.path.join(tmp, "srcB")
    base = os.path.join(tmp, "remote_base")
    data = os.path.join(tmp, "data")
    for d in [srcA, os.path.join(srcB, "2025"), os.path.join(base, "189", "mynas", "2024"),
              os.path.join(base, "189", "其他"), data]:
        os.makedirs(d, exist_ok=True)
    for i in range(6):
        open(os.path.join(srcA, "IMG_%02d.JPG" % i), "wb").write(os.urandom(160 * 1024))
        open(os.path.join(srcB, "2025", "VID_%02d.mp4" % i), "wb").write(os.urandom(150 * 1024))
    shutil.copy(MOCK, os.path.join(data, "rclone"))
    os.chmod(os.path.join(data, "rclone"), 0o755)
    open(os.path.join(data, "rclone.conf"), "w").write("[openlist]\ntype = webdav\n")
    ol_dir = os.path.join(tmp, "openlist-data")
    os.makedirs(ol_dir, exist_ok=True)
    ol_db = os.path.join(ol_dir, "data.db")
    set_openlist_storages(ol_db, 1)
    fake_docker = os.path.join(tmp, "fake-docker")
    open(fake_docker, "w", encoding="utf-8").write(FAKE_DOCKER)
    os.chmod(fake_docker, 0o755)
    docker_state = os.path.join(tmp, "docker-state.json")
    set_docker_state(docker_state, "ok", ol_dir)
    sck = socket.socket()
    sck.bind(("127.0.0.1", 0))
    closed_port = sck.getsockname()[1]
    sck.close()
    center_sock = os.path.join(tmp, "appcenter.sock")
    center_srv = VisAppCenter(center_sock, VisCenterHandler)
    threading.Thread(target=center_srv.serve_forever, daemon=True).start()
    up_srv = ThreadingHTTPServer(("127.0.0.1", UP_PORT), MockUpdateGH)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()
    open(os.path.join(data, "app-config.json"), "w", encoding="utf-8").write(json.dumps({
        "source": srcA,
        "remote": "openlist:/189/mynas",
        "mappings": [
            {"id": "ma", "local": srcA, "remote": "openlist:/189/mynas", "enabled": True},
            {"id": "mb", "local": srcB, "remote": "openlist:/189/其他", "enabled": True},
        ],
        "rclone_conf": "rclone.conf",
        "schedule_enabled": False,
        "schedule_time": "03:00",
        "transfers": 3,
        "checkers": 8,
        "notify_webhook": "",
        "notify_success": False,
        "legacy_container": "",
    }, ensure_ascii=False))
    env = dict(os.environ)
    env["MOCK_REMOTE_BASE"] = base
    env["MOCK_FILE_SPEED"] = "160000"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["PB_UPDATE_API_BASE"] = "http://127.0.0.1:%d" % UP_PORT
    env["PB_UPDATE_REPO"] = "xandy0209/FnCloudBackup"
    env["PB_APPCENTER_SOCK"] = center_sock
    env["PB_UPDATE_RESTART_WAIT"] = "0.4"
    env["PB_DOCKER_BIN"] = fake_docker
    env["FAKE_DOCKER_STATE"] = docker_state
    env["PB_OPENLIST_HTTP_PORT"] = str(closed_port)
    env["PB_ENV_CHECK_SECS"] = "0.2"
    proc = subprocess.Popen([sys.executable, SERVER, "--data-dir", data, "--port", str(PORT),
                             "--rc-port", str(PORT + 1), "--panel", PANEL], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                api("/api/ping")
                break
            except Exception:
                time.sleep(0.25)
        wait_api(lambda s: s["local"]["files"] == 12, 20, desc="scan 12 files")

        from playwright.sync_api import sync_playwright
        errs = []
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 1000}, device_scale_factor=1)
            pg.on("console", lambda m: errs.append("console:" + m.text) if m.type == "error" else None)
            pg.on("pageerror", lambda e: errs.append("pageerror:" + str(e)))
            pg.on("dialog", lambda d: d.accept())
            pg.goto(BASE + "/", wait_until="networkidle")
            pg.wait_for_timeout(1200)

            # ---- 首页：不直接呈现配置，只留配置按钮 ----
            check("页面标题为 Fn资料云备份", pg.title() == "Fn资料云备份", pg.title())
            check("首页标题为 Fn资料云备份", pg.locator("h1").inner_text().strip() == "Fn资料云备份",
                  pg.locator("h1").inner_text())
            wait_ui(lambda: pg.locator("#topVerState").inner_text().strip() != "", timeout=15, desc="top update state")
            check("顶部版本徽章显示 v1.3.1", pg.locator("#topVerNum").inner_text().strip() == "v1.3.1",
                  pg.locator("#topVerNum").inner_text())
            tb = pg.locator("#topVer").bounding_box()
            cb = pg.locator("#btnConfig").bounding_box()
            check("版本徽章位于配置按钮左侧", tb is not None and cb is not None
                  and abs((tb["y"] + tb["height"] / 2) - (cb["y"] + cb["height"] / 2)) < 14
                  and tb["x"] + tb["width"] <= cb["x"] + 1, (tb, cb))
            check("打开软件自动检测一次更新", UP_STATE["api_hit"] == 1, UP_STATE["api_hit"])
            check("顶部显示检测结果（已是最新版本）", "已是最新版本" in pg.locator("#topVerState").inner_text(),
                  pg.locator("#topVerState").inner_text())
            check("首页 logo 使用新图标", pg.locator(".brand .logo img").count() == 1
                  and pg.locator(".brand .logo img").get_attribute("src").startswith("data:image/png;base64,"),
                  pg.locator(".brand .logo img").get_attribute("src"))
            check("首页不显示目录映射区", not pg.locator("#mapList").is_visible()
                  and not pg.locator("#btnSave").is_visible() and not pg.locator("#btnAddMap").is_visible())
            check("首页不显示定时与设置", not pg.locator("#cfgSchedule").is_visible()
                  and not pg.locator("#cfgSchedule label.switch").is_visible()
                  and not pg.locator("#setTime").is_visible() and not pg.locator("#btnSave").is_visible())
            check("配置弹窗初始隐藏", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            check("首页有配置按钮", pg.locator("#btnConfig").is_visible() and "配置" in pg.locator("#btnConfig").inner_text())
            hdr = pg.locator("#btnConfig").bounding_box()
            check("配置按钮在顶部栏内", hdr is not None and hdr["y"] < 100, hdr)
            check("首页概览/图表/记录/日志仍可见", pg.locator("#vPct").is_visible() and pg.locator("#runs").is_visible()
                  and pg.locator("#activeList").is_visible() and pg.locator("#btnLog").is_visible())
            check("footSource 汇总映射", "2 条映射" in pg.locator("#footSource").inner_text(),
                  pg.locator("#footSource").inner_text())
            check("footer 显示 2 个云端目录", "2 个云端目录" in pg.locator("#footer").inner_text(),
                  pg.locator("#footer").inner_text())
            check("footer 描述为增量上传说明", "仅上传新增或变更的文件，不删除云端已有文件" in pg.locator("#footer").inner_text()
                  and "rclone copy --size-only" not in pg.locator("#footer").inner_text(), pg.locator("#footer").inner_text())
            check("OpenList 环境正常时不显示环境横幅", pg.evaluate("document.getElementById('envBanner').hidden === true"))
            check("配置弹窗环境提示默认隐藏", pg.evaluate("document.getElementById('envHint').hidden === true"))
            pg.screenshot(path=os.path.join(outdir, "home_no_cfg.png"), full_page=True)

            # ---- 点击配置按钮弹出配置弹窗 ----
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(300)
            check("配置弹窗标题", pg.locator("#cfgTitle").inner_text().strip() == "备份配置",
                  pg.locator("#cfgTitle").inner_text())
            check("弹窗内目录映射区可见", pg.locator("#cfgMaps").is_visible() and pg.locator("#mapList").is_visible()
                  and pg.locator("#btnAddMap").is_visible())
            check("配置弹窗只有一个保存按钮", pg.locator("#btnSaveMaps").count() == 0
                  and pg.locator("#btnSave").is_visible() and pg.locator("#btnSave").inner_text().strip() == "保存",
                  pg.locator("#btnSave").inner_text())
            check("弹窗内定时与设置区可见", pg.locator("#cfgSchedule").is_visible() and pg.locator("#cfgSchedule label.switch").is_visible()
                  and pg.locator("#setTime").is_visible() and pg.locator("#setTransfers").is_visible()
                  and pg.locator("#setWebhook").is_visible() and pg.locator("#btnSave").is_visible())
            check("弹窗内软件更新区可见", pg.locator("#cfgUpdate").is_visible() and pg.locator("#cfgUpdate label.switch").is_visible()
                  and pg.locator("#btnCheckUpdate").is_visible() and pg.locator("#updTitle").is_visible()
                  and not pg.locator("#btnInstallUpdate").is_visible() and not pg.locator("#cfgUpdate").evaluate("e => e.closest('.cfg-body').scrollWidth > e.closest('.cfg-body').clientWidth + 1"))
            check("更新区显示当前版本与仓库", "当前版本 v1.3.1" in pg.locator("#updVersion").inner_text()
                  and "xandy0209/FnCloudBackup" in pg.locator("#updVersion").inner_text(), pg.locator("#updVersion").inner_text())
            check("更新区显示打开软件检测结果", "已是最新版本" in pg.locator("#updTitle").inner_text().strip(),
                  pg.locator("#updTitle").inner_text())
            check("更新区自动更新开关默认开启", pg.locator("#setAutoUpdate").is_checked())
            pg.screenshot(path=os.path.join(outdir, "config_modal.png"))
            pg.wait_for_selector("#mapList .map-row")

            rows = pg.locator("#mapList .map-row")
            check("初始渲染 2 行映射", rows.count() == 2, rows.count())
            check("第 1 行本地路径", rows.nth(0).locator('input[data-act="local"]').input_value() == srcA)
            check("第 1 行云端路径", rows.nth(0).locator('input[data-act="remote"]').input_value() == "openlist:/189/mynas")
            check("第 2 行云端路径", rows.nth(1).locator('input[data-act="remote"]').input_value() == "openlist:/189/其他")
            st0 = rows.nth(0).locator(".map-status").inner_text()
            st1 = rows.nth(1).locator(".map-status").inner_text()
            print("  status0:", st0, "| status1:", st1)
            check("第 1 行状态显示待传", "待传" in st0 and "6" in st0, st0)
            check("第 2 行状态显示待传", "待传" in st1 and "6" in st1, st1)
            check("初始保存按钮禁用", pg.locator("#btnSave").is_disabled())

            # ---- 添加映射 ----
            pg.click("#btnAddMap")
            check("添加后 3 行", rows.count() == 3, rows.count())
            r2 = rows.nth(2)
            check("新行状态为未保存", "未保存" in r2.locator(".map-status").inner_text())
            check("修改后保存按钮可用", not pg.locator("#btnSave").is_disabled())

            # ---- 本地目录选择弹窗 ----
            r2.locator('input[data-act="local"]').fill(tmp)
            r2.locator('button[data-act="pick-local"]').click()
            pg.wait_for_selector("#pickerMask:not([hidden])")
            pg.wait_for_selector("#pickerBody .dir-item")
            check("本地弹窗标题", "本地目录" in pg.locator("#pickerTitle").inner_text())
            check("本地弹窗当前路径", pg.locator("#pickerPath").inner_text().strip() == tmp,
                  pg.locator("#pickerPath").inner_text())
            names = pg.locator("#pickerBody .dir-item .dn").all_inner_texts()
            print("  local dirs:", names)
            check("本地弹窗列出子目录含 srcA/srcB", "srcA" in names and "srcB" in names, names)
            pg.screenshot(path=os.path.join(outdir, "picker_local.png"))
            pg.locator('#pickerBody .dir-item:has-text("srcA")').click()
            pg.wait_for_function("p => !document.getElementById('pickerPick').disabled && document.getElementById('pickerPath').textContent === p", arg=srcA)
            check("本地弹窗进入 srcA", pg.locator("#pickerPath").inner_text().strip() == srcA,
                  pg.locator("#pickerPath").inner_text())
            check("空目录提示无子目录", "没有子目录" in pg.locator("#pickerBody").inner_text(),
                  pg.locator("#pickerBody").inner_text())
            up_enabled = not pg.locator("#pickerUp").is_disabled()
            check("本地弹窗上一级可用", up_enabled)
            # 上一级 → 回到 tmp
            pg.click("#pickerUp")
            pg.wait_for_function("p => !document.getElementById('pickerPick').disabled && document.getElementById('pickerPath').textContent === p", arg=tmp)
            check("上一级回到父目录", pg.locator("#pickerPath").inner_text().strip() == tmp,
                  pg.locator("#pickerPath").inner_text())
            pg.locator('#pickerBody .dir-item:has-text("srcA")').click()
            pg.wait_for_function("p => !document.getElementById('pickerPick').disabled && document.getElementById('pickerPath').textContent === p", arg=srcA)
            pg.click("#pickerPick")
            pg.wait_for_selector("#pickerMask[hidden]", state="attached")
            check("本地选择回填", rows.nth(2).locator('input[data-act="local"]').input_value() == srcA,
                  rows.nth(2).locator('input[data-act="local"]').input_value())

            # ---- 云端目录选择弹窗 ----
            rows.nth(2).locator('button[data-act="pick-remote"]').click()
            pg.wait_for_selector("#pickerBody .dir-item")
            check("云端弹窗标题", "云端目录" in pg.locator("#pickerTitle").inner_text())
            check("云端默认根为 openlist:", pg.locator("#pickerPath").inner_text().strip() == "openlist:",
                  pg.locator("#pickerPath").inner_text())
            cnames = pg.locator("#pickerBody .dir-item .dn").all_inner_texts()
            print("  remote root dirs:", cnames)
            check("云端根列出 189", "189" in cnames, cnames)
            pg.locator('#pickerBody .dir-item:has-text("189")').click()
            pg.wait_for_function("!document.getElementById('pickerPick').disabled && document.getElementById('pickerBody').querySelectorAll('.dir-item').length > 0")
            cnames2 = pg.locator("#pickerBody .dir-item .dn").all_inner_texts()
            print("  remote /189 dirs:", cnames2)
            check("云端 /189 列出 mynas/其他", "mynas" in cnames2 and "其他" in cnames2, cnames2)
            pg.screenshot(path=os.path.join(outdir, "picker_remote.png"))
            pg.locator('#pickerBody .dir-item:has-text("其他")').click()
            pg.wait_for_function("!document.getElementById('pickerPick').disabled && document.getElementById('pickerPath').textContent === 'openlist:/189/其他'")
            pg.click("#pickerPick")
            pg.wait_for_selector("#pickerMask[hidden]", state="attached")
            check("云端选择回填", rows.nth(2).locator('input[data-act="remote"]').input_value() == "openlist:/189/其他",
                  rows.nth(2).locator('input[data-act="remote"]').input_value())
            check("选择后状态变未保存", "未保存" in rows.nth(2).locator(".map-status").inner_text())

            # 关闭弹窗（Esc）
            rows.nth(2).locator('button[data-act="pick-local"]').click()
            pg.wait_for_selector("#pickerMask:not([hidden])")
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(200)
            check("Esc 关闭弹窗", pg.evaluate("document.getElementById('pickerMask').hidden === true"))
            check("Esc 关选择弹窗后配置弹窗仍在", pg.evaluate("document.getElementById('cfgMask').hidden === false"))

            # ---- 删除第 3 行 ----
            rows.nth(2).locator('button[data-act="del"]').click()
            check("删除后 2 行", rows.count() == 2, rows.count())

            # ---- 配置弹窗关闭方式与重开 ----
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(200)
            check("Esc 关闭配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            check("关闭后映射区回到隐藏", not pg.locator("#mapList").is_visible())
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(250)
            check("重开弹窗草稿保留", rows.count() == 2, rows.count())
            pg.click("#cfgClose")
            pg.wait_for_timeout(200)
            check("× 关闭配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(200)
            pg.mouse.click(6, 6)
            pg.wait_for_timeout(200)
            check("点击遮罩关闭配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(250)
            check("再次打开弹窗仍 2 行", rows.count() == 2, rows.count())

            # ---- 未保存的新增映射/设置：关闭弹窗后应丢弃 ----
            tr0 = pg.locator("#setTransfers").input_value()
            pg.click("#btnAddMap")
            check("临时新增第 3 行", rows.count() == 3, rows.count())
            pg.locator("#setTransfers").select_option("5" if tr0 != "5" else "3")
            pg.click("#cfgDone")
            pg.wait_for_timeout(250)
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(250)
            check("未保存的新增映射关闭后被丢弃", rows.count() == 2, rows.count())
            check("未保存的设置关闭后恢复已保存值", pg.locator("#setTransfers").input_value() == tr0,
                  pg.locator("#setTransfers").input_value() + " != " + tr0)
            check("丢弃后保存按钮禁用", pg.locator("#btnSave").is_disabled())

            # ---- 停用第 2 行并保存 ----
            rows.nth(1).locator("label.switch").click()
            pg.wait_for_timeout(200)
            check("停用后行加 off 类", "off" in (rows.nth(1).get_attribute("class") or ""))
            check("停用后状态为已停用", "已停用" in rows.nth(1).locator(".map-status").inner_text())
            pg.click("#btnSave")
            pg.wait_for_function("document.getElementById('saveMsg').textContent.indexOf('已保存') >= 0")
            s = wait_api(lambda x: x["config"]["mappings"][1]["enabled"] is False, 10, desc="save disable")
            check("保存后服务端 enabled=false", s["config"]["mappings"][1]["enabled"] is False)
            pg.wait_for_timeout(600)
            check("停用保存后保存按钮禁用", pg.locator("#btnSave").is_disabled())
            check("停用映射状态显示已停用", "已停用" in rows.nth(1).locator(".map-status").inner_text(),
                  rows.nth(1).locator(".map-status").inner_text())
            s = api("/api/status")
            check("停用后 local 汇总仅 6 个文件", s["local"]["files"] == 6, s["local"])
            # 重新启用
            rows.nth(1).locator("label.switch").click()
            pg.click("#btnSave")
            wait_api(lambda x: x["config"]["mappings"][1]["enabled"] is True, 10, desc="re-enable")
            wait_api(lambda x: x["local"]["files"] == 12, 15, desc="rescan 12")
            pg.wait_for_timeout(600)

            # ---- 定时与设置（弹窗内修改并保存）----
            import datetime
            check("设置回填定时时间", pg.locator("#setTime").input_value() == "03:00", pg.locator("#setTime").input_value())
            check("设置回填并发数", pg.locator("#setTransfers").input_value() == "3", pg.locator("#setTransfers").input_value())
            check("设置回填定时开关为关", not pg.locator("#setEnabled").is_checked())
            now_ = datetime.datetime.now()
            cand = now_ + datetime.timedelta(minutes=90)
            hm = cand.strftime("%H:%M") if cand.date() == now_.date() else "23:59"
            pg.locator("#cfgSchedule label.switch").click()
            pg.locator("#setTransfers").select_option("5")
            pg.locator("#setTime").fill(hm)
            pg.locator("#setWebhook").fill("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test123")
            pg.locator("#cfgUpdate label.switch").click()
            pg.click("#btnSave")
            s = wait_api(lambda x: x["config"]["schedule_enabled"] is True and x["config"]["transfers"] == 5
                         and x["config"]["schedule_time"] == hm and x["config"].get("notify_webhook_set") is True
                         and x["config"].get("auto_update") is False,
                         10, 0.2, "settings saved")
            check("设置保存：定时/时间/并发/webhook/自动更新 生效",
                  s["config"]["schedule_enabled"] is True and s["config"]["schedule_time"] == hm
                  and s["config"]["transfers"] == 5 and s["config"]["notify_webhook_set"] is True
                  and s["config"].get("auto_update") is False, s["config"])
            pg.wait_for_timeout(500)
            check("自动更新关闭后控件与状态同步", not pg.locator("#setAutoUpdate").is_checked()
                  and (s["update"] or {}).get("auto_update") is False, s.get("update"))
            pg.wait_for_timeout(400)
            check("设置保存后提示已保存", "已保存" in pg.locator("#saveMsg").inner_text(), pg.locator("#saveMsg").inner_text())
            check("设置保存后控件回填一致", pg.locator("#setTransfers").input_value() == "5"
                  and pg.locator("#setTime").input_value() == hm and pg.locator("#setEnabled").is_checked())
            check("webhook 已设置占位提示", "已设置" in (pg.locator("#setWebhook").get_attribute("placeholder") or ""),
                  pg.locator("#setWebhook").get_attribute("placeholder"))
            check("清除 webhook 按钮出现", pg.locator("#btnClearHook").is_visible())
            pg.screenshot(path=os.path.join(outdir, "config_modal_settings.png"))
            # 清除 webhook、关闭定时，恢复测试前状态
            pg.locator("#cfgSchedule label.switch").click()
            pg.locator("#cfgUpdate label.switch").click()
            pg.click("#btnClearHook")
            pg.click("#btnSave")
            s = wait_api(lambda x: x["config"]["schedule_enabled"] is False and x["config"].get("notify_webhook_set") is False
                         and x["config"].get("auto_update") is True,
                         10, 0.2, "settings cleared")
            check("设置清除：定时关闭且 webhook 已清、自动更新恢复开启", s["config"]["schedule_enabled"] is False
                  and s["config"]["notify_webhook_set"] is False and s["config"].get("auto_update") is True, s["config"])
            pg.wait_for_timeout(500)
            check("清除后按钮隐藏", not pg.locator("#btnClearHook").is_visible())
            check("自动更新恢复开启后状态同步", pg.locator("#setAutoUpdate").is_checked()
                  and (s["update"] or {}).get("auto_update") is True, s.get("update"))

            # ---- 软件更新：手动检查更新 → 下载校验 → 应用中心 RPC 升级 ----
            UP_STATE["tag"] = "v1.3.2"
            pg.click("#btnCheckUpdate")
            wait_ui(lambda: "发现新版本 v1.3.2" in pg.locator("#updTitle").inner_text(), timeout=15, desc="update found")
            check("检查更新后显示新版本", "发现新版本 v1.3.2" in pg.locator("#updTitle").inner_text(),
                  pg.locator("#updTitle").inner_text())
            check("手动检测到新版本不自动安装", not api("/api/status")["update"]["installing"]
                  and "发现新版本 v1.3.2" in pg.locator("#topVerState").inner_text(),
                  pg.locator("#topVerState").inner_text())
            check("显示立即更新按钮", pg.locator("#btnInstallUpdate").is_visible()
                  and not pg.locator("#btnInstallUpdate").is_disabled())
            check("显示版本说明", pg.locator("#updNotes").is_visible() and "自动更新" in pg.locator("#updNotes").inner_text(),
                  pg.locator("#updNotes").inner_text())
            check("显示发布页链接", pg.locator("#linkRelease").is_visible()
                  and "releases/tag/v1.3.2" in (pg.locator("#linkRelease").get_attribute("href") or ""),
                  pg.locator("#linkRelease").get_attribute("href"))
            check("更新区显示上次检查", "上次检查" in pg.locator("#updResult").inner_text(),
                  pg.locator("#updResult").inner_text())
            pg.screenshot(path=os.path.join(outdir, "config_modal_update.png"))
            pg.click("#btnInstallUpdate")
            s = wait_api(lambda x: "等待应用重启" in (x["update"].get("last_result") or "") and not x["update"]["installing"],
                         25, 0.2, "update install queued")
            check("更新安装：无错误", (s["update"] or {}).get("error") == "", (s["update"] or {}).get("error"))
            wait_ui(lambda: "等待应用重启" in (pg.locator("#updSub").inner_text() + pg.locator("#updTitle").inner_text()),
                    timeout=10, desc="ui queued hint")
            check("更新安装：按钮文案变为再次更新", pg.locator("#btnInstallUpdate").inner_text().strip() == "再次更新",
                  pg.locator("#btnInstallUpdate").inner_text())
            wait_ui(lambda: any(r["path"] == "/rpc/v1/update/task" for r in VIS_CENTER["requests"]),
                    timeout=10, desc="fake app center update task")
            reqs = [dict(r) for r in VIS_CENTER["requests"]]
            paths = [r["path"] for r in reqs]
            check("更新安装走应用中心 RPC",
                  paths[:1] == ["/rpc/v1/download/task"] and "/rpc/v1/download/status" in paths
                  and "/rpc/v1/update/info" in paths and paths[-1] == "/rpc/v1/update/task", paths)
            task_payload = reqs[-1]["payload"] or {}
            sysp = task_payload.get("systemParameters") or {}
            check("update/task 载荷含版本与签名指纹",
                  task_payload.get("updateVersion") == "1.3.2"
                  and task_payload.get("appName") == "FnCloudBackup"
                  and task_payload.get("packageType") == "path"
                  and sysp.get("signatureConfirmation") == "visfp"
                  and sysp.get("installVolumeID") == 0 and sysp.get("immediateStart") is True,
                  task_payload)
            exp_sha = hashlib.sha256(UP_PAYLOAD).hexdigest()
            check("更新安装包 sha256 校验一致", VIS_CENTER.get("fpk_sha") == exp_sha, VIS_CENTER.get("fpk_sha"))
            pend = json.load(open(os.path.join(data, "update-pending.json"), encoding="utf-8"))
            check("更新 pending 标记 1.3.1 → 1.3.2", pend["from"] == "1.3.1" and pend["to"] == "1.3.2", pend)
            pg.screenshot(path=os.path.join(outdir, "config_modal_update_queued.png"))

            # ---- 开始备份（运行中锁定）：先关闭弹窗点立即备份，再打开弹窗查看 ----
            pg.click("#cfgDone")
            pg.wait_for_selector("#cfgMask[hidden]", state="attached")
            check("关闭按钮关闭配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            pg.click("#btnStart")
            s = wait_api(lambda x: x["state"] == "running" and x.get("job") and x["job"].get("active_id"),
                         15, 0.2, "running active")
            pg.wait_for_timeout(900)
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(1200)
            check("运行中仍可打开配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === false"))
            run_loc = rows.nth(0).locator('input[data-act="local"]')
            check("运行中输入锁定", run_loc.is_disabled())
            check("运行中删除按钮锁定", rows.nth(0).locator('button[data-act="del"]').is_disabled())
            check("运行中保存按钮禁用", pg.locator("#btnSave").is_disabled())
            check("运行中不能添加映射", pg.locator("#btnAddMap").is_disabled())
            check("运行中提示文案", "运行中" in pg.locator("#mapsHint").inner_text(),
                  pg.locator("#mapsHint").inner_text())
            fr = pg.locator("#footRight").inner_text()
            print("  footRight running:", fr)
            check("footRight 显示映射进度", "映射 1/2" in fr, fr)
            st_run = rows.nth(0).locator(".map-status").inner_text()
            st_wait = rows.nth(1).locator(".map-status").inner_text()
            print("  running status0:", st_run, "| status1:", st_wait)
            check("运行中第 1 行显示备份中", "备份中" in st_run, st_run)
            check("运行中第 2 行显示等待执行", "等待执行" in st_wait, st_wait)
            pg.wait_for_timeout(400)
            pg.screenshot(path=os.path.join(outdir, "maps_running.png"))

            # 等映射 A 完成、切到映射 B 时再暂停
            wait_api(lambda x: x.get("job") and x["job"].get("active_id") == "mb", 30, 0.1, "map B active")
            pg.wait_for_timeout(900)
            fr2 = pg.locator("#footRight").inner_text()
            st_a2 = rows.nth(0).locator(".map-status").inner_text()
            print("  map B active footRight:", fr2, "| status0:", st_a2)
            check("切到第 2 条映射时 footRight 2/2", "映射 2/2" in fr2, fr2)
            check("映射 A 完成后显示已完成", "已完成" in st_a2, st_a2)

            # ---- 暂停（关闭弹窗点暂停，再打开弹窗查看）----
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(200)
            check("暂停前 Esc 关闭配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            pg.click("#btnPause")
            s = wait_api(lambda x: x["state"] == "paused", 20, 0.3, "paused")
            lr = s["last_run"]
            check("暂停记录 detail 含 done/paused", lr["status"] == "paused" and len(lr["detail"]) == 2
                  and lr["detail"][0]["status"] == "done" and lr["detail"][1]["status"] == "paused", lr)
            pg.wait_for_timeout(600)
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(2400)
            st_a = rows.nth(0).locator(".map-status").inner_text()
            st_b = rows.nth(1).locator(".map-status").inner_text()
            print("  paused status0:", st_a, "| status1:", st_b)
            check("暂停横幅提示", "备份已暂停" in pg.locator("#banner").inner_text(),
                  pg.locator("#banner").inner_text())
            check("暂停后第 1 行已完成", "已是最新" in st_a or "已完成" in st_a, st_a)
            check("暂停后第 2 行仍有待传", "待传" in st_b and "待传 0" not in st_b, st_b)
            check("暂停后解除锁定", not rows.nth(0).locator('input[data-act="local"]').is_disabled())
            pg.wait_for_timeout(400)
            pg.screenshot(path=os.path.join(outdir, "maps_paused.png"))

            # ---- 停止（退出暂停）再完整跑一轮 ----
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(200)
            check("停止前 Esc 关闭配置弹窗", pg.evaluate("document.getElementById('cfgMask').hidden === true"))
            pg.click("#btnStop")
            wait_api(lambda x: x["state"] == "idle" and x.get("job") is None, 20, 0.3, "stopped")
            pg.wait_for_timeout(800)
            pg.click("#btnStart")
            wait_api(lambda x: x["state"] == "running", 10, 0.2, "restart running")
            wait_api(lambda x: x["state"] == "idle" and x.get("job") is None, 90, 0.5, "completed")
            pg.wait_for_timeout(600)
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            wait_ui(lambda: ("已是最新" in rows.nth(0).locator(".map-status").inner_text() or "已完成" in rows.nth(0).locator(".map-status").inner_text())
                    and ("已是最新" in rows.nth(1).locator(".map-status").inner_text() or "已完成" in rows.nth(1).locator(".map-status").inner_text()),
                    12, 0.4, "ui done rows")
            pg.wait_for_timeout(800)
            st_a = rows.nth(0).locator(".map-status").inner_text()
            st_b = rows.nth(1).locator(".map-status").inner_text()
            print("  done status0:", st_a, "| status1:", st_b)
            check("完成后状态正常", ("已是最新" in st_a or "已完成" in st_a) and ("已是最新" in st_b or "已完成" in st_b),
                  st_a + " / " + st_b)
            first_run = pg.locator("#runs .run:not(.head)").nth(0)
            print("  first run row:", first_run.inner_text().replace("\n", " | "))
            check("记录行显示 2 个目录", "2 个目录" in first_run.inner_text(), first_run.inner_text())
            check("第 1 行有成功圆点", rows.nth(0).locator(".ms-dot.done").count() == 1)
            s = api("/api/status")
            check("两映射均已完成", s["last_run"]["status"] == "done" and len(s["last_run"]["detail"]) == 2,
                  s["last_run"])
            check("远端 A 收到 6 个文件", len(os.listdir(os.path.join(base, "189", "mynas"))) >= 6)
            check("远端 B 收到文件", os.path.isfile(os.path.join(base, "189", "其他", "2025", "VID_00.mp4")))
            pg.wait_for_timeout(400)
            pg.screenshot(path=os.path.join(outdir, "maps_done.png"))
            size_ok = pg.evaluate("""() => {
                const rows = [...document.querySelectorAll('#runs .run:not(.head)')];
                if (!rows.length) return false;
                return rows.every(r => {
                    const cells = r.querySelectorAll('.col-hide');
                    const el = cells[cells.length - 1];
                    return !!el && el.scrollWidth <= el.clientWidth + 1 && !!el.getAttribute('title');
                });
            }""")
            check("最近备份记录大小列完整显示（不截断）", size_ok)

            # ---- 四档宽度：配置弹窗内无横向溢出 ----
            for w in (1440, 980, 760, 420):
                pg.set_viewport_size({"width": w, "height": 1000})
                pg.wait_for_timeout(350)
                sw = pg.evaluate("document.documentElement.scrollWidth")
                iw = pg.evaluate("window.innerWidth")
                check("弹窗宽度 %d 无横向溢出" % w, sw <= iw + 1, "scrollWidth=%s innerWidth=%s" % (sw, iw))
                over = pg.evaluate("(() => { const b = document.getElementById('cfgBody'); return b.scrollWidth - b.clientWidth; })()")
                check("弹窗宽度 %d 内部无横向滚动" % w, over <= 1, over)
                mb = pg.locator(".cfg-modal").bounding_box()
                check("弹窗宽度 %d 弹窗在视口内" % w, mb is not None and mb["x"] >= -1 and mb["x"] + mb["width"] <= iw + 1, mb)
                ov = pg.evaluate("""() => {
                    const bad = [];
                    const vw = window.innerWidth;
                    document.querySelectorAll('#mapList .map-row, #mapList .map-field, #mapList input, #mapList button').forEach(el => {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && (r.right > vw + 1 || r.left < -1)) bad.push(el.tagName + '.' + el.className + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
                    });
                    return bad;
                }""")
                check("宽度 %d 映射元素不越界" % w, len(ov) == 0, ov[:5])
                if w == 760:
                    pg.screenshot(path=os.path.join(outdir, "maps_760.png"))

            # ---- 关闭弹窗后首页：无横向溢出 ----
            pg.set_viewport_size({"width": 1280, "height": 1000})
            pg.wait_for_timeout(250)
            pg.click("#cfgDone")
            pg.wait_for_selector("#cfgMask[hidden]", state="attached")
            pg.wait_for_timeout(300)
            pg.screenshot(path=os.path.join(outdir, "home_final.png"), full_page=True)
            for w in (1440, 980, 760, 420):
                pg.set_viewport_size({"width": w, "height": 1000})
                pg.wait_for_timeout(350)
                sw = pg.evaluate("document.documentElement.scrollWidth")
                iw = pg.evaluate("window.innerWidth")
                check("首页宽度 %d 无横向溢出" % w, sw <= iw + 1, "scrollWidth=%s innerWidth=%s" % (sw, iw))
                if w == 760:
                    pg.screenshot(path=os.path.join(outdir, "home_760.png"), full_page=True)

            # ---- 环境自检提示：未安装 / 未配置存储 / 恢复 ----
            set_docker_state(docker_state, "not_installed", ol_dir)
            wait_ui(lambda: pg.locator("#envBanner").is_visible()
                    and "未检测到 OpenList" in pg.locator("#envBanner").inner_text(),
                    12, 0.4, "env not_installed banner")
            check("未安装 OpenList 时首页给出提示", "未检测到 OpenList" in pg.locator("#envBanner").inner_text(),
                  pg.locator("#envBanner").inner_text())
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            wait_ui(lambda: pg.locator("#envHint").is_visible()
                    and "未检测到 OpenList" in pg.locator("#envHint").inner_text(),
                    6, 0.25, "envHint not_installed")
            check("配置弹窗给出未安装 OpenList 提示", "未检测到 OpenList" in pg.locator("#envHint").inner_text())
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(250)

            set_openlist_storages(ol_db, 0)
            set_docker_state(docker_state, "ok", ol_dir)
            wait_ui(lambda: pg.locator("#envBanner").is_visible()
                    and "尚未配置存储" in pg.locator("#envBanner").inner_text(),
                    12, 0.4, "env no_storage banner")
            check("OpenList 未配置存储时首页给出提示", "尚未配置存储" in pg.locator("#envBanner").inner_text(),
                  pg.locator("#envBanner").inner_text())

            set_openlist_storages(ol_db, 1)
            wait_ui(lambda: pg.evaluate("document.getElementById('envBanner').hidden === true"),
                    12, 0.4, "env ok banner hidden")
            check("OpenList 恢复后环境提示消失", pg.evaluate("document.getElementById('envBanner').hidden === true"))

            # ---- 清空映射：首页引导配置 ----
            r = api("/api/settings", {"mappings": []})
            check("可通过设置清空映射", r.get("ok") is True and r.get("config", {}).get("mappings") == [], r)
            wait_ui(lambda: pg.locator("#banner").is_visible()
                    and "尚未配置备份目录映射" in pg.locator("#banner").inner_text(),
                    10, 0.3, "empty mappings banner")
            check("空映射首页提示首次必须配置", "首次使用必须先添加" in pg.locator("#banner").inner_text(),
                  pg.locator("#banner").inner_text())
            check("空映射时立即备份按钮禁用", pg.locator("#btnStart").is_disabled())
            check("空映射底部文案", "尚未配置备份目标" in pg.locator("#footer").inner_text()
                  and "尚未配置备份映射" in pg.locator("#footSource").inner_text(),
                  pg.locator("#footer").inner_text() + " / " + pg.locator("#footSource").inner_text())
            pg.click("#btnConfig")
            pg.wait_for_selector("#cfgMask:not([hidden])")
            pg.wait_for_timeout(350)
            check("配置弹窗空映射引导", "首次使用必须添加" in pg.locator("#mapList .map-empty").inner_text(),
                  pg.locator("#mapList .map-empty").inner_text())
            check("空映射时配置提示更新", "尚未配置备份映射" in pg.locator("#mapsHint").inner_text(),
                  pg.locator("#mapsHint").inner_text())
            check("空映射时定时说明更新", "未配置备份映射" in pg.locator("#nextRunText").inner_text(),
                  pg.locator("#nextRunText").inner_text())
            pg.screenshot(path=os.path.join(outdir, "config_empty_maps.png"))
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(250)
            pg.screenshot(path=os.path.join(outdir, "home_empty_maps.png"), full_page=True)

            check("无 console/page 报错", len(errs) == 0, errs[:5])
            b.close()
        print("\nMAPS UI PASSES:", len(PASSES), "FAILS:", len(FAILS))
        if FAILS:
            for f in FAILS:
                print(" -", f)
            sys.exit(1)
    finally:
        try:
            up_srv.shutdown()
            up_srv.server_close()
        except Exception:
            pass
        try:
            center_srv.shutdown()
            center_srv.server_close()
        except Exception:
            pass
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
