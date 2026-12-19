#!/usr/bin/env python3
"""默认空映射、OpenList 环境自检与调度保护端到端测试。

用法: python3 tests/test_env.py
"""
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "src", "backend", "pb_server.py")
MOCK = os.path.join(HERE, "mock_rclone.py")
PANEL = os.path.join(ROOT, "src", "backend", "panel.html")
PORT = 18880
BASE = "http://127.0.0.1:%d" % PORT


def http(path, body=None, base=BASE):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data,
                                 method="GET" if body is None else "POST")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "error": body, "http_status": e.code}


def wait_for(fn, timeout=20, interval=0.25, desc="condition"):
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


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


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
    if mode == "daemon_error":
        sys.stderr.write("Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n")
        sys.exit(1)
    if mode == "not_installed":
        sys.exit(0)
    if mode == "not_running":
        print("openlist|openlistteam/openlist:latest|exited")
    else:
        print("openlist|openlistteam/openlist:latest|running")
    sys.exit(0)
if args and args[0] == "inspect":
    name = args[-1]
    if name not in ("openlist", "fnstyle-dk-openlist"):
        sys.exit(1)
    running = mode not in ("not_running", "not_installed", "daemon_error")
    obj = [{
        "Name": "/openlist",
        "State": {"Running": running},
        "Config": {"Image": "openlistteam/openlist:latest"},
        "Mounts": [{"Type": "bind", "Source": data_dir, "Destination": "/opt/openlist/data"}],
        "NetworkSettings": {"Ports": {}},
    }]
    print(json.dumps(obj))
    sys.exit(0)
