"""网页调用归属的后台收尾。发话只持久登记账号边界；旧记录补扫不占发送等待链。
沿用 api_calls 的账本、文件锁、回复编号去重和状态文件。SQLite 只保存待办，提交后才可发话，
处理成功才删除；崩溃后重放仍按原回复编号去重。失败只挡同一会话，其他会话继续。
"""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from core import api_calls, calls, hostfs
from core.instance import DATA

DB = DATA / "call_pending.sqlite3"
LOCK = DATA / ".call_pending.lock"
_wake = threading.Event()
_guard = threading.Lock()
_thread = None
_closed = False
_errors = {}


def _connect():
    if DB.is_symlink():
        raise OSError("调用待办不能是软链接")
    db = sqlite3.connect(DB, timeout=5)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, sid TEXT NOT NULL, body TEXT NOT NULL, retry REAL NOT NULL DEFAULT 0)")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_session ON jobs(sid,id)")
        db.commit()
        os.chmod(DB, 0o600)
        return db
    except BaseException:
        db.close()
        raise


def _path(value, run_as=None):
    return hostfs.for_user(value, run_as) if run_as else hostfs.Path(value)


def _capture(main):
    main = hostfs.Path(main).resolve()
    paths = calls.files_of(main)
    stats = hostfs.stat_many(paths)
    if len(stats) != len(paths):
        raise OSError("调用边界的文件状态数量不符")
    files = []
    for path, st in zip(paths, stats):
        if st is None:
            # 列出来的文件都要确认边界；读不了不当成不存在。重试时重新列举。
            raise OSError("无法确认调用记录边界：" + str(path))
        files.append([str(path), int(st[0]), int(st[2])])
    return {"main": str(main), "run_as": getattr(main, "run_as", None), "files": files}


def _submit(sid, item):
    item = {**item, "ts": item.get("ts", time.time()), "sid": sid}
    db = None
    try:
        db = _connect()
        with db:
            db.execute("INSERT INTO jobs(sid,body) VALUES (?,?)", (sid, json.dumps(item, ensure_ascii=False)))
    except sqlite3.Error as e:
        raise OSError("调用待办暂时保存不了：" + str(e)) from e
    finally:
        if db is not None:
            db.close()
    start()
    _wake.set()


def prepare(main, account):
    """在线程里调用；只查边界并保存小待办，不拿全局调用账本锁、不扫描正文。"""
    item = _capture(main)
    _submit(Path(item["main"]).stem, {**item, "kind": "start", "account": account,
            "source": api_calls.web_source(account)})


def record(main, account, source, mids=None):
    item = _capture(main)
    _submit(Path(item["main"]).stem, {**item, "kind": "record", "account": account,
            "source": source, "mids": dict(mids) if isinstance(mids, dict) else sorted(mids or ())})


def note(mid, account, source, sid, at=None):
    _submit(sid, {"kind": "note", "mid": mid, "account": account, "source": source,
                  "ts": time.time() if at is None else at})


def _rows(item, mids):
    return [{"ts": mids.get(mid, item["ts"]) if isinstance(mids, dict) else item["ts"],
             "account": item["account"], "source": item["source"],
             "session": item["sid"], "mid": mid} for mid in mids if api_calls.INDEX.account(mid) is None]


def _bounded(state, item, account, source):
    rows = []
    for name, end, inode in item["files"]:
        path = _path(name, item.get("run_as"))
        st = path.stat()
        if st.st_ino != inode or st.st_size < end:
            raise OSError("调用记录已换代或截短，保留待办等待核对：" + name)
        ent = state.setdefault(name, {"offset": 0})
        begin = ent["offset"]
        if begin >= end:
            continue
        got, off, meta = calls._scan(path, begin, end)
        if meta is None or meta["ino"] != inode or "size" not in meta:
            raise OSError("调用边界没有读完整：" + name)
        # 边界落在尚未写完的一行内时，这一行仍属于旧账号；下一趟写完整再归属。
        tail = ent.get("tail_account")
        tail_source = ent.get("tail_source", source)
        first = None
        if tail:
            with path.open("rb") as f:
                f.seek(begin)
                line = f.readline(end - begin)
            if line.endswith(b"\n"):
                hit = calls.parse(line)
                first = hit[0] if hit else None
                ent.pop("tail_account", None)
                ent.pop("tail_source", None)
        for mid, call in got.items():
            if api_calls.INDEX.account(mid) is None and not any(r["mid"] == mid for r in rows):
                rows.append({"ts": call["ts"], "account": tail if mid == first else account,
                             "source": tail_source if mid == first else source,
                             "session": item["sid"], "agent": path.stem if name != item["main"] else None,
                             "mid": mid})
        ent["offset"] = off
        if off < end and "tail_account" not in ent:
            ent.update(tail_account=account, tail_source=source)
    if rows:
        api_calls._append(rows)


