#!/usr/bin/env python3
"""本机可视化检查：起 mock 后端 → 跑任务 → 无头 Chrome 截图面板。

用法: python3 tests/visual_demo.py [running|paused|idle] [out.png]
"""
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
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PORT = 18870
BASE = "http://127.0.0.1:%d" % PORT


def api(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "running"
    out = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "shot.png")
    tmp = tempfile.mkdtemp(prefix="pb-vis-")
    src = os.path.join(tmp, "照片")
    remote = os.path.join(tmp, "remote")
    data = os.path.join(tmp, "data")
    os.makedirs(os.path.join(src, "2024", "旅行"), exist_ok=True)
    os.makedirs(os.path.join(src, "手机备份"), exist_ok=True)
    os.makedirs(data, exist_ok=True)
    for i in range(8):
        open(os.path.join(src, "2024", "旅行", "IMG_2038%02d.JPG" % i), "wb").write(os.urandom(900 * 1024))
    for i in range(8):
        open(os.path.join(src, "手机备份", "VID_2024%02d.mp4" % i), "wb").write(os.urandom(620 * 1024))
    shutil.copy(MOCK, os.path.join(data, "rclone")); os.chmod(os.path.join(data, "rclone"), 0o755)
    open(os.path.join(data, "rclone.conf"), "w").write("[openlist]\ntype = webdav\n")
    open(os.path.join(data, "app-config.json"), "w", encoding="utf-8").write(json.dumps({
        "source": src,
        "remote": "openlist:/189/mynas",
        "rclone_conf": "rclone.conf",
        "schedule_enabled": True,
        "schedule_time": "03:00",
        "transfers": 3,
        "checkers": 8,
        "notify_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo-key-abcdef",
        "notify_success": False,
        "legacy_container": "",
    }))
    env = dict(os.environ)
    env["MOCK_REMOTE_DIR"] = remote
    env["MOCK_FILE_SPEED"] = "120000"
    proc = subprocess.Popen([sys.executable, SERVER, "--data-dir", data, "--port", str(PORT),
                             "--rc-port", str(PORT + 1), "--panel", PANEL], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            try:
                api("/api/ping"); break
            except Exception:
                time.sleep(0.25)
        for _ in range(40):
            if api("/api/status")["local"]["files"] == 16: break
            time.sleep(0.25)
        if mode in ("running", "paused"):
            api("/api/start", {})
            time.sleep(16 if mode == "running" else 9)
            if mode == "paused":
                api("/api/pause", {})
                time.sleep(1)
        elif mode == "idle":
            api("/api/start", {})
            for _ in range(200):
                s = api("/api/status")
                if s["state"] == "idle" and s["job"] is None: break
                time.sleep(0.5)
        time.sleep(2.5)
        # Playwright 截图（顺带收集 console 错误）
        from playwright.sync_api import sync_playwright
        errs = []
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 1000}, device_scale_factor=1)
            pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(BASE + "/", wait_until="networkidle")
            pg.wait_for_timeout(2500)
            # 若面板高度超出视口，按内容高度截图
            h = pg.evaluate("Math.max(document.documentElement.scrollHeight, 900)")
            pg.set_viewport_size({"width": 1280, "height": min(2400, int(h))})
            pg.wait_for_timeout(600)
            pg.screenshot(path=out, full_page=True)
            b.close()
        print("SHOT", out, os.path.getsize(out), "console_errors=", errs)
        # 顺便打印当前状态摘要
        s = api("/api/status")
        if s.get("job"):
            j = s["job"]
            print("STATE running pct=%.1f done=%d/%d rem=%dfiles/%dB speed=%.0f eta=%s"
                  % (j["percent"], j["done_files"], j["initial_files"], j["remaining_files"],
                     j["remaining_bytes"], j["rt_speed"], j["eta"]))
        print("STATE", s["state"], "pending", s["pending"])
    finally:
        try:
            proc.send_signal(signal.SIGTERM); proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
