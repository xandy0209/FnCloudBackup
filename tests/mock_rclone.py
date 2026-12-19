#!/usr/bin/env python3
"""Mock rclone（仅用于本机测试 pb_server.py）。

模拟 `rclone copy <src> <remote> --rc --rc-addr ... --rc-user --rc-pass ...`：
  * 启动一个 /core/stats HTTP 服务（Basic Auth）
  * 按 --transfers 并发、固定速率把文件"传输"到 $MOCK_REMOTE_DIR
  * 每完成一个文件打一行 rclone INFO 日志
  * SIGINT → 优雅中止（退出码 1），未完成文件不落盘
"""
import base64
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STOP = threading.Event()
RC_PORT = None
RC_USER = "pb"
RC_PASS = ""
LOCK = threading.Lock()
STATE = {
    "bytes": 0.0,
    "total": 0.0,
    "done_files": 0,
    "fail_files": 0,
    "transferring": [],
    "errors": 0,
    "started": time.time(),
}

FILE_SPEED = float(os.environ.get("MOCK_FILE_SPEED", "300000"))  # bytes/s per transfer
FAIL_MATCH = os.environ.get("MOCK_FAIL_MATCH", "")


def log(level, msg):
    ts = time.strftime("%Y/%m/%d %H:%M:%S")
    sys.stderr.write("%s %-5s : %s\n" % (ts, level, msg))
    sys.stderr.flush()


class StatsHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    # 真实 rclone v1.76 的 /core/stats 只吃 POST（GET → 404）；
    # mock 与新版一致：POST 正常返回，GET 404（用来覆盖后端的 POST → GET 回退逻辑）。
    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 0:
                self.rfile.read(n)
        except (ValueError, OSError):
            pass
        if self.path.rstrip("/") == "/core/stats":
            self._serve_stats()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        if self.path.rstrip("/") == "/core/stats":
            # 模拟 rclone v1.76：GET 不支持 → 404
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def _serve_stats(self):
        auth = self.headers.get("Authorization", "")
        want = "Basic " + base64.b64encode(("%s:%s" % (RC_USER, RC_PASS)).encode()).decode()
        if auth != want:
            self.send_response(401)
            self.end_headers()
            return
        if self.path.rstrip("/") == "/core/stats":
            with LOCK:
                t = time.time()
                tr = [dict(x) for x in STATE["transferring"]]
                body = dict(STATE)
                body["transferring"] = tr
                body["speed"] = STATE["bytes"] / max(0.001, t - STATE["started"])
                body["elapsedTime"] = t - STATE["started"]
                body["eta"] = None
                body["fatalError"] = False
                body["retryError"] = False
                body["checks"] = 0
                body["lastError"] = ""
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