sys.exit(0)
'''


def write_fake_docker(tmp, state_file):
    p = os.path.join(tmp, "fake-docker")
    with open(p, "w", encoding="utf-8") as f:
        f.write(FAKE_DOCKER)
    os.chmod(p, 0o755)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({"mode": "not_installed", "data_dir": ""}, f)
    return p


def set_docker_state(state_file, mode, data_dir=""):
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({"mode": mode, "data_dir": data_dir}, f)


def init_openlist_db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS x_storages (id INTEGER PRIMARY KEY, mount_path TEXT, driver TEXT)")
    con.commit()
    con.close()


def db_set_storages(path, n):
    con = sqlite3.connect(path)
    con.execute("DELETE FROM x_storages")
    for i in range(n):
        con.execute("INSERT INTO x_storages(mount_path, driver) VALUES(?, ?)", ("/st%d" % i, "WebDav"))
    con.commit()
    con.close()


class PingHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/ping":
            body = json.dumps({"code": 200, "message": "pong",
                               "data": {"version": "v9.9.9"}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def start_server(tmp, data, port, base_env):
    env = dict(base_env)
    proc = subprocess.Popen(
        [sys.executable, SERVER, "--data-dir", data, "--port", str(port),
         "--rc-port", str(port + 1), "--panel", PANEL],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    wait_for(lambda: _try(lambda: http("/api/ping", base="http://127.0.0.1:%d" % port)), 10, desc="ping")
    return proc


def _try(fn):
    try:
        return fn()
    except Exception:
        return None


def stop_server(proc):
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=8)
    except Exception:
        proc.kill()


def main():
    tmp = tempfile.mkdtemp(prefix="pb-env-")
    proc = None
    proc2 = None
    ping_srv = None
    try:
        data = os.path.join(tmp, "data")
        src = os.path.join(tmp, "照片")
        remote = os.path.join(tmp, "remote")
        ol_dir = os.path.join(tmp, "openlist-data")
        for d in (data, src, remote, ol_dir):
            os.makedirs(d, exist_ok=True)
        open(os.path.join(src, "a.jpg"), "wb").write(os.urandom(8192))
        shutil.copy(MOCK, os.path.join(data, "rclone"))
        os.chmod(os.path.join(data, "rclone"), 0o755)
        open(os.path.join(data, "rclone.conf"), "w").write("[openlist]\ntype = webdav\n")
        ol_db = os.path.join(ol_dir, "data.db")
        init_openlist_db(ol_db)
        state_file = os.path.join(tmp, "docker-state.json")
        fake_docker = write_fake_docker(tmp, state_file)
        closed_port = free_port()

        env = dict(os.environ)
        env.update({
            "MOCK_REMOTE_DIR": remote,
            "MOCK_FILE_SPEED": "60000",
            "NO_PROXY": "127.0.0.1,localhost",
            "PB_UPDATE_FIRST_DELAY": "3600",
            "PB_DOCKER_BIN": fake_docker,
            "FAKE_DOCKER_STATE": state_file,
            "PB_OPENLIST_HTTP_PORT": str(closed_port),
            "PB_ENV_CHECK_SECS": "0.2",
            "PB_SCHEDULER_TICK_SECS": "0.4",
        })
        proc = start_server(tmp, data, PORT, env)

        # ---- 1. 首次运行：默认映射为空，必须自行配置 ----
        s = http("/api/status")
        check(s["config"]["mappings"] == [], "首次运行默认 mappings 为空")
        check(s["config"]["source"] == "" and s["config"]["remote"] == "", "首次运行默认 source/remote 为空")
        cfg_file = os.path.join(data, "app-config.json")
        saved = json.load(open(cfg_file, encoding="utf-8"))
        check(isinstance(saved.get("mappings"), list) and saved["mappings"] == [], "首启落盘配置 mappings=[]")
        check(s["env"]["openlist"]["state"] == "not_installed", "无 OpenList 时 env 状态为 not_installed")
        check(s["schedule"]["enabled"] is True and s["schedule"]["next_run"] is None, "空映射时 next_run=None")

        r = http("/api/settings", {"schedule_time": "00:00"})
        check(r.get("ok") is True, "可保存定时时间")
        time.sleep(1.4)  # 至少 2 个调度 tick
        s = http("/api/status")
        check(s["state"] == "idle", "空映射时到达定时点也不启动备份")
        check(not s["runs"], "空映射时调度不产生失败记录")
        check(not (s["schedule"].get("last_auto_date") or ""), "空映射时调度不写入 last_auto_date")
        r = http("/api/start", {})
        check(r.get("ok") is False and "未配置启用的备份映射" in (r.get("error") or ""),
              "空映射时手动开始给出明确提示: %r" % (r.get("error"),))

        # ---- 2. 环境自检状态切换 ----
        def env_state():
            time.sleep(0.28)
            return http("/api/status")["env"]["openlist"]

        set_docker_state(state_file, "daemon_error")
        ol = env_state()
        check(ol["state"] == "unknown" and "无法通过 Docker 检测" in ol["message"],
              "docker daemon 异常 → unknown")

        set_docker_state(state_file, "not_running", ol_dir)
        ol = env_state()
        check(ol["state"] == "not_running" and ol["installed"] is True and ol["running"] is False
              and ol["container"] == "openlist", "OpenList 已安装未运行 → not_running")

        db_set_storages(ol_db, 0)
        set_docker_state(state_file, "ok", ol_dir)
        ol = env_state()
        check(ol["state"] == "no_storage" and ol["storage_count"] == 0 and ol["storage_checked"] is True,
              "OpenList 运行但无存储 → no_storage")

        db_set_storages(ol_db, 2)
        ol = env_state()
        check(ol["state"] == "ok" and ol["storage_count"] == 2 and ol["installed"] and ol["running"]
              and ol["data_dir"] == ol_dir, "OpenList 已配置 2 个存储 → ok")

        # ---- 3. 保存映射后同日定时可触发（不再受空映射保护阻断）----
        r = http("/api/settings", {"mappings": [
            {"id": "", "local": src, "remote": "openlist:/189/a", "enabled": True},
        ]})
        check(r.get("ok") is True and len(r["config"]["mappings"]) == 1, "保存首个映射成功")
        st = wait_for(lambda: (lambda x: x if x["runs"] else None)(http("/api/status")), 12, desc="schedule run")
        check(st["runs"][0]["trigger"] == "schedule", "配置映射后定时任务当天触发")
        check(bool(st["schedule"].get("last_auto_date")), "触发后记录 last_auto_date")
        st = wait_for(lambda: (lambda x: x if x["state"] == "idle" and x.get("job") is None else None)(http("/api/status")),
                      25, desc="schedule run finished")
        check(st["last_run"] and st["last_run"]["status"] in ("done", "failed"), "定时任务可正常结束")

        stop_server(proc)
        proc = None

        # ---- 4. 仅通过端口探测识别 OpenList（无 docker 容器）----
        ping_port = free_port()
        ping_srv = HTTPServer(("127.0.0.1", ping_port), PingHandler)
        threading.Thread(target=ping_srv.serve_forever, daemon=True).start()
        data2 = os.path.join(tmp, "data2")
        os.makedirs(data2, exist_ok=True)
        state2 = os.path.join(tmp, "docker-state2.json")
        write_fake_docker(tmp, state2)
        env2 = dict(env)
        env2["PB_OPENLIST_HTTP_PORT"] = str(ping_port)
        env2["FAKE_DOCKER_STATE"] = state2
        proc2 = start_server(tmp, data2, PORT + 2, env2)
        s2 = http("/api/status", base="http://127.0.0.1:%d" % (PORT + 2))
        ol2 = s2["env"]["openlist"]
        check(ol2["state"] == "ok" and ol2["installed"] is True and ol2["running"] is True
              and ol2["storage_checked"] is False and ol2["version"] == "v9.9.9",
              "无 OpenList 容器但端口 /ping 可达 → ok（版本识别）")

        print("\nENV TESTS PASS")
    finally:
        if proc is not None:
            stop_server(proc)
        if proc2 is not None:
            stop_server(proc2)
        if ping_srv is not None:
            try:
                ping_srv.shutdown()
                ping_srv.server_close()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
