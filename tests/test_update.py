#!/usr/bin/env python3
"""自动更新（GitHub Release mock + 假 fnOS 应用中心 RPC）端到端测试。

用法: python3 tests/test_update.py
"""
import hashlib
import json
import os
import re
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "src", "backend", "pb_server.py")
PANEL = os.path.join(ROOT, "src", "backend", "panel.html")
PORT = 18890
BASE = "http://127.0.0.1:%d" % PORT
MOCK_PORT = 18991

APP_VERSION = "1.3.1"
NEXT_VERSION = "1.3.2"
AUTO_VERSION = "1.3.3"
CENTER_FP = "fakefp0123456789abcdef"
CENTER_TASK_ID = "1797000000000000000-FnCloudBackup"
CENTER_DL_ID = "file_1797000000000000001"

STATE = {
    "mode": "ok",          # ok | notfound | nofpk
    "tag": "v1.2.2",
    "fpk_name": "FnCloudBackup-1.2.2.fpk",
    "payload": b"",
    "sha_text": "",
    "api_hit": 0,
    "fpk_hit": 0,
    "sha_hit": 0,
}
STATE_LOCK = threading.Lock()

# 假 fnOS 应用中心状态
CENTER = {
    "mode": "ok",   # ok | dl_bad_status | dl_not_installed | dl_version_mismatch | dl_timeout
                    #    | info_fail | info_constraint | task_fail | task_fail_10900
    "requests": [],  # [{"method","path","payload"}]
    "status_polls": 0,
    "fpk_sha": "",
    "pkg_path": "",
    "version": "",
}
CENTER_LOCK = threading.Lock()


def set_release(tag, mode="ok", sha_mode="good"):
    payload = os.urandom(200 * 1024)
    name = "FnCloudBackup-%s.fpk" % tag.lstrip("vV")
    digest = hashlib.sha256(payload).hexdigest()
    if sha_mode == "bad":
        digest = "0" * 64
    sha_text = "%s  %s\n" % (digest, name)
    with STATE_LOCK:
        STATE.update({"mode": mode, "tag": tag, "fpk_name": name, "payload": payload,
                      "sha_text": sha_text})
    return name, payload, hashlib.sha256(payload).hexdigest()


def center_reset(mode="ok"):
    with CENTER_LOCK:
        CENTER.update({"mode": mode, "requests": [], "status_polls": 0,
                       "fpk_sha": "", "pkg_path": "", "version": ""})


def center_requests():
    with CENTER_LOCK:
        return [dict(x) for x in CENTER["requests"]]


class MockGH(BaseHTTPRequestHandler):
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
        with STATE_LOCK:
            st = dict(STATE)
        base = "http://127.0.0.1:%d" % MOCK_PORT
        if self.path.startswith("/repos/"):
            with STATE_LOCK:
                STATE["api_hit"] += 1
            if st["mode"] == "notfound":
                self._send(404, json.dumps({"message": "Not Found"}), "application/json")
                return
            assets = []
            if st["mode"] != "nofpk":
                assets = [
                    {"name": st["fpk_name"], "size": len(st["payload"]),
                     "browser_download_url": base + "/assets/" + st["fpk_name"]},
                    {"name": st["fpk_name"] + ".sha256", "size": len(st["sha_text"]),
                     "browser_download_url": base + "/assets/" + st["fpk_name"] + ".sha256"},
                ]
            rel = {
                "tag_name": st["tag"],
                "name": "Fn资料云备份 " + st["tag"],
                "html_url": "https://github.com/xandy0209/FnCloudBackup/releases/tag/" + st["tag"],
                "body": "本版本更新说明\n- 自动更新\n- 改名",
                "published_at": "2026-12-19T00:00:00Z",
                "assets": assets,
            }
            self._send(200, json.dumps(rel, ensure_ascii=False), "application/json; charset=utf-8")
            return
        if self.path == "/assets/" + st["fpk_name"]:
            with STATE_LOCK:
                STATE["fpk_hit"] += 1
            self._send(200, st["payload"], "application/octet-stream")
            return
        if self.path == "/assets/" + st["fpk_name"] + ".sha256":
            with STATE_LOCK:
                STATE["sha_hit"] += 1
            self._send(200, st["sha_text"], "text/plain; charset=utf-8")
            return
        self._send(404, "not found", "text/plain")