def worker(files, dest_root, transfers):
    queue = list(files)
    qlock = threading.Lock()

    def next_item():
        with qlock:
            return queue.pop(0) if queue else None

    def run():
        while not STOP.is_set():
            it = next_item()
            if it is None:
                return
            rel, size = it
            if FAIL_MATCH and FAIL_MATCH in rel:
                log("ERROR", "%s: failed to copy: mock failure" % rel)
                with LOCK:
                    STATE["errors"] += 1
                    STATE["fail_files"] += 1
                    STATE["total"] += size
                continue
            with LOCK:
                STATE["total"] += size
                STATE["transferring"].append({
                    "name": rel, "size": size, "bytes": 0, "percentage": 0.0,
                    "speed": 0, "speedAvg": 0, "eta": None, "group": "", "srcFs": "x", "dstFs": "y",
                })
                idx = len(STATE["transferring"]) - 1
            # 保证 items 引用稳定：用唯一 id 查找
            item = STATE["transferring"][idx]
            moved = 0.0
            # 让小文件也慢一点便于观察进度
            dur = max(0.6, size / max(FILE_SPEED, 1.0))
            t0 = time.time()
            while moved < size and not STOP.is_set():
                time.sleep(0.15)
                el = time.time() - t0
                moved = min(size, size * el / dur)
                with LOCK:
                    # 找到对应 item（列表项不变，因为只在完成时移除）
                    item["bytes"] = int(moved)
                    item["percentage"] = 100.0 * moved / max(1, size)
                    item["speed"] = moved / max(0.001, el)
                    item["speedAvg"] = moved / max(0.001, el)
                    # bytes = 已完成文件字节 + 当前所有活跃 files 的已传字节
                    tot_bytes = 0.0
                    for x in STATE["transferring"]:
                        tot_bytes += x["bytes"]
                    STATE["bytes"] = STATE.get("_done_bytes", 0) + tot_bytes
            with LOCK:
                try:
                    STATE["transferring"].remove(item)
                except ValueError:
                    pass
            if STOP.is_set():
                return
            # 落盘（完成后才出现）
            dst = os.path.join(dest_root, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            src = os.path.join(SRC_ROOT, rel)
            try:
                shutil.copyfile(src, dst)
            except OSError as e:
                log("ERROR", "%s: failed to copy: %s" % (rel, e))
                with LOCK:
                    STATE["errors"] += 1
                continue
            with LOCK:
                STATE["_done_bytes"] = STATE.get("_done_bytes", 0) + size
                STATE["done_files"] += 1
                STATE["bytes"] = STATE["_done_bytes"] + sum(x["bytes"] for x in STATE["transferring"])
            log("INFO", "%s: Copied (new)" % rel)

    ths = [threading.Thread(target=run, daemon=True) for _ in range(transfers)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    return all(not t.is_alive() for t in ths)


SRC_ROOT = ""


def parse_opts(args, start):
    opts = {}
    i = start
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            k = a[2:]
            if "=" in k:
                k, v = k.split("=", 1)
                opts[k] = v
            elif i + 1 < len(args) and not args[i + 1].startswith("--"):
                opts[k] = args[i + 1]
                i += 1
            else:
                opts[k] = "true"
        i += 1
    return opts


def remote_base():
    return os.environ.get("MOCK_REMOTE_BASE") or os.environ.get("MOCK_REMOTE_DIR", "/tmp/mock-remote")


def remote_sub(remote):
    return remote.split(":", 1)[1] if ":" in remote else ""


def run_lsf(args):
    """模拟 `rclone lsf <remote:path> --dirs-only`：列出一级子目录。"""
    target = args[1] if len(args) > 1 else ""
    if os.environ.get("MOCK_LSF_DELAY"):
        time.sleep(float(os.environ["MOCK_LSF_DELAY"]))
    if os.environ.get("MOCK_LSF_FAIL"):
        sys.stderr.write("ERROR : mock lsf failure: %s\n" % os.environ["MOCK_LSF_FAIL"])
        sys.exit(3)
    sub = remote_sub(target)
    d = os.path.normpath(os.path.join(remote_base(), sub.lstrip("/"))) if sub else os.path.normpath(remote_base())
    if not os.path.isdir(d):
        sys.stderr.write("ERROR : failed to list '%s': directory not found\n" % target)
        sys.exit(3)
    try:
        names = sorted(os.listdir(d))
    except OSError as e:
        sys.stderr.write("ERROR : %s\n" % e)
        sys.exit(3)
    for n in names:
        if n.startswith("."):
            continue
        if os.path.isdir(os.path.join(d, n)):
            sys.stdout.write(n + "/\n")
    sys.stdout.flush()
    sys.exit(0)


def main():
    global RC_PORT, RC_USER, RC_PASS, SRC_ROOT
    args = sys.argv[1:]
    if args and args[0] == "lsf":
        run_lsf(args)
    if not args or args[0] != "copy":
        sys.stderr.write("mock rclone: only copy / lsf supported\n")
        sys.exit(3)
    src = args[1]
    SRC_ROOT = src
    remote = args[2]
    opts = parse_opts(args, 3)
    transfers = int(opts.get("transfers", "3"))
    rc_addr = opts.get("rc-addr", "127.0.0.1:5572")
    RC_USER = opts.get("rc-user", "")
    RC_PASS = opts.get("rc-pass", "")
    RC_PORT = int(rc_addr.rsplit(":", 1)[-1])
    if os.environ.get("MOCK_REMOTE_BASE"):
        dest_root = os.path.normpath(os.path.join(os.environ["MOCK_REMOTE_BASE"], remote_sub(remote).lstrip("/")))
    else:
        dest_root = os.environ.get("MOCK_REMOTE_DIR", "/tmp/mock-remote")
    os.makedirs(dest_root, exist_ok=True)

    # 构建待传列表（--size-only 语义）
    pending = []
    total_files = 0
    for dirpath, dirnames, filenames in os.walk(src):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, src).replace(os.sep, "/")
            total_files += 1
            size = os.path.getsize(full)
            dst = os.path.join(dest_root, rel)
            if os.path.isfile(dst) and os.path.getsize(dst) == size:
                continue
            pending.append((rel, size))

    log("NOTICE", "mock rclone: src=%s remote=%s total=%d pending=%d transfers=%d"
        % (src, remote, total_files, len(pending), transfers))

    srv = ThreadingHTTPServer(("127.0.0.1", RC_PORT), StatsHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()

    def on_sig(signum, frame):
        if not STOP.is_set():
            STOP.set()
            log("NOTICE", "Signal received: interrupt")
            log("NOTICE", "Cancelling context")

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    worker(pending, dest_root, transfers)

    srv.shutdown()
    if STOP.is_set():
        sys.exit(1)
    if STATE["errors"] > 0:
        log("ERROR", "mock rclone: %d errors" % STATE["errors"])
        sys.exit(2)
    log("NOTICE", "mock rclone: done, %d files copied" % STATE["done_files"])
    sys.exit(0)


if __name__ == "__main__":
    main()
