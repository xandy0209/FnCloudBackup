#!/usr/bin/env python3
"""多目录映射 + 目录浏览 + 旧数据迁移 端到端测试（mock rclone）。

用法: NO_PROXY=127.0.0.1,localhost python3 tests/test_mappings.py
"""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "src", "backend", "pb_server.py")
MOCK = os.path.join(HERE, "mock_rclone.py")
PANEL = os.path.join(ROOT, "src", "backend", "panel.html")
PORT = 18890
RC_PORT = 18891
BASE = "http://127.0.0.1:%d" % PORT


def http(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method="GET" if body is None else "POST")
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


def wait_for(fn, timeout=30, interval=0.25, desc="condition"):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            last = fn()
        except Exception as e:
            last = None
            err = "exc: %r" % (e,)
        else:
            if last:
                return last
        time.sleep(interval)
    raise AssertionError("timeout waiting for %s (last=%r)" % (desc, last))


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  PASS:", msg)


def count_files(d):
    n = 0
    for dp, dn, fns in os.walk(d):
        n += len(fns)
    return n


def start_backend(data, env):
    return subprocess.Popen([sys.executable, SERVER, "--data-dir", data, "--port", str(PORT),
                             "--rc-port", str(RC_PORT), "--panel", PANEL],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_backend(proc):
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def main():
    tmp = tempfile.mkdtemp(prefix="pb-map-")
    A = os.path.join(tmp, "a_photos")
    B = os.path.join(tmp, "b_docs")
    base = os.path.join(tmp, "remote_base")
    data = os.path.join(tmp, "data")
    os.makedirs(A)
    os.makedirs(B)
    os.makedirs(os.path.join(base, "189", "a", "子目录"))
    os.makedirs(os.path.join(base, "189", "b"))
    os.makedirs(data)
    for i in range(3):
        open(os.path.join(A, "a_%d.jpg" % i), "wb").write(os.urandom(120 * 1024))
    for i in range(2):
        open(os.path.join(B, "b_%d.pdf" % i), "wb").write(os.urandom(100 * 1024))
    shutil.copy(MOCK, os.path.join(data, "rclone"))
    os.chmod(os.path.join(data, "rclone"), 0o755)
    open(os.path.join(data, "rclone.conf"), "w").write("[openlist]\ntype = webdav\n")

    # ---- 旧版配置（无 mappings）+ 旧版 DB（无 mapping_id），验证迁移 ----
    open(os.path.join(data, "app-config.json"), "w", encoding="utf-8").write(json.dumps({
        "source": A, "remote": "openlist:/189/a", "rclone_conf": "rclone.conf",
        "schedule_enabled": False, "schedule_time": "03:00", "transfers": 3, "checkers": 8,
        "notify_webhook": "", "notify_success": False, "legacy_container": "",
    }))
    c = sqlite3.connect(os.path.join(data, "pb.db"))
    c.executescript("""
    CREATE TABLE local_files(path TEXT PRIMARY KEY, size INTEGER NOT NULL);
    CREATE TABLE synced_files(path TEXT PRIMARY KEY, size INTEGER NOT NULL, ts INTEGER NOT NULL);
    CREATE TABLE runs(id INTEGER PRIMARY KEY AUTOINCREMENT, trigger TEXT, started_at INTEGER,
        ended_at INTEGER, status TEXT, files_total INTEGER, bytes_total INTEGER,
        files_done INTEGER, bytes_done INTEGER, exit_code INTEGER, error TEXT);
    CREATE TABLE samples(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
        run_id INTEGER, speed REAL, bytes REAL, rem_bytes INTEGER, rem_files INTEGER);
    CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
    """)
    # 预置 1 个已同步文件（模拟旧版本已传过 a_0.jpg，远端也有它）
    sz0 = os.path.getsize(os.path.join(A, "a_0.jpg"))
    shutil.copyfile(os.path.join(A, "a_0.jpg"), os.path.join(base, "189", "a", "a_0.jpg"))
    c.execute("INSERT INTO synced_files(path,size,ts) VALUES(?,?,?)", ("a_0.jpg", sz0, int(time.time())))
    c.execute("INSERT INTO local_files(path,size) VALUES(?,?)", ("a_0.jpg", sz0))
    c.commit()
    c.close()

    env = dict(os.environ)
    env["MOCK_REMOTE_BASE"] = base
    env["MOCK_FILE_SPEED"] = "150000"
    env["PB_UPDATE_FIRST_DELAY"] = "3600"
    proc = start_backend(data, env)
    try:
        wait_for(lambda: http("/api/ping").get("ok"), 10, desc="ping")
        st = wait_for(lambda: (lambda s: s if s["local"]["files"] == 3 else None)(http("/api/status")),
                      10, desc="initial scan")
        cfg = st["config"]
        check(len(cfg["mappings"]) == 1 and cfg["mappings"][0]["id"] == "default", "旧配置迁移为 default 映射")
        check(cfg["mappings"][0]["local"] == A and cfg["mappings"][0]["remote"] == "openlist:/189/a", "迁移保留原本地/云端路径")
        check(st["pending"]["files"] == 2, "旧 synced_files 迁移保留（pending=2，而非 3）")
        saved = json.load(open(os.path.join(data, "app-config.json"), encoding="utf-8"))
        check(isinstance(saved.get("mappings"), list) and len(saved["mappings"]) == 1, "迁移结果已落盘为 mappings 数组")
        c = sqlite3.connect(os.path.join(data, "pb.db"))
        cols_l = [r[1] for r in c.execute("PRAGMA table_info(local_files)").fetchall()]
        cols_s = [r[1] for r in c.execute("PRAGMA table_info(synced_files)").fetchall()]
        cols_r = [r[1] for r in c.execute("PRAGMA table_info(runs)").fetchall()]
        n_sync = c.execute("SELECT COUNT(*) FROM synced_files WHERE mapping_id='default'").fetchone()[0]
        c.close()
        check("mapping_id" in cols_l and "mapping_id" in cols_s and "detail" in cols_r, "DB 表结构已迁移（mapping_id + detail）")
        check(n_sync == 1, "synced_files 旧记录归属 default 映射")
        check(st["mappings"][0]["status"] == "idle" and st["mappings"][0]["remaining_files"] == 2, "状态含映射视图")

        # ---- 添加第二个映射 ----
        r = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": True},
            {"id": "", "local": B, "remote": "openlist:/189/b", "enabled": True},
        ]})
        check(r.get("ok") is True, "新增第二条映射保存成功")
        maps = r["config"]["mappings"]
        check(len(maps) == 2 and maps[0]["id"] == "default" and maps[1]["id"].startswith("m"), "新映射分配 id，旧 id 保留")
        mid2 = maps[1]["id"]
        check(r["config"]["source"] == A and r["config"]["remote"] == "openlist:/189/a", "旧字段同步为第一条映射")
        st = wait_for(lambda: (lambda s: s if len(s["mappings"]) == 2 and s["local"]["files"] == 5 else None)(http("/api/status")),
                      10, desc="rescan after add mapping")
        check(st["pending"]["files"] == 4, "两条映射待传合计 4 个")
        check(st["mappings"][1]["local_files"] == 2 and st["mappings"][1]["exists"] is True, "映射视图本地统计正确")

        # ---- 目录浏览 API ----
        bl = http("/api/browse/local?path=" + quote(tmp))
        names = [d["name"] for d in bl["dirs"]]
        check(bl["ok"] and "a_photos" in names and "b_docs" in names, "本地浏览列出子目录")
        check(bl["parent"] == os.path.dirname(tmp), "本地浏览 parent 正确")
        check(len(bl["roots"]) >= 1 or True, "本地浏览返回 roots 字段")
        bl = http("/api/browse/local?path=" + quote(os.path.join(tmp, "no_such_dir")))
        check(bl["ok"] is False and "不存在" in bl["error"], "本地浏览不存在目录返回错误")
        bl = http("/api/browse/local?path=" + quote("relative/path"))
        check(bl["ok"] is False, "本地浏览拒绝相对路径")
        bl = http("/api/browse/local")
        check(bl["ok"] and bl["path"] == "/", "本地浏览无参数默认根目录")

        br = http("/api/browse/remote")
        check(br["ok"] and br["path"] == "openlist:" and any(d["name"] == "189" for d in br["dirs"]),
              "云端浏览默认列 remote 根（openlist:）")
        br = http("/api/browse/remote?path=" + quote("openlist:/189"))
        names = [d["name"] for d in br["dirs"]]
        check(br["ok"] and "a" in names and "b" in names and br["parent"] == "openlist:", "云端浏览列 /189 子目录")
        child_a = [d["path"] for d in br["dirs"] if d["name"] == "a"][0]
        check(child_a == "openlist:/189/a", "云端子目录路径拼接正确")
        br = http("/api/browse/remote?path=" + quote("openlist:/189/a"))
        check(br["ok"] and [d["name"] for d in br["dirs"]] == ["子目录"] and br["parent"] == "openlist:/189",
              "云端浏览二级目录与 parent 正确")
        br = http("/api/browse/remote?path=" + quote("openlist:/no_such"))
        check(br["ok"] is False and "失败" in br["error"], "云端浏览不存在目录返回错误")
        br = http("/api/browse/remote?path=" + quote("badformat"))
        check(br["ok"] is False, "云端浏览拒绝非法格式")
        env_fail = dict(env)
        # （lsf 失败由 MOCK_LSF_FAIL 单独进程级，不在此重启后端，仅测参数校验）

        # ---- 设置校验 ----
        bad_cases = [
            ([{"id": "", "local": "relative/dir", "remote": "openlist:/189/x", "enabled": True}], "本地目录必须是绝对路径"),
            ([{"id": "", "local": "/tmp/x", "remote": "", "enabled": True}], "未选择云端目录"),
            ([{"id": "", "local": "/tmp/x", "remote": "no_colon", "enabled": True}], "云端目录格式"),
            ([{"id": "", "local": "/tmp/x", "remote": "unknownremote:/x", "enabled": True}], "不存在名为"),
            ([{"id": "a", "local": "/tmp/x", "remote": "openlist:/x", "enabled": True},
              {"id": "b", "local": "/tmp/x", "remote": "openlist:/x", "enabled": True}], "重复映射"),
        ]
        for payload, kw in bad_cases:
            rr = http("/api/settings", {"mappings": payload})
            check(rr.get("ok") is False and kw in rr.get("error", ""), "校验拒绝：" + kw)

        # ---- 禁用第二条映射 → 只备份第一条 ----
        r = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": True},
            {"id": mid2, "local": B, "remote": "openlist:/189/b", "enabled": False},
        ]})
        check(r.get("ok") is True and r["config"]["mappings"][1]["enabled"] is False, "停用第二条映射")
        st = wait_for(lambda: (lambda s: s if s["pending"]["files"] == 2 and s["mappings"][1]["status"] == "disabled" else None)(http("/api/status")),
                      10, desc="pending after disable")
        check(st["mappings"][1]["status"] == "disabled", "停用映射状态为 disabled")
        check(st["local"]["files"] == 3, "本地汇总只统计启用映射")

        r = http("/api/start", {})
        check(r.get("ok") is True and r.get("run_id") == 1, "启动任务成功 run_id=1")
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"] and s["last_run"]["status"] != "running" else None)(http("/api/status")),
                      25, desc="run1 done")
        lr = st["last_run"]
        check(lr["status"] == "done" and lr["files_done"] == 2, "只备份启用映射（2 个文件）")
        check(len(lr["detail"]) == 1 and lr["detail"][0]["id"] == "default", "run detail 只含启用映射")
        check(count_files(os.path.join(base, "189", "a")) == 3, "远端 /189/a 共 3 个（原有 1 + 本次 2）")
        check(count_files(os.path.join(base, "189", "b")) == 0, "停用映射 /189/b 未被写入")
        # 重新启用第二条
        r = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": True},
            {"id": mid2, "local": B, "remote": "openlist:/189/b", "enabled": True},
        ]})
        check(r.get("ok") is True, "重新启用第二条映射")
        st = wait_for(lambda: (lambda s: s if len(s["mappings"]) == 2 and s["mappings"][1]["status"] == "idle" else None)(http("/api/status")),
                      10, desc="reenable")
        check(st["mappings"][1]["remaining_files"] == 2, "停用期间数据保留（B 仍待传 2 个）")

        # ---- 多映射串行执行 ----
        r = http("/api/start", {})
        check(r.get("ok") is True and r.get("run_id") == 2, "多映射任务启动 run_id=2")
        st = wait_for(lambda: (lambda s: s if s["state"] == "running" and s["job"] else None)(http("/api/status")), 10, desc="running run2")
        check(st["job"]["initial_files"] == 2 and st["job"]["mapping_count"] == 2, "本次初始待传 2 个（A 0 + B 2）")
        check(st["job"]["active_id"] in ("default", mid2), "job.active_id 指向当前映射")
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"] and s["last_run"]["id"] == 2 else None)(http("/api/status")),
                      30, desc="run2 done")
        lr = st["last_run"]
        check(lr["status"] == "done", "多映射任务成功")
        check(len(lr["detail"]) == 2 and all(d["status"] == "done" for d in lr["detail"]), "run detail 两条映射均 done")
        check(lr["detail"][0]["files_done"] == 0 and lr["detail"][1]["files_done"] == 2, "两条映射分别处理正确（A 0 + B 2）")
        check(count_files(os.path.join(base, "189", "a")) == 3, "远端 /189/a 共 3 个")
        check(count_files(os.path.join(base, "189", "b")) == 2, "远端 /189/b 共 2 个")
        check(st["pending"]["files"] == 0 and st["pending"]["bytes"] == 0, "完成后待传 0")

        # ---- 单映射失败隔离：A 失败，B 继续完成 ----
        open(os.path.join(A, "FAIL_a.jpg"), "wb").write(os.urandom(30000))
        open(os.path.join(B, "b_new.pdf"), "wb").write(os.urandom(80000))
        stop_backend(proc)
        env2 = dict(env)
        env2["MOCK_FAIL_MATCH"] = "FAIL_"
        proc = start_backend(data, env2)
        wait_for(lambda: http("/api/ping").get("ok"), 10, desc="ping2")
        st = wait_for(lambda: (lambda s: s if s["pending"]["files"] == 2 else None)(http("/api/status")), 10, desc="scan2")
        r = http("/api/start", {})
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"] and s["last_run"]["status"] == "failed" else None)(http("/api/status")),
                      25, desc="failed run")
        lr = st["last_run"]
        check(lr["status"] == "failed" and lr["id"] == 3, "含失败映射的任务整体 failed")
        d = {x["local"]: x for x in lr["detail"]}
        check(d[A]["status"] == "failed" and bool(d[A]["error"]), "A 映射 failed 且带错误信息")
        check(d[B]["status"] == "done" and d[B]["files_done"] == 1, "B 映射不受影响继续完成")
        check(os.path.isfile(os.path.join(base, "189", "b", "b_new.pdf")), "B 的新文件已写入远端")
        check("→ openlist:/189/a" in lr["error"] and "→ openlist:/189/b" not in lr["error"], "run 错误信息只汇总失败映射")
        os.remove(os.path.join(A, "FAIL_a.jpg"))
        http("/api/scan", {})

        # ---- 映射运行中禁止改动映射，其它设置可保存 ----
        for i in range(3):
            open(os.path.join(A, "slow_%d.jpg" % i), "wb").write(os.urandom(160 * 1024))
        http("/api/scan", {})
        r = http("/api/start", {})
        wait_for(lambda: (lambda s: s if s["state"] == "running" else None)(http("/api/status")), 10, desc="running run4")
        rr = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": True},
            {"id": mid2, "local": B, "remote": "openlist:/189/c", "enabled": True},
        ]})
        check(rr.get("ok") is False and "运行中" in rr.get("error", ""), "任务运行中拒绝修改映射")
        rr = http("/api/settings", {"schedule_time": "04:15"})
        check(rr.get("ok") is True and rr["config"]["schedule_time"] == "04:15", "任务运行中其它设置仍可保存")

        # ---- 暂停 / 续传（多映射场景）----
        r = http("/api/pause", {})
        check(r.get("ok") is True and r.get("state") == "paused", "多映射任务暂停成功")
        st = http("/api/status")
        check(st["state"] == "paused" and st["last_run"]["status"] == "paused", "记录状态 paused")
        paused_rem = st["pending"]["files"]
        time.sleep(1.0)
        st = http("/api/status")
        check(st["pending"]["files"] == paused_rem, "暂停后待传数稳定")
        r = http("/api/start", {})
        check(r.get("ok") is True, "从暂停继续")
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"]["status"] == "done" else None)(http("/api/status")),
                      40, desc="resumed done")
        check(st["pending"]["files"] == 0, "续传完成后待传 0")

        # ---- 本地目录不存在的映射：隔离失败 + 全部无效时拒绝启动 ----
        C = os.path.join(tmp, "c_missing")
        r = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": True},
            {"id": mid2, "local": B, "remote": "openlist:/189/b", "enabled": True},
            {"id": "", "local": C, "remote": "openlist:/189/c", "enabled": True},
        ]})
        check(r.get("ok") is True, "允许保存本地目录暂不存在的映射")
        mid3 = r["config"]["mappings"][2]["id"]
        st = wait_for(lambda: (lambda s: s if len(s["mappings"]) == 3 else None)(http("/api/status")), 10, desc="maps3")
        check(st["mappings"][2]["exists"] is False, "状态标记目录不存在")
        r = http("/api/start", {})
        st = wait_for(lambda: (lambda s: s if s["state"] == "idle" and s["job"] is None and s["last_run"] and s["last_run"]["status"] != "running" else None)(http("/api/status")),
                      30, desc="run with missing map")
        lr = st["last_run"]
        d = {x["id"]: x for x in lr["detail"]}
        check(lr["status"] == "failed" and d[mid3]["status"] == "failed", "缺失目录映射标 failed")
        check(d["default"]["status"] == "done" and d[mid2]["status"] == "done", "其它映射不受缺失目录影响")

        # 全部映射本地目录都不存在 → 直接拒绝启动
        r = http("/api/settings", {"mappings": [
            {"id": "", "local": C, "remote": "openlist:/189/c", "enabled": True},
        ]})
        check(r.get("ok") is True, "只保留无效目录映射")
        rr = http("/api/start", {})
        check(rr.get("ok") is False and "不存在" in rr.get("error", ""), "全部映射目录无效时拒绝启动")
        # 全部停用 → 拒绝启动
        r = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": False},
        ]})
        check(r.get("ok") is True, "全部停用保存成功")
        rr = http("/api/start", {})
        check(rr.get("ok") is False and "未配置" in rr.get("error", ""), "无启用映射时拒绝启动")

        # ---- 删除映射会清理该映射的 DB 行 ----
        r = http("/api/settings", {"mappings": [
            {"id": "default", "local": A, "remote": "openlist:/189/a", "enabled": True},
        ]})
        check(r.get("ok") is True, "删除多余映射后仅剩默认映射")
        time.sleep(0.5)
        c = sqlite3.connect(os.path.join(data, "pb.db"))
        left = c.execute("SELECT COUNT(*) FROM local_files WHERE mapping_id<>'default'").fetchone()[0]
        left_s = c.execute("SELECT COUNT(*) FROM synced_files WHERE mapping_id<>'default'").fetchone()[0]
        c.close()
        check(left == 0 and left_s == 0, "被删除映射的 local_files/synced_files 已清理")

        print("\nMAPPING TESTS PASSED")
    finally:
        stop_backend(proc)
        try:
            alog = open(os.path.join(data, "logs", "app.log"), encoding="utf-8").read()
            print("--- app.log tail ---\n" + "\n".join(alog.splitlines()[-20:]))
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