def center_dispatch(method, path, payload):
    """模拟 fnOS 应用中心 daemon 的 /rpc/v1/* JSON 接口。"""
    with CENTER_LOCK:
        CENTER["requests"].append({"method": method, "path": path, "payload": payload})
        mode = CENTER["mode"]

    def ok(data):
        return json.dumps({"code": 0, "msg": "", "data": data}, ensure_ascii=False)

    def err(code, msg=""):
        return json.dumps({"code": code, "msg": msg, "data": None})

    if path == "/rpc/v1/download/task":
        p = payload or {}
        fpk = str(p.get("path") or "")
        if not os.path.isfile(fpk):
            return err(10901, "package not found")
        try:
            with open(fpk, "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
        except OSError:
            sha = ""
        ver = ""
        m = re.search(r"-(\d+\.\d+\.\d+)\.fpk$", os.path.basename(fpk))
        if m:
            ver = m.group(1)
        with CENTER_LOCK:
            CENTER["fpk_sha"] = sha
            CENTER["version"] = ver
            CENTER["pkg_path"] = "/vol1/appcenter-downloads/FnCloudBackup-%s-tpk" % ver
            CENTER["status_polls"] = 0
        return ok({"downloadTaskId": CENTER_DL_ID})
    if path == "/rpc/v1/download/status":
        with CENTER_LOCK:
            CENTER["status_polls"] += 1
            polls = CENTER["status_polls"]
            ver = CENTER["version"]
            pkg_path = CENTER["pkg_path"]
        if mode == "dl_bad_status":
            return ok({"status": 3, "progress": 1, "installed": False})
        if mode == "dl_timeout":
            return ok({"status": 1, "progress": 0.2, "installed": False})
        if mode == "dl_not_installed":
            return ok({"status": 2, "progress": 1, "installed": False, "version": ver})
        if polls < 2:
            return ok({"status": 1, "progress": 0.5, "installed": False})
        wk = {"status": 2, "progress": 1, "installed": True, "packageType": "path",
              "path": pkg_path, "name": "FnCloudBackup", "version": ver}
        if mode == "dl_version_mismatch":
            wk["version"] = "9.9.9"
        return ok(wk)
    if path == "/rpc/v1/update/info":
        if mode == "info_fail":
            return err(10030, "updateVersion required")
        if mode == "info_constraint":
            return ok({"constraint": {"isSystemVersionMatch": False},
                       "wizardInfo": {}, "packageVerification": {}})
        ver = str((payload or {}).get("updateVersion") or "")
        return ok({
            "applicationInfo": {"appName": "FnCloudBackup", "version": ver},
            "constraint": {"isSystemVersionMatch": True, "isArchMatch": True},
            "packageVerification": {"status": "unsigned", "reason": "signature_missing",
                                    "fingerprint": CENTER_FP, "requiresConfirmation": True},
            "wizardInfo": {"hasWizard": False, "hasLicense": False, "installType": "root",
                           "installedType": "root", "installedVolumeID": 0, "isStartStop": True},
            "relation": {},
        })
    if path == "/rpc/v1/update/task":
        if mode == "task_fail":
            return err(10236, "")
        if mode == "task_fail_10900":
            return err(10900, "upgrade task already running")
        return ok({"taskId": CENTER_TASK_ID})
    if path == "/rpc/v1/common/status":
        return ok({"outputText": "", "progress": 100, "status": 2})
    return err(10001, "unknown path " + path)


class FakeCenterHandler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline()
        if not line:
            return
        parts = line.decode("utf-8", "replace").strip().split()
        method = parts[0] if parts else ""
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
        body = center_dispatch(method, path, payload).encode("utf-8")
        # /rpc/v1/update/info 用 chunked 响应，覆盖客户端的分块解码逻辑
        if path == "/rpc/v1/update/info":
            chunks = b""
            for i in range(0, len(body), 17):
                part = body[i:i + 17]
                chunks += ("%x\r\n" % len(part)).encode("ascii") + part + b"\r\n"
            chunks += b"0\r\n\r\n"
            head = ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n").encode("ascii")
            self.wfile.write(head + chunks)
        else:
            head = ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    "Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)).encode("ascii")
            self.wfile.write(head + body)
        try:
            self.wfile.flush()
        except OSError:
            pass


class FakeAppCenter(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def api(path, body=None, port=PORT, timeout=60):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data,
                                 method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": False, "error": raw, "http_status": e.code}


def wait_for(fn, timeout=30, interval=0.2, desc="condition"):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            last = fn()
        except Exception:
            last = None
        if last:
            return last
        time.sleep(interval)
    raise AssertionError("timeout waiting for %s (last=%r)" % (desc, last))


def check(cond, msg):
    if not cond:
        raise AssertionError("FAIL: " + msg)
    print("  PASS:", msg)


def wait_update_idle_error(timeout=20, desc="install error"):
    """等待安装结束且报告错误，返回 update 字典。"""
    def probe():
        u = api("/api/status")["update"]
        if not u.get("installing") and u.get("error"):
            return u
        return None
    return wait_for(probe, timeout=timeout, desc=desc)


def expect_install_error(tag, release_tag, mode, expect_substr, desc, data, up_dir):
    """运行一次手动更新，检查它以预期原因失败，并清理状态。"""
    print("[%s] %s" % (tag, desc))
    center_reset(mode)
    set_release(release_tag)
    api("/api/update/check", {})
    r = api("/api/update/install", {})
    check(r.get("ok") is True, "install request accepted")
    u = wait_update_idle_error()
    subs = [expect_substr] if isinstance(expect_substr, str) else list(expect_substr)
    for s in subs:
        check(s in (u.get("error") or ""), "error contains %r: %s" % (s, u.get("error")))
    check(u.get("last_result") == "更新失败", "last_result 更新失败")
    check(not os.path.exists(os.path.join(data, "update-pending.json")),
          "pending marker removed after failure")
    ustate = json.load(open(os.path.join(data, "update-state.json"), encoding="utf-8"))
    last = ustate.get("last_install") or {}
    check(last.get("result") == "failed" and last.get("to") == release_tag.lstrip("v"),
          "failed install recorded in state")
    check(ustate.get("history") and ustate["history"][0]["result"] == "failed", "history head failed")
    parts = [f for f in os.listdir(up_dir) if f.endswith(".part")] if os.path.isdir(up_dir) else []
    check(parts == [], "no leftover .part files after failed install")


def start_backend(server_path, data, port, env):
    return subprocess.Popen([sys.executable, server_path, "--data-dir", data,
                             "--port", str(port), "--rc-port", str(port + 1),
                             "--panel", PANEL],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_backend(proc):
    if proc is None:
        return
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def main():
    tmp = tempfile.mkdtemp(prefix="pb-upd-")
    data = os.path.join(tmp, "data")
    os.makedirs(data, exist_ok=True)
    sock_path = os.path.join(tmp, "appcenter.sock")
    center_reset("ok")

    srv = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockGH)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("[mock github] http://127.0.0.1:%d" % MOCK_PORT)

    center = FakeAppCenter(sock_path, FakeCenterHandler)
    threading.Thread(target=center.serve_forever, daemon=True).start()
    print("[fake app center] %s" % sock_path)

    base_env = dict(os.environ)
    base_env.pop("PB_UPDATE_REPO", None)
    base_env["PB_UPDATE_API_BASE"] = "http://127.0.0.1:%d" % MOCK_PORT
    base_env["PB_UPDATE_REPO"] = "xandy0209/FnCloudBackup"
    base_env["PB_APPCENTER_SOCK"] = sock_path
    base_env["PB_UPDATE_RESTART_WAIT"] = "0.5"
    base_env["PB_UPDATE_RPC_TIMEOUT"] = "5"
    base_env["PB_UPDATE_PREPARE_TIMEOUT"] = "1.2"
    base_env["NO_PROXY"] = "127.0.0.1,localhost"

    # 初始配置：关闭自动更新，关闭定时
    with open(os.path.join(data, "app-config.json"), "w", encoding="utf-8") as f:
        json.dump({
            "schedule_enabled": False, "schedule_time": "03:00", "transfers": 3,
            "notify_webhook": "", "notify_success": False, "auto_update": False,
            "source": "/tmp/none", "remote": "openlist:/189/mynas", "rclone_conf": "rclone.conf",
            "mappings": [{"id": "default", "local": "/tmp/none", "remote": "openlist:/189/mynas", "enabled": True}],
        }, f)

    up_dir = os.path.join(data, "updates")
    env1 = dict(base_env)
    proc = start_backend(SERVER, data, PORT, env1)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="backend up")
        st = api("/api/status")
        check(st.get("ok") is True, "status ok")
        u = st.get("update") or {}
        check(u.get("current_version") == APP_VERSION, "update.current_version == %s" % APP_VERSION)
        check(u.get("auto_update") is False, "update.auto_update false (config)")
        check(u.get("has_update") is False, "initial has_update false")
        check(u.get("repo") == "xandy0209/FnCloudBackup", "update.repo")

        # --- A. 无更新 ---
        print("[A] 无新版本")
        set_release("v" + APP_VERSION)
        r = api("/api/update/check", {})
        check(r.get("ok") is True, "check endpoint ok")
        u = r["update"]
        check(u.get("latest_version") == APP_VERSION, "latest_version == current")
        check(u.get("has_update") is False, "has_update false when latest == current")
        check(u.get("last_result") == "当前已是最新版本", "last_result 当前已是最新版本")
        check(u.get("error") == "", "no error")
        check(u.get("last_check", 0) > 0, "last_check recorded")
        ustate = json.load(open(os.path.join(data, "update-state.json"), encoding="utf-8"))
        check(ustate["meta"]["latest_version"] == APP_VERSION, "meta persisted latest_version")

        # --- B. 发现有更新 ---
        print("[B] 发现新版本")
        name, payload, digest = set_release("v" + NEXT_VERSION)
        r = api("/api/update/check", {})
        u = r["update"]
        check(u.get("latest_version") == NEXT_VERSION, "latest_version %s" % NEXT_VERSION)
        check(u.get("has_update") is True, "has_update true")
        check(u.get("last_result") == "发现新版本 v" + NEXT_VERSION, "last_result 发现新版本")
        check(u.get("asset_name") == name, "asset_name matches release asset")
        check(int(u.get("asset_size")) == len(payload), "asset_size matches")
        check(("releases/tag/v%s" % NEXT_VERSION) in (u.get("release_url") or ""), "release_url")
        check("自动更新" in (u.get("notes") or ""), "release notes present")

        # --- B2. 打开软件触发检测（auto=true）但 auto_update 关闭：只检测不安装 ---
        print("[B2] 关闭自动更新时 auto 检测不安装")
        center_reset("ok")
        r = api("/api/update/check", {"auto": True})
        check(r.get("ok") is True and (r.get("update") or {}).get("has_update") is True,
              "auto check found update")
        time.sleep(1.0)
        check(center_requests() == [], "auto check does not install when auto_update is false")
        check(not (api("/api/status")["update"].get("installing")), "not installing when auto_update false")

        # --- C. 安装时 sha256 校验失败 ---
        print("[C] 校验失败被拦截")
        center_reset("ok")
        set_release("v" + NEXT_VERSION, sha_mode="bad")
        api("/api/update/check", {})
        r = api("/api/update/install", {})
        check(r.get("ok") is True, "install request accepted")
        u = wait_update_idle_error(desc="sha mismatch error")
        check("校验失败" in u.get("error", ""), "sha mismatch error reported: %s" % u.get("error"))
        check(u.get("last_result") == "更新失败", "last_result 更新失败")
        check(center_requests() == [], "app center not contacted on bad sha")
        check(not os.path.exists(os.path.join(data, "update-pending.json")), "no pending marker on bad sha")
        leftovers = [f for f in os.listdir(up_dir) if f.endswith(".fpk") or f.endswith(".part")] \
            if os.path.isdir(up_dir) else []
        check(leftovers == [], "no leftover fpk/part after failed download")
        ustate = json.load(open(os.path.join(data, "update-state.json"), encoding="utf-8"))
        check(ustate.get("last_install") is None or ustate["last_install"].get("result") != "success",
              "no success recorded on bad sha")

        # --- D. 检查异常场景 ---
        print("[D] 异常场景")
        set_release("v" + NEXT_VERSION, mode="nofpk")
        u = api("/api/update/check", {})["update"]
        check("未提供 .fpk" in u.get("error", ""), "missing fpk error: %s" % u.get("error"))
        check(u.get("last_result") == "检查更新失败", "last_result 检查更新失败")
        set_release("v" + NEXT_VERSION, mode="notfound")
        u = api("/api/update/check", {})["update"]
        check("404" in u.get("error", ""), "404 friendly error: %s" % u.get("error"))
        check(u.get("has_update") is False, "has_update false after failed check")

        # --- E. 应用中心升级各环节失败 ---
        expect_install_error("E1", "v" + NEXT_VERSION, "dl_bad_status", "解析安装包失败",
                             "解包状态异常", data, up_dir)
        expect_install_error("E2", "v" + NEXT_VERSION, "dl_not_installed", "未识别安装包",
                             "解包结果未识别安装包", data, up_dir)
        expect_install_error("E3", "v" + NEXT_VERSION, "dl_version_mismatch", "版本不一致",
                             "解包版本与目标不一致", data, up_dir)
        expect_install_error("E4", "v" + NEXT_VERSION, "dl_timeout", "解析安装包超时",
                             "解包轮询超时", data, up_dir)
        expect_install_error("E5", "v" + NEXT_VERSION, "info_fail", "校验升级失败",
                             "update/info 返回错误", data, up_dir)
        expect_install_error("E6", "v" + NEXT_VERSION, "info_constraint", "系统版本不满足",
                             "update/info 约束不匹配", data, up_dir)
        expect_install_error("E7", "v" + NEXT_VERSION, "task_fail", ["启动升级失败", "10236"],
                             "update/task 返回 10236", data, up_dir)
        expect_install_error("E8", "v" + NEXT_VERSION, "task_fail_10900", ["启动升级失败", "10900"],
                             "update/task 返回 10900 带消息", data, up_dir)

        # --- F. 手动安装成功（RPC 流程走通，进程仍存活等待重启）---
        print("[F] 手动安装（应用中心 RPC 升级）")
        center_reset("ok")
        name2, payload2, digest2 = set_release("v" + NEXT_VERSION)
        api("/api/update/check", {})
        r = api("/api/update/install", {})
        check(r.get("ok") is True, "install request accepted")
        u = wait_for(lambda: (lambda x: x if (not x.get("installing") and "等待应用重启" in (x.get("last_result") or "")) else None)(
            api("/api/status")["update"]), timeout=20, desc="update task submitted")
        check(u.get("error") == "", "no error after update task submitted")
        reqs = center_requests()
        paths = [x["path"] for x in reqs]
        check(paths[0] == "/rpc/v1/download/task", "first RPC is download/task: %s" % paths[:2])
        check(paths.count("/rpc/v1/download/status") == 2, "download/status polled twice: %s" % paths)
        check("/rpc/v1/update/info" in paths, "update/info called")
        check(paths[-1] == "/rpc/v1/update/task", "last RPC is update/task: %s" % paths[-1])

        dl_p = reqs[0]["payload"]
        check(dl_p.get("packageSourceType") == "file" and dl_p.get("url") == ""
              and dl_p.get("path", "").endswith("FnCloudBackup-%s.fpk" % NEXT_VERSION),
              "download/task payload: %s" % dl_p)
        with CENTER_LOCK:
            got_sha = CENTER["fpk_sha"]
        check(got_sha == digest2, "app center received fpk matching release sha256")
        for rq in reqs:
            if rq["path"] == "/rpc/v1/download/status":
                check(rq["payload"].get("downloadTaskId") == CENTER_DL_ID, "download/status task id")
        info_p = [x for x in reqs if x["path"] == "/rpc/v1/update/info"][0]["payload"]
        check(info_p.get("updateVersion") == NEXT_VERSION and info_p.get("appName") == "FnCloudBackup"
              and info_p.get("packageType") == "path", "update/info payload: %s" % info_p)
        task_p = reqs[-1]["payload"]
        sysp = task_p.get("systemParameters") or {}
        check(task_p.get("appName") == "FnCloudBackup" and task_p.get("packageType") == "path"
              and task_p.get("updateVersion") == NEXT_VERSION, "update/task top-level fields")
        check(task_p.get("customParameters") == [], "update/task customParameters []")
        check(sysp.get("agreedToProtocol") is True and sysp.get("immediateStart") is True,
              "systemParameters agreedToProtocol/immediateStart")
        check(sysp.get("signatureConfirmation") == CENTER_FP, "systemParameters signatureConfirmation fingerprint")
        check(sysp.get("installVolumeID") == 0 and sysp.get("dataVolumeId") == 0,
              "systemParameters installVolumeID/dataVolumeId == 0 (root volume)")
        check(sysp.get("apiScope") == {}, "systemParameters apiScope {}")

        pend = json.load(open(os.path.join(data, "update-pending.json"), encoding="utf-8"))
        check(pend.get("from") == APP_VERSION and pend.get("to") == NEXT_VERSION,
              "pending marker %s -> %s" % (APP_VERSION, NEXT_VERSION))
        check(pend.get("manual") is True, "pending marker manual=True")
        check(not os.path.exists(os.path.join(up_dir, "FnCloudBackup-%s.fpk" % NEXT_VERSION)),
              "fpk cleaned after update task submitted")
        log_path = os.path.join(up_dir, "install.log")
        check(os.path.isfile(log_path), "install.log written")
        log_txt = open(log_path, encoding="utf-8", errors="replace").read()
        check("download/task id=" in log_txt and "download/status done" in log_txt,
              "install.log contains download steps")
        check(("update/task id=" + CENTER_TASK_ID) in log_txt, "install.log contains update task id")
        check("update/info ok" in log_txt, "install.log contains update/info result")

    finally:
        stop_backend(proc)

    # --- G. 重启为 1.2.2：确认上次安装成功，且无新版本 ---
    print("[G] 模拟升级后启动（确认成功）")
    new_server = os.path.join(tmp, "pb_server_next.py")
    code = open(SERVER, encoding="utf-8").read()
    old_line = 'APP_VERSION = "%s"' % APP_VERSION
    new_line = 'APP_VERSION = "%s"' % NEXT_VERSION
    assert old_line in code
    open(new_server, "w", encoding="utf-8").write(code.replace(old_line, new_line, 1))
    env2 = dict(base_env)
    proc2 = start_backend(new_server, data, PORT, env2)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="new backend up")
        st = api("/api/status")
        check(st.get("version") == NEXT_VERSION, "new backend version %s" % NEXT_VERSION)
        u = st["update"]
        check(u.get("current_version") == NEXT_VERSION, "update.current_version %s" % NEXT_VERSION)
        last = u.get("last_install") or {}
        check(last.get("result") == "success", "pending marker resolved as success")
        check(last.get("from") == APP_VERSION and last.get("to") == NEXT_VERSION,
              "last_install from/to correct")
        check(u.get("history") and u["history"][0]["result"] == "success", "history head success")
        check(not os.path.exists(os.path.join(data, "update-pending.json")), "pending marker consumed")
        check(u.get("has_update") is False, "has_update false after upgrade to latest")
        set_release("v" + NEXT_VERSION)
        u = api("/api/update/check", {})["update"]
        check(u.get("has_update") is False and u.get("last_result") == "当前已是最新版本",
              "check after upgrade: already latest")
    finally:
        stop_backend(proc2)

    # --- H. 自动更新（打开软件时前端调用 /api/update/check {auto:true} 触发检测与安装）---
    print("[H] 打开软件检测触发自动更新")
    cfg_path = os.path.join(data, "app-config.json")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    cfg["auto_update"] = True
    json.dump(cfg, open(cfg_path, "w", encoding="utf-8"))
    center_reset("ok")
    set_release("v" + AUTO_VERSION)
    us_path = os.path.join(data, "update-state.json")
    us = json.load(open(us_path, encoding="utf-8"))
    us.setdefault("meta", {})["last_check"] = 0
    json.dump(us, open(us_path, "w", encoding="utf-8"))
    env3 = dict(base_env)
    proc3 = start_backend(new_server, data, PORT, env3)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="auto backend up")
        u = api("/api/status")["update"]
        check(u.get("auto_update") is True, "update.auto_update true")
        # 启动后不会后台自动检查（无 6 小时轮询）
        time.sleep(1.2)
        check(center_requests() == [], "no background update check after startup")
        r = api("/api/update/check", {"auto": True})
        check(r.get("ok") is True and (r.get("update") or {}).get("has_update") is True,
              "open-time auto check found v" + AUTO_VERSION)
        wait_for(lambda: any(x["path"] == "/rpc/v1/update/task" for x in center_requests()),
                 timeout=25, desc="auto update task submitted")
        wait_for(lambda: (lambda x: x if (not x.get("installing") and "等待应用重启" in (x.get("last_result") or "")) else None)(
            api("/api/status")["update"]), timeout=20, desc="auto install finished")
        u = api("/api/status")["update"]
        check(u.get("latest_version") == AUTO_VERSION, "auto check found v" + AUTO_VERSION)
        check(u.get("error") == "", "auto install no error")
        pend = json.load(open(os.path.join(data, "update-pending.json"), encoding="utf-8"))
        check(pend.get("to") == AUTO_VERSION and pend.get("manual") is False,
              "auto install pending marker %s -> %s manual=False" % (NEXT_VERSION, AUTO_VERSION))
        with CENTER_LOCK:
            got_auto_sha = CENTER["fpk_sha"]
        check(got_auto_sha == hashlib.sha256(STATE["payload"]).hexdigest(),
              "auto-installed fpk sha256 matches")
        task_reqs = [x for x in center_requests() if x["path"] == "/rpc/v1/update/task"]
        check(task_reqs and task_reqs[-1]["payload"].get("updateVersion") == AUTO_VERSION,
              "auto update/task updateVersion %s" % AUTO_VERSION)
        check((api("/api/status")["update"].get("last_install") or {}).get("to") == NEXT_VERSION,
              "last_install in state remains previous confirmed install until restart")
    finally:
        stop_backend(proc3)

    # --- I. 找不到应用中心 socket ---
    print("[I] 应用中心服务不可用")
    data2 = os.path.join(tmp, "data2")
    os.makedirs(data2, exist_ok=True)
    with open(os.path.join(data2, "app-config.json"), "w", encoding="utf-8") as f:
        json.dump({
            "schedule_enabled": False, "schedule_time": "03:00", "transfers": 3,
            "notify_webhook": "", "notify_success": False, "auto_update": False,
            "source": "/tmp/none", "remote": "openlist:/189/mynas", "rclone_conf": "rclone.conf",
            "mappings": [{"id": "default", "local": "/tmp/none", "remote": "openlist:/189/mynas", "enabled": True}],
        }, f)
    env4 = dict(base_env)
    env4["PB_APPCENTER_SOCK"] = os.path.join(tmp, "no-such-center.sock")
    set_release("v" + NEXT_VERSION)
    proc4 = start_backend(SERVER, data2, PORT, env4)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="backend up (no sock)")
        api("/api/update/check", {})
        r = api("/api/update/install", {})
        check(r.get("ok") is True, "install request accepted")
        u = wait_update_idle_error(desc="missing app center socket")
        check("未找到 fnOS 应用中心服务" in (u.get("error") or ""),
              "missing socket friendly error: %s" % u.get("error"))
        check(not os.path.exists(os.path.join(data2, "update-pending.json")),
              "no pending marker when app center missing")
    finally:
        stop_backend(proc4)

    center.shutdown()
    center.server_close()
    srv.shutdown()
    srv.server_close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("UPDATE TESTS PASSED")


if __name__ == "__main__":
    main()
