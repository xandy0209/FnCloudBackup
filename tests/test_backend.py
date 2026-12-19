#!/usr/bin/env python3
"""pb_server.py 本机端到端测试（mock rclone）。

用法: python3 tests/test_backend.py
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
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "src", "backend", "pb_server.py")
MOCK = os.path.join(HERE, "mock_rclone.py")
PANEL = os.path.join(ROOT, "src", "backend", "panel.html")
PORT = 18865
RC_PORT = 18866
BASE = "http://127.0.0.1:%d" % PORT


def http(path, body=None, method=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method or ("GET" if body is None else "POST"))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "error": body, "http_status": e.code}


def wait_for(fn, timeout=30, interval=0.3, desc="condition"):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError("timeout waiting for %s (last=%r)" % (desc, last))


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  PASS:", msg)


def main():
    tmp = tempfile.mkdtemp(prefix="pb-test-")
    src = os.path.join(tmp, "照片")
    remote = os.path.join(tmp, "remote")
    data = os.path.join(tmp, "data")
    os.makedirs(os.path.join(src, "2024", "旅行"), exist_ok=True)
    os.makedirs(os.path.join(src, "手机备份"), exist_ok=True)
    os.makedirs(data, exist_ok=True)
    # 源文件：~16 个，小文件 20KB，大文件 300KB（mock 速度 300KB/s → 1s/个）
    total_size = 0
    files = []
    for i in range(8):
        p = os.path.join(src, "2024", "旅行", "IMG_%03d.JPG" % i)
        open(p, "wb").write(os.urandom(300 * 1024))
        files.append(p)
        total_size += 300 * 1024
    for i in range(8):
        p = os.path.join(src, "手机备份", "小视频_%d.mp4" % i)
        open(p, "wb").write(os.urandom(120 * 1024))
        files.append(p)
        total_size += 120 * 1024
    # 准备 data dir：mock rclone 作为 rclone 二进制 + 假 rclone.conf
    shutil.copy(MOCK, os.path.join(data, "rclone"))
    os.chmod(os.path.join(data, "rclone"), 0o755)
    open(os.path.join(data, "rclone.conf"), "w").write("[openlist]\ntype = webdav\n")
    # 测试配置（源目录指向临时目录；关闭定时、避免误触发通知）
    open(os.path.join(data, "app-config.json"), "w", encoding="utf-8").write(json.dumps({
        "source": src, "remote": "openlist:/189/mynas", "rclone_conf": "rclone.conf",
        "schedule_enabled": False, "schedule_time": "03:00", "transfers": 4, "checkers": 8,
        "notify_webhook": "", "notify_success": False, "legacy_container": "rclone-photo-backup",
    }))

    env = dict(os.environ)
    env["MOCK_REMOTE_DIR"] = remote
    env["MOCK_FILE_SPEED"] = "60000"
    env["PB_UPDATE_FIRST_DELAY"] = "3600"
    proc = subprocess.Popen(
        [sys.executable, SERVER, "--data-dir", data, "--port", str(PORT),
         "--rc-port", str(RC_PORT), "--panel", PANEL],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    try:
        # 1. 等 ping
        wait_for(lambda: _try(lambda: http("/api/ping")), 10, desc="ping")
        print("1) ping ok")

        # 2. 初始状态：扫描完成、待传 = 全部文件
        st = wait_for(lambda: (lambda s: s if s["local"]["files"] == 16 else None)(http("/api/status")),
                      15, desc="initial scan")
        check(st["state"] == "idle", "初始状态 idle")
        check(st["local"]["files"] == 16 and st["local"]["bytes"] == total_size, "本地扫描 16 个文件 / 大小正确")
        check(st["pending"]["files"] == 16 and st["pending"]["bytes"] == total_size, "待传统计 = 全部 16 个")
        check(st["config"]["transfers"] == 4, "配置加载（transfers=%s）" % st["config"]["transfers"])
        check("notify_webhook" not in st["config"], "webhook 不明文返回")
        check(st["config"]["notify_webhook_set"] is False, "初始 webhook 未设置")

        # 3. 手动启动
        r = http("/api/start", {})
        check(r.get("ok") is True and r.get("run_id") == 1, "启动任务成功 run_id=1")
        st = wait_for(lambda: (lambda s: s if s["state"] == "running" and s["job"] and s["job"]["remaining_files"] < 16 else None)(http("/api/status")),
                      15, desc="progress started")
        job = st["job"]
        check(job["initial_files"] == 16 and job["done_files"] >= 1, "任务开始推进（done=%d）" % job["done_files"])
        check(job["remaining_files"] == 16 - job["done_files"], "剩余文件数 = 初始 - 已完成")
        check(job["percent"] > 0, "百分比 > 0 (%.1f%%)" % job["percent"])
        check(len(job["transferring"]) >= 1, "有正在传输的文件（%d 个）" % len(job["transferring"]))
        check(job["rt_speed"] > 0, "实时速率 > 0 (%s B/s)" % job["rt_speed"])
        tf = job["transferring"][0]
        check("name" in tf and "percentage" in tf and "size" in tf, "传输文件字段齐全")

        # 4. 趋势采样
        time.sleep(3)
        tr = http("/api/trend?minutes=30")
        check(tr["ok"] and len(tr["points"]) >= 2, "趋势采样点 >= 2 (%d)" % len(tr["points"]))
        check(tr["points"][-1][1] > 0, "趋势点速度 > 0")

        # 5. 暂停
        r = http("/api/pause", {})
        check(r.get("ok") is True and r.get("state") == "paused", "暂停后 state=paused")
        st = http("/api/status")
        check(st["state"] == "paused" and st["job"] is None, "暂停后 job 清空")
        paused_done = st["pending"]["files"]
        check(0 < paused_done < 16, "暂停时剩余 %d 个（部分已完成）" % paused_done)
        check(st["pending"]["bytes"] > 0, "暂停时剩余大小 > 0")
        time.sleep(1.2)
        st2 = http("/api/status")
        check(st2["pending"]["files"] == paused_done, "暂停后剩余数量稳定")
        check(st2["schedule"]["enabled"] is not None, "schedule 字段存在")

        # 6. 暂停状态下 scheduler 不应触发：设 schedule_time 为过去，确认仍 paused
        # 7. 继续（start from paused）
        r = http("/api/start", {})
        check(r.get("ok") is True and r.get("run_id") == 2, "从暂停继续 run_id=2")
        st = wait_for(lambda: (lambda s: s if s["state"] == "running" else None)(http("/api/status")), 10, desc="resumed")
        check(st["job"]["initial_files"] == paused_done, "续传初始待传 = 暂停时剩余 %d" % paused_done)

        # 8. 等完成
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"] and s["last_run"]["status"] == "done" else None)(http("/api/status")),
                      40, desc="done")
        lr = st["last_run"]
        check(lr["status"] == "done" and lr["id"] == 2, "第 2 次任务成功")
        check(st["pending"]["files"] == 0 and st["pending"]["bytes"] == 0, "完成后待传 = 0")
        # 远程文件齐全
        cnt = 0
        for dp, dn, fns in os.walk(remote):
            cnt += len(fns)
        check(cnt == 16, "远端 16 个文件齐全（%d）" % cnt)

        # 9. 增量：新增 1 个文件 → 待传 1
        newp = os.path.join(src, "2024", "新增照片.jpg")
        open(newp, "wb").write(os.urandom(300 * 1024))
        st = http("/api/status")
        # 需要等扫描缓存/扫描；调 /api/scan
        r = http("/api/scan", {})
        check(r.get("ok") and r["local"]["files"] == 17, "重新扫描后 17 个文件")
        st = http("/api/status")
        check(st["pending"]["files"] == 1 and st["pending"]["bytes"] == 300 * 1024, "增量待传 = 1 个 300KiB")
        check(st["runs"] and st["runs"][0]["status"] == "done", "记录列表有历史")

        # 10. 启动后中途停止
        r = http("/api/start", {})
        check(r.get("ok") is True, "启动增量任务")
        wait_for(lambda: (lambda s: s if s["state"] == "running" and s["job"] and len(s["job"]["transferring"]) > 0 else None)(http("/api/status")), 10, desc="running new")
        r = http("/api/stop", {})
        check(r.get("ok") is True and r.get("state") == "idle", "停止后 state=idle")
        st = http("/api/status")
        check(st["last_run"]["status"] == "stopped", "记录状态 stopped")
        check(st["state"] == "idle", "停止后不处于 paused")

        # 11. 中途失败：只保留一个会失败的文件
        os.remove(newp)
        bad = os.path.join(src, "2024", "FAIL_me.jpg")
        open(bad, "wb").write(os.urandom(50000))
        http("/api/scan", {})
        # 重启后端带 MOCK_FAIL_MATCH
        proc.terminate(); proc.wait(timeout=10)
        env["MOCK_FAIL_MATCH"] = "FAIL_me"
        proc = subprocess.Popen([sys.executable, SERVER, "--data-dir", data, "--port", str(PORT),
                                 "--rc-port", str(RC_PORT), "--panel", PANEL],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        wait_for(lambda: _try(lambda: http("/api/ping")), 10, desc="restart ping")
        wait_for(lambda: (lambda s: s if s["local"]["files"] == 17 else None)(http("/api/status")), 10, desc="rescan after restart")
        r = http("/api/start", {})
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"]["status"] == "failed" else None)(http("/api/status")),
                      20, desc="failed")
        check("error" in st["last_run"] and st["last_run"]["status"] == "failed", "失败任务记录 failed")
        os.remove(bad)
        http("/api/scan", {})

        # 12. 设置接口
        r = http("/api/settings", {"schedule_enabled": False, "schedule_time": "04:30",
                                   "transfers": 5, "notify_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-key-123456"})
        check(r.get("ok") and r["config"]["schedule_time"] == "04:30" and r["config"]["transfers"] == 5, "设置保存成功")
        check(r["config"]["notify_webhook_set"] is True and r["config"]["notify_webhook_masked"].endswith("123456"), "webhook 掩码显示")
        r = http("/api/settings", {"notify_webhook": "***" + r["config"]["notify_webhook_masked"]})
        check(r.get("ok") and r["config"]["notify_webhook_set"] is True, "掩码回传不清空 webhook")
        r2 = http("/api/settings", {"schedule_time": "25:99"})
        check(r2.get("ok") is False, "非法时间被拒绝")
        r3 = http("/api/settings", {"notify_webhook": ""})
        check(r3.get("ok") and r3["config"]["notify_webhook_set"] is False, "空字符串可清除 webhook")

        # 13. 日志接口 / 面板页面
        lg = http("/api/log?lines=50")
        check(lg["ok"] and len(lg["lines"]) > 0, "日志接口有内容（%d 行）" % len(lg["lines"]))
        with urllib.request.urlopen(BASE + "/", timeout=5) as rr:
            html = rr.read().decode("utf-8")
        check("Fn资料云备份" in html and "上传速度趋势" in html, "面板 HTML 可访问")

        print("\nALL TESTS PASSED")
    finally:
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        # 输出后端日志尾部便于排查
        try:
            out = proc.stdout.read().decode("utf-8", "replace")
            if out.strip():
                print("--- backend stdout ---\n" + out[-2000:])
        except Exception:
            pass
        try:
            alog = open(os.path.join(data, "logs", "app.log"), encoding="utf-8").read()
            print("--- app.log tail ---\n" + "\n".join(alog.splitlines()[-25:]))
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def _try(fn):
    try:
        return fn()
    except Exception:
        return None


if __name__ == "__main__":
    main()
