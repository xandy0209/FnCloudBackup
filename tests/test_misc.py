#!/usr/bin/env python3
"""补充测试：定时触发、暂停态重启保持、后端被 SIGTERM 时优雅中止。"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "src", "backend", "pb_server.py")
MOCK = os.path.join(HERE, "mock_rclone.py")
PANEL = os.path.join(ROOT, "src", "backend", "panel.html")
PORT = 18880
BASE = "http://127.0.0.1:%d" % PORT


def api(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def wait_for(fn, timeout=30, interval=0.3, desc=""):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            v = fn()
        except Exception:
            v = None
        if v:
            return v
        time.sleep(interval)
    raise AssertionError("timeout: " + desc)


def check(c, m):
    if not c:
        raise AssertionError(m)
    print("  PASS:", m)


def start_backend(data, env):
    return subprocess.Popen([sys.executable, SERVER, "--data-dir", data, "--port", str(PORT),
                             "--rc-port", str(PORT + 1), "--panel", PANEL],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    tmp = tempfile.mkdtemp(prefix="pb-misc-")
    src = os.path.join(tmp, "照片")
    data = os.path.join(tmp, "data")
    os.makedirs(src, exist_ok=True)
    os.makedirs(data, exist_ok=True)
    for i in range(6):
        open(os.path.join(src, "f%d.jpg" % i), "wb").write(os.urandom(200 * 1024))
    shutil.copy(MOCK, os.path.join(data, "rclone")); os.chmod(os.path.join(data, "rclone"), 0o755)
    open(os.path.join(data, "rclone.conf"), "w").write("[openlist]\ntype = webdav\n")
    now = time.localtime()
    open(os.path.join(data, "app-config.json"), "w", encoding="utf-8").write(json.dumps({
        "source": src, "remote": "openlist:/189/mynas", "rclone_conf": "rclone.conf",
        "schedule_enabled": True, "schedule_time": "00:01", "transfers": 2, "checkers": 8,
        "notify_webhook": "", "notify_success": False, "legacy_container": "",
    }))
    env = dict(os.environ)
    env["MOCK_REMOTE_DIR"] = os.path.join(tmp, "remote")
    env["MOCK_FILE_SPEED"] = "100000"
    env["PB_UPDATE_FIRST_DELAY"] = "3600"
    proc = start_backend(data, env)
    try:
        wait_for(lambda: api("/api/ping"), 10, desc="ping")
        # 1) 定时触发（00:01 已过、last_auto_date 为空）→ 10s 内自动 running
        s = wait_for(lambda: (lambda x: x if x["state"] == "running" else None)(api("/api/status")),
                     15, desc="schedule auto start")
        check(s["job"]["trigger"] == "schedule", "定时任务自动触发（trigger=schedule）")
        wait_for(lambda: (lambda x: x if x["state"] == "running" and x["job"]["done_files"] >= 1 else None)(api("/api/status")), 15, desc="running")

        # 2) 暂停并重启后端：应保持 paused
        r = api("/api/pause", {})
        check(r["state"] == "paused", "暂停成功")
        proc.terminate(); proc.wait(timeout=10)
        proc = start_backend(data, env)
        wait_for(lambda: api("/api/ping"), 10, desc="ping2")
        s = api("/api/status")
        check(s["state"] == "paused", "重启后仍为 paused")
        # 暂停态下定时不自动启动
        time.sleep(11)
        s = api("/api/status")
        check(s["state"] == "paused", "暂停态下不自动触发定时")
        # 3) 停止退出暂停 → idle；之后 scheduler 因 last_auto_date==今天 不再触发
        r = api("/api/stop", {})
        check(r["state"] == "idle", "停止后 idle")
        time.sleep(11)
        s = api("/api/status")
        check(s["state"] == "idle", "今日已跑过定时任务，不重复触发")

        # 4) 运行中 SIGTERM 后端 → 应优雅中止 rclone 并标记 interrupted，且 last_auto_date 清空
        r = api("/api/start", {})
        wait_for(lambda: (lambda x: x if x["state"] == "running" and len(x["job"]["transferring"]) > 0 else None)(api("/api/status")), 15, desc="manual running")
        proc.terminate(); proc.wait(timeout=25)
        proc = start_backend(data, env)
        wait_for(lambda: api("/api/ping"), 10, desc="ping3")
        s = api("/api/status")
        last_runs = s["runs"]
        check(any(r["status"] == "interrupted" for r in last_runs), "被 SIGTERM 中断的任务标记 interrupted")
        check(s["schedule"]["last_auto_date"] == "", "中断后清空 last_auto_date（可自动补跑）")
        print("\nMISC TESTS PASSED")
    finally:
        try:
            proc.send_signal(signal.SIGTERM); proc.wait(timeout=20)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
