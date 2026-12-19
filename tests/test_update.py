#!/usr/bin/env python3
"""自动更新（GitHub Release mock + 假 appcenter-cli）端到端测试。

用法: python3 tests/test_update.py
"""
import hashlib
import json
import os
import shutil
import signal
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

STATE = {
    "mode": "ok",          # ok | notfound | nofpk
    "tag": "v1.2.0",
    "fpk_name": "fnphoto-backup-1.2.0.fpk",
    "payload": b"",
    "sha_text": "",
    "api_hit": 0,
    "fpk_hit": 0,
    "sha_hit": 0,
}
STATE_LOCK = threading.Lock()


def set_release(tag, mode="ok", sha_mode="good"):
    payload = os.urandom(200 * 1024)
    name = "fnphoto-backup-%s.fpk" % tag.lstrip("vV")
    digest = hashlib.sha256(payload).hexdigest()
    if sha_mode == "bad":
        digest = "0" * 64
    sha_text = "%s  %s\n" % (digest, name)
    with STATE_LOCK:
        STATE.update({"mode": mode, "tag": tag, "fpk_name": name, "payload": payload,
                      "sha_text": sha_text})
    return name, payload, hashlib.sha256(payload).hexdigest()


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
                "html_url": "https://github.com/xandy0209/CloudBackup/releases/tag/" + st["tag"],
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


FAKE_CLI = r'''#!/usr/bin/env python3
import hashlib, os, sys
calls = os.environ["FAKE_CLI_CALLS"]
mode = "ok"
mf = os.environ.get("FAKE_CLI_MODE_FILE") or ""
if mf and os.path.isfile(mf):
    mode = open(mf).read().strip() or "ok"
try:
    with open(calls, "a", encoding="utf-8") as f:
        f.write(" ".join(sys.argv[1:]) + "\n")
except OSError:
    pass
if mode == "fail":
    sys.stderr.write("fake appcenter install-fpk failed: simulated error\n")
    sys.exit(4)
fpk = sys.argv[-1]
try:
    with open(fpk, "rb") as f:
        d = hashlib.sha256(f.read()).hexdigest()
    with open(calls + ".fpk", "w", encoding="utf-8") as f:
        f.write(d + "\n")
except OSError as e:
    sys.stderr.write("read fpk failed: %r\n" % (e,))
    sys.exit(5)
sys.exit(0)
'''