def _apply(item):
    with api_calls.locked(5):
        api_calls.INDEX.refresh()
        if item["kind"] == "note":
            rows = _rows(item, [item["mid"]])
            if rows:
                api_calls._append(rows)
            return
        state = api_calls.load_state()
        main = item["main"]
        ent = state.get(main)
        if item["kind"] == "start":
            if ent and ent.get("account"):
                _bounded(state, item, ent["account"], ent.get("source") or "web")
            else:
                # 初次接管只从当时末尾开始，不把原来不知道账号的历史补进新号。
                for name, end, inode in item["files"]:
                    state.setdefault(name, {"offset": end})
            state.setdefault(main, {"offset": 0}).update(account=item["account"], source=item["source"])
        else:
            # 流事件的归属是确定的，先补这些编号；迟到的旧轮收尾不能抢新号的未登记回复。
            rows = _rows(item, item.get("mids", ()))
            if rows:
                api_calls._append(rows)
            if ent is None:
                for name, end, inode in item["files"]:
                    state.setdefault(name, {"offset": end})
                state[main].update(account=item["account"], source=item["source"])
            elif not ent.get("account") or ent["account"] == item["account"]:
                _bounded(state, item, item["account"], item["source"])
                state[main].update(account=item["account"], source=item["source"])
        api_calls.save_state(state)


def drain_one(db):
    row = db.execute("SELECT id,body FROM jobs j WHERE retry<=? AND (json_extract(body,'$.kind')='note' OR NOT EXISTS (SELECT 1 FROM jobs p WHERE p.sid=j.sid AND p.id<j.id)) ORDER BY (json_extract(body,'$.kind')='note') DESC,id LIMIT 1", (time.time(),)).fetchone()
    if row is None:
        return False
    key, raw = row
    try:
        _apply(json.loads(raw))
    except Exception as e:
        why = f"{type(e).__name__}: {e}"
        if _errors.get(key) != why:
            _errors[key] = why
            print(f"调用补记待办 {key} 暂未完成（{why}），已保留，5秒后重试", flush=True)
        with db:
            db.execute("UPDATE jobs SET retry=? WHERE id=?", (time.time() + 5, key))
    else:
        with db:
            db.execute("DELETE FROM jobs WHERE id=?", (key,))
        if _errors.pop(key, None):
            print(f"调用补记待办 {key} 已恢复并完成", flush=True)
    return True


def _run():
    db = None
    try:
        # 同一实例只有一个消费者；重启后自动接回未处理的待办。
        with LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            last_error = None
            while not _closed:
                try:
                    if db is None:
                        db = _connect()
                    if not drain_one(db):
                        _wake.wait(1)
                        _wake.clear()
                    last_error = None
                except sqlite3.Error as e:
                    if db is not None:
                        db.close()
                        db = None
                    if str(e) != last_error:
                        last_error = str(e)
                        print(f"调用待办暂时读写不了：{e}；保留记录，稍后重试", flush=True)
                    _wake.wait(2)
                    _wake.clear()
    except Exception as e:
        print(f"调用补记线程退出：{type(e).__name__}: {e}；待办仍保留，下次调度重试", flush=True)
    finally:
        if db is not None:
            db.close()


def start():
    global _thread
    with _guard:
        if not _closed and (_thread is None or not _thread.is_alive()):
            _thread = threading.Thread(target=_run, name="call-record", daemon=True)
            _thread.start()


def stop():
    global _closed
    _closed = True
    _wake.set()
    if _thread is not None:
        _thread.join(5)