def read_calls(calls):
    try:
        return [x for x in open(calls, "r", encoding="utf-8").read().splitlines() if x.strip()]
    except OSError:
        return []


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
    tmp = tempfile.mkdtemp(prefix="pb-update-test-")
    data = os.path.join(tmp, "data")
    os.makedirs(data, exist_ok=True)
    calls = os.path.join(tmp, "cli-calls.txt")
    mode_file = os.path.join(tmp, "cli-mode.txt")
    fake_cli = os.path.join(tmp, "fake-appcenter-cli")
    with open(fake_cli, "w", encoding="utf-8") as f:
        f.write(FAKE_CLI)
    os.chmod(fake_cli, 0o755)

    srv = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockGH)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("[mock github] http://127.0.0.1:%d" % MOCK_PORT)

    base_env = dict(os.environ)
    base_env.pop("PB_UPDATE_REPO", None)
    base_env["PB_UPDATE_API_BASE"] = "http://127.0.0.1:%d" % MOCK_PORT
    base_env["PB_UPDATE_REPO"] = "xandy0209/CloudBackup"
    base_env["PB_APPCENTER_CLI"] = fake_cli
    base_env["FAKE_CLI_CALLS"] = calls
    base_env["FAKE_CLI_MODE_FILE"] = mode_file
    base_env["PB_UPDATE_TICK_SECS"] = "0.2"
    base_env["PB_UPDATE_CHECK_SECS"] = "60"
    base_env["PB_UPDATE_RESTART_WAIT"] = "0.5"
    base_env["NO_PROXY"] = "127.0.0.1,localhost"

    # 初始配置：关闭自动更新，关闭定时
    with open(os.path.join(data, "app-config.json"), "w", encoding="utf-8") as f:
        json.dump({
            "schedule_enabled": False, "schedule_time": "03:00", "transfers": 3,
            "notify_webhook": "", "notify_success": False, "auto_update": False,
            "source": "/tmp/none", "remote": "openlist:/189/mynas", "rclone_conf": "rclone.conf",
            "mappings": [{"id": "default", "local": "/tmp/none", "remote": "openlist:/189/mynas", "enabled": True}],
        }, f)

    env1 = dict(base_env)
    env1["PB_UPDATE_FIRST_DELAY"] = "3600"
    proc = start_backend(SERVER, data, PORT, env1)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="backend up")
        st = api("/api/status")
        check(st.get("ok") is True, "status ok")
        u = st.get("update") or {}
        check(u.get("current_version") == "1.2.0", "update.current_version == 1.2.0")
        check(u.get("auto_update") is False, "update.auto_update false (config)")
        check(u.get("has_update") is False, "initial has_update false")
        check(u.get("repo") == "xandy0209/CloudBackup", "update.repo")

        # --- A. 无更新 ---
        print("[A] 无新版本")
        set_release("v1.2.0")
        r = api("/api/update/check", {})
        check(r.get("ok") is True, "check endpoint ok")
        u = r["update"]
        check(u.get("latest_version") == "1.2.0", "latest_version 1.2.0")
        check(u.get("has_update") is False, "has_update false when latest == current")
        check(u.get("last_result") == "当前已是最新版本", "last_result 当前已是最新版本")
        check(u.get("error") == "", "no error")
        check(u.get("last_check", 0) > 0, "last_check recorded")
        ustate = json.load(open(os.path.join(data, "update-state.json"), encoding="utf-8"))
        check(ustate["meta"]["latest_version"] == "1.2.0", "meta persisted latest_version")

        # --- B. 发现有更新 ---
        print("[B] 发现新版本")
        name, payload, digest = set_release("v1.2.1")
        r = api("/api/update/check", {})
        u = r["update"]
        check(u.get("latest_version") == "1.2.1", "latest_version 1.2.1")
        check(u.get("has_update") is True, "has_update true")
        check(u.get("last_result") == "发现新版本 v1.2.1", "last_result 发现新版本")
        check(u.get("asset_name") == name, "asset_name matches release asset")
        check(int(u.get("asset_size")) == len(payload), "asset_size matches")
        check("releases/tag/v1.2.1" in (u.get("release_url") or ""), "release_url")
        check("自动更新" in (u.get("notes") or ""), "release notes present")

        # --- C. 安装时 sha256 校验失败 ---
        print("[C] 校验失败被拦截")
        set_release("v1.2.1", sha_mode="bad")
        api("/api/update/check", {})
        r = api("/api/update/install", {})
        check(r.get("ok") is True, "install request accepted")
        wait_for(lambda: (lambda u: u if (not u.get("installing") and u.get("error")) else None)(
            api("/api/status")["update"]), timeout=20, desc="sha mismatch error")
        u = api("/api/status")["update"]
        check("校验失败" in u.get("error", ""), "sha mismatch error reported: %s" % u.get("error"))
        check(u.get("last_result") == "更新失败", "last_result 更新失败")
        check(len(read_calls(calls)) == 0, "appcenter-cli not invoked on bad sha")
        check(not os.path.exists(os.path.join(data, "update-pending.json")), "no pending marker on bad sha")
        up_dir = os.path.join(data, "updates")
        leftovers = [f for f in os.listdir(up_dir) if f.endswith(".fpk") or f.endswith(".part")] if os.path.isdir(up_dir) else []
        check(leftovers == [], "no leftover fpk/part after failed download")
        ustate = json.load(open(os.path.join(data, "update-state.json"), encoding="utf-8"))
        check(ustate.get("last_install") is None or ustate["last_install"].get("result") != "success",
              "no success recorded on bad sha")

        # --- D. 检查异常场景 ---
        print("[D] 异常场景")
        set_release("v1.2.1", mode="nofpk")
        u = api("/api/update/check", {})["update"]
        check("未提供 .fpk" in u.get("error", ""), "missing fpk error: %s" % u.get("error"))
        check(u.get("last_result") == "检查更新失败", "last_result 检查更新失败")
        set_release("v1.2.1", mode="notfound")
        u = api("/api/update/check", {})["update"]
        check("404" in u.get("error", ""), "404 friendly error: %s" % u.get("error"))
        check(u.get("has_update") is False, "has_update false after failed check")

        # --- E. 安装命令失败（假 cli 返回非 0）---
        print("[E] 安装命令失败")
        open(mode_file, "w").write("fail")
        set_release("v1.2.1")
        api("/api/update/check", {})
        r = api("/api/update/install", {})
        wait_for(lambda: len(read_calls(calls)) >= 1, timeout=20, desc="fake cli failure invoked")
        wait_for(lambda: (lambda u: u if (not u.get("installing") and u.get("error")) else None)(
            api("/api/status")["update"]), timeout=20, desc="install failure reported")
        u = api("/api/status")["update"]
        check("安装命令失败" in u.get("error", "") and "退出码 4" in u.get("error", ""),
              "install failure reported with exit code: %s" % u.get("error"))
        check("simulated error" in (u.get("error") or ""), "install stderr tail included")
        check(u.get("last_result") == "更新失败", "last_result 更新失败")
        ustate = json.load(open(os.path.join(data, "update-state.json"), encoding="utf-8"))
        last = ustate.get("last_install") or {}
        check(last.get("result") == "failed" and last.get("to") == "1.2.1", "failed install recorded in state")
        check(ustate.get("history") and ustate["history"][0]["result"] == "failed", "history head failed")
        check(not os.path.exists(os.path.join(data, "update-pending.json")),
              "pending marker removed after install failure")
        os.remove(mode_file)
        # --- F. 手动安装成功（假 cli 返回 0，进程仍存活）---
        print("[F] 手动安装")
        name2, payload2, digest2 = set_release("v1.2.1")
        api("/api/update/check", {})
        r = api("/api/update/install", {})
        wait_for(lambda: len(read_calls(calls)) >= 2, timeout=20, desc="fake appcenter-cli called")
        call_lines = read_calls(calls)
        check(len(call_lines) == 2, "fake cli invoked twice in total (fail + ok)")
        last_call = call_lines[-1]
        check(last_call.startswith("install-fpk "), "install-fpk subcommand used: %s" % last_call)
        check(last_call.endswith("fnphoto-backup-1.2.1.fpk"), "fpk path passed: %s" % last_call)
        wait_for(lambda: os.path.isfile(calls + ".fpk"), timeout=10, desc="fake cli wrote fpk sha")
        got_fpk_sha = open(calls + ".fpk", encoding="utf-8").read().strip()
        check(got_fpk_sha == digest2, "downloaded fpk content sha256 verified by fake cli")
        wait_for(lambda: (lambda u: u if (not u.get("installing") and "安装命令已完成" in (u.get("last_result") or "")) else None)(
            api("/api/status")["update"]), timeout=20, desc="install command finished")
        u = api("/api/status")["update"]
        check(u.get("error") == "", "no error after install-fpk exit 0")
        pend = json.load(open(os.path.join(data, "update-pending.json"), encoding="utf-8"))
        check(pend.get("from") == "1.2.0" and pend.get("to") == "1.2.1", "pending marker 1.2.0 -> 1.2.1")
        check(pend.get("manual") is True, "pending marker manual=True")
        check(not os.path.exists(os.path.join(up_dir, "fnphoto-backup-1.2.1.fpk")),
              "fpk cleaned after install-fpk queued")
        check(os.path.isfile(os.path.join(up_dir, "install.log")), "install.log written")
        log_txt = open(os.path.join(up_dir, "install.log"), encoding="utf-8", errors="replace").read()
        check("install-fpk" in log_txt, "install.log contains install-fpk line")

    finally:
        stop_backend(proc)

    # --- G. 重启为 1.2.1：确认上次安装成功，且无新版本 ---
    print("[G] 模拟升级后启动（确认成功）")
    new_server = os.path.join(tmp, "pb_server_121.py")
    code = open(SERVER, encoding="utf-8").read()
    assert 'APP_VERSION = "1.2.0"' in code
    open(new_server, "w", encoding="utf-8").write(code.replace('APP_VERSION = "1.2.0"', 'APP_VERSION = "1.2.1"', 1))
    env2 = dict(base_env)
    env2["PB_UPDATE_FIRST_DELAY"] = "3600"
    proc2 = start_backend(new_server, data, PORT, env2)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="new backend up")
        st = api("/api/status")
        check(st.get("version") == "1.2.1", "new backend version 1.2.1")
        u = st["update"]
        check(u.get("current_version") == "1.2.1", "update.current_version 1.2.1")
        last = u.get("last_install") or {}
        check(last.get("result") == "success", "pending marker resolved as success")
        check(last.get("from") == "1.2.0" and last.get("to") == "1.2.1", "last_install from/to correct")
        check(u.get("history") and u["history"][0]["result"] == "success", "history head success")
        check(not os.path.exists(os.path.join(data, "update-pending.json")), "pending marker consumed")
        # meta 中 latest=1.2.1 == current → 不应再提示有更新
        check(u.get("has_update") is False, "has_update false after upgrade to latest")
        set_release("v1.2.1")
        u = api("/api/update/check", {})["update"]
        check(u.get("has_update") is False and u.get("last_result") == "当前已是最新版本",
              "check after upgrade: already latest")
    finally:
        stop_backend(proc2)

    # --- H. 自动更新（auto_update=true，启动延时 1s 自动检查并安装）---
    print("[H] 自动更新")
    cfg_path = os.path.join(data, "app-config.json")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    cfg["auto_update"] = True
    json.dump(cfg, open(cfg_path, "w", encoding="utf-8"))
    set_release("v1.2.2")
    # 模拟距上次检查已超过检查间隔（否则启动后会沿用持久化的 last_check 不立即重查）
    us_path = os.path.join(data, "update-state.json")
    us = json.load(open(us_path, encoding="utf-8"))
    us.setdefault("meta", {})["last_check"] = 0
    json.dump(us, open(us_path, "w", encoding="utf-8"))
    env3 = dict(base_env)
    env3["PB_UPDATE_FIRST_DELAY"] = "1"
    before_calls = len(read_calls(calls))
    proc3 = start_backend(new_server, data, PORT, env3)
    try:
        wait_for(lambda: api("/api/ping").get("ok"), desc="auto backend up")
        u = api("/api/status")["update"]
        check(u.get("auto_update") is True, "update.auto_update true")
        wait_for(lambda: len(read_calls(calls)) > before_calls, timeout=25, desc="auto install invoked")
        wait_for(lambda: (lambda u: u if (not u.get("installing") and "安装命令已完成" in (u.get("last_result") or "")) else None)(
            api("/api/status")["update"]), timeout=20, desc="auto install finished")
        u = api("/api/status")["update"]
        check(u.get("latest_version") == "1.2.2", "auto check found v1.2.2")
        check(u.get("error") == "", "auto install no error")
        pend = json.load(open(os.path.join(data, "update-pending.json"), encoding="utf-8"))
        check(pend.get("to") == "1.2.2" and pend.get("manual") is False,
              "auto install pending marker 1.2.1 -> 1.2.2 manual=False")
        check(open(calls + ".fpk", encoding="utf-8").read().strip() == hashlib.sha256(
            STATE["payload"]).hexdigest(), "auto-installed fpk sha256 matches")
        check((api("/api/status")["update"].get("last_install") or {}).get("to") == "1.2.1",
              "last_install in state remains previous confirmed install until restart")
    finally:
        stop_backend(proc3)

    srv.shutdown()
    srv.server_close()
    shutil.rmtree(tmp, ignore_errors=True)
    print("UPDATE TESTS PASSED")


if __name__ == "__main__":
    main()
