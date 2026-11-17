# 独立的一次性在线引导框架。正式源码是完整实现；本模块不扫描、不重放补丁。
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
import types
import uuid
from dataclasses import dataclass, field
from typing import Callable


class PatchError(RuntimeError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def function_version(fn) -> str:
    # 不受路径、注释和行号影响；用于核对运行中代码，不能拿磁盘版本冒充运行版本。
    def shape(c):
        return (c.co_code.hex(), c.co_names, c.co_varnames, c.co_freevars, c.co_cellvars,
                c.co_argcount, c.co_posonlyargcount, c.co_kwonlyargcount, c.co_flags,
                getattr(c, "co_exceptiontable", b"").hex(),
                tuple(shape(x) if isinstance(x, types.CodeType) else repr(x) for x in c.co_consts))
    if not isinstance(fn, types.FunctionType):
        raise PatchError("目标不是普通 Python 函数")
    return digest(repr((shape(fn.__code__), fn.__defaults__, fn.__kwdefaults__)).encode())


def _assert(ok, text):
    if not ok:
        raise PatchError(text)


@dataclass
class Step:
    name: str
    check: Callable[[], None]
    apply: Callable[[], None]
    undo: Callable[[], None]


@dataclass
class Plan:
    steps: list[Step]
    verify: Callable[[], None]
    notes: list[str] = field(default_factory=list)


def replace_function(old, new, expected: str) -> Step:
    # 保留函数身份，已有 from-import 和已绑定回调也看到新版。旧帧持有旧 code。
    _assert(isinstance(old, types.FunctionType) and isinstance(new, types.FunctionType), "只能替换普通函数")
    _assert(old.__globals__ is new.__globals__, "新函数必须使用目标模块的全局状态")
    _assert(inspect.signature(old) == inspect.signature(new), "函数签名变化，须编写专门的兼容迁移")
    _assert(old.__code__.co_freevars == new.__code__.co_freevars and not new.__closure__, "闭包不支持通用替换")
    flags = inspect.CO_COROUTINE | inspect.CO_GENERATOR | inspect.CO_ASYNC_GENERATOR
    _assert(old.__code__.co_flags & flags == new.__code__.co_flags & flags, "同步、异步或生成器种类不能直接互换")
    before, after = old.__code__, new.__code__
    def check():
        _assert(old.__code__ is before and function_version(old) == expected, "运行函数版本不符")
    def apply():
        check()
        old.__code__ = after
    def undo():
        if old.__code__ is before:
            return
        _assert(old.__code__ is after, "函数又被别处修改，拒绝覆盖撤回")
        old.__code__ = before
    return Step("替换函数 " + old.__module__ + "." + old.__qualname__, check, apply, undo)


def bind_attribute(target, name: str, value, expected) -> Step:
    # 新状态/新函数也需要撤回；只比较身份，不调用用户对象的 __eq__。
    _assert(isinstance(name, str) and name.isidentifier() and not name.startswith("__"), "属性名不合法")
    def check():
        _assert(getattr(target, name, MISSING) is expected, "目标属性已变化：" + name)
    def apply():
        check()
        setattr(target, name, value)
    def undo():
        current = getattr(target, name, MISSING)
        if current is expected:
            return
        _assert(current is value, "属性又被别处修改，拒绝覆盖撤回：" + name)
        if expected is MISSING:
            delattr(target, name)
        else:
            setattr(target, name, expected)
    return Step("登记属性 " + name, check, apply, undo)


MISSING = object()


def add_routes(app, routes: list) -> Step:
    # 只加 HTTP 路由；在根静态挂载之前插入。路由表整份换引用，旧请求仍持有旧对象。
    from fastapi.routing import APIRoute
    from starlette.routing import Mount
    _assert(routes and all(isinstance(r, APIRoute) for r in routes), "只接受正式代码构造的 HTTP 路由")
    before = app.router.routes
    shape = lambda path: re.sub(r"\{[^}]+\}", "{}", path)
    keys = [(shape(r.path_format), m) for r in before if isinstance(r, APIRoute) for m in r.methods]
    new_keys = [(shape(r.path_format), m) for r in routes for m in r.methods]
    _assert(len(new_keys) == len(set(new_keys)) and not set(keys) & set(new_keys), "新增路由重复")
    _assert(all(not isinstance(r, Mount) or r.path in ("", "/") for r in before), "有子挂载，须专门核对路由优先级")
    at = next((i for i, r in enumerate(before) if isinstance(r, Mount) and r.path in ("", "/")), len(before))
    after = before[:at] + list(routes) + before[at:]
    def check():
        _assert(app.router.routes is before, "路由表已变化，请重新准备")
    def apply():
        check()
        app.router.routes = after
        app.openapi_schema = None
    def undo():
        if app.router.routes is before:
            return
        _assert(app.router.routes is after, "路由表又被修改，拒绝覆盖撤回")
        app.router.routes = before
        app.openapi_schema = None
    return Step("登记 HTTP 路由", check, apply, undo)


class Context:
    def __init__(self, code: Path, sources: dict[str, bytes], app):
        self.code, self.sources, self.app = code, sources, app

    def loaded(self, name: str):
        module = sys.modules.get(name)
        _assert(module is not None, "目标模块尚未加载：" + name)
        return module

    def function(self, module_name: str, name: str):
        # 只编译正式文件中的一个无装饰器顶层函数，不重新执行整个模块或重新注册后台任务。
        module = self.loaded(module_name)
        path = Path(module.__file__).resolve()
        rel = path.relative_to(self.code).as_posix()
        _assert(rel in self.sources, "正式函数文件未列入 sources")
        tree = ast.parse(self.sources[rel], filename=str(path))
        found = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
        _assert(len(found) == 1 and not found[0].decorator_list, "函数不存在、重复或有装饰器，须专门引导")
        ns = {}
        futures = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "__future__"]
        exec(compile(ast.Module(body=futures + found, type_ignores=[]), str(path), "exec", dont_inherit=True), module.__dict__, ns)
        return ns[name]


class Manager:
    def __init__(self, code: Path, data: Path, port: int, app=None):
        self.code = code.resolve()
        self.owner = self.code.stat().st_uid
        self.root = self.code / "ops/live_patches"
        self.state = data / "live_updates" / str(port)
        self.state.mkdir(parents=True, mode=0o700, exist_ok=True)
        _assert(not self.state.is_symlink() and self.state.stat().st_uid == os.getuid(), "运行记录目录属主不符")
        self.boot = uuid.uuid4().hex
        self.app = app
        self.lock = threading.Lock()
        self.prepared = {}
        self.applied = []
        self.blocked = False
        self.records = {}
        # 历史只展示，从不导入补丁、重新执行迁移或复原内存对象。
        for p in self.state.glob("*.json"):
            rec = json.loads(p.read_text())
            self.records[rec["id"]] = rec
        self.blocked = any(r["state"] in ("applying", "rolling_back", "rollback_failed") for r in self.records.values())

    def _name(self, name):
        _assert(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", name), "补丁编号不合法")
        return name

    def _read(self, path: Path, strict=False) -> bytes:
        _assert(path.is_relative_to(self.code), "文件不在正式代码目录")
        for part in [path, *path.parents]:
            _assert(not part.is_symlink(), "不接受符号链接：" + str(path))
            if part == self.code:
                break
        if strict:
            parent = self.root.stat()
            _assert(parent.st_uid == self.owner and not parent.st_mode & 0o022, "补丁目录必须由代码属主控制，不能组写或其他人写")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            _assert(stat.S_ISREG(st.st_mode) and st.st_uid == self.owner, "源码属主或类型不符")
            _assert(not st.st_mode & (0o022 if strict else 0o002), "补丁或源码可被不受信身份改写")
            _assert(st.st_size <= 2 * 1024 * 1024, "单文件超过 2 MiB")
            with os.fdopen(fd, "rb", closefd=False) as f:
                return f.read(2 * 1024 * 1024 + 1)
        finally:
            os.close(fd)

    def _sources(self, manifest):
        rows = manifest.get("sources")
        _assert(isinstance(rows, dict) and 1 <= len(rows) <= 64, "sources 必须列出正式源码及摘要")
        out = {}
        for rel, wanted in rows.items():
            _assert(isinstance(rel, str) and not Path(rel).is_absolute() and ".." not in Path(rel).parts,
                    "正式源码路径不合法")
            _assert(not Path(rel).as_posix().startswith("ops/live_patches/"), "正式实现不能放在补丁目录")
            raw = self._read(self.code / rel)
            _assert(digest(raw) == wanted, "正式源码版本不符：" + rel)
            out[rel] = raw
        return out

    def _save(self, rec):
        # 先持久化再发布状态；写不了不假装成功。正在应用的记录先落盘，进程异常退出也可追查。
        at = time.time()
        events = list(self.records.get(rec["id"], {}).get("events", []))
        events.append({"at": at, "state": rec["state"], "boot": self.boot})
        rec = {**rec, "updated": at, "boot": self.boot, "pid": os.getpid(), "events": events}
        path = self.state / (rec["id"] + ".json")
        tmp = self.state / ("." + uuid.uuid4().hex)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(rec, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            dfd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            self.blocked = True
            raise
        finally:
            if tmp.exists():
                tmp.unlink()
        self.records[rec["id"]] = rec
        return self.view(rec)

    def view(self, rec):
        return {**rec, "current_process": rec.get("boot") == self.boot,
                "undo_available": rec["state"] == "applied" and rec["id"] in self.prepared and rec["id"] in self.applied}

    def status(self):
        with self.lock:
            return {"boot": self.boot, "pid": os.getpid(), "blocked": self.blocked,
                    "patches": [self.view(r) for r in sorted(self.records.values(), key=lambda r: r.get("updated", 0), reverse=True)]}

    def prepare(self, name, expected):
        with self.lock:
            _assert(not self.blocked, "上次撤回不完整，须先人工核对，暂停其他更新")
            name = self._name(name)
            _assert(isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected), "必须明确提供清单摘要")
            old = self.records.get(name)
            if old:
                _assert(old.get("digest") == expected, "同名补丁的内容变了，必须使用新编号")
                if old.get("boot") != self.boot:
                    raise PatchError("这是以前进程的补丁记录；重启不重放，请检查正式版本后另行准备")
                if old["state"] in ("prepared", "applied"):
                    return self.view(old)
                raise PatchError("该编号已有结束或失败记录，请使用新编号")
            _assert(len(self.prepared) < 32, "本进程保留的补丁已达 32 份，先安排正常部署")
            raw = self._read(self.root / (name + ".json"), strict=True)
            _assert(digest(raw) == expected, "补丁清单摘要不符")
            manifest = json.loads(raw)
            _assert(manifest.get("schema") == 1 and manifest.get("id") == name, "补丁格式或编号不符")
            _assert(isinstance(manifest.get("description"), str) and manifest["description"], "缺少补丁说明")
            sources = self._sources(manifest)
            source = self._read(self.root / (name + ".py"), strict=True)
            _assert(digest(source) == manifest.get("bootstrap_sha256"), "引导程序摘要不符")
            rec = {"id": name, "digest": expected, "description": manifest["description"],
                   "sources": manifest["sources"], "bootstrap_sha256": manifest["bootstrap_sha256"],
                   "state": "preparing", "steps": []}
            self._save(rec)
            try:
                # 可信部署代码，不是沙箱。顶层和 prepare 必须只读，审查/隔离测试负责保证此约定。
                ns = {"__name__": "_live_bootstrap_" + name, "__file__": str(self.root / (name + ".py"))}
                exec(compile(source, ns["__file__"], "exec"), ns)
                plan = ns["prepare"](Context(self.code, sources, self.app))
                _assert(isinstance(plan, Plan) and 1 <= len(plan.steps) <= 64 and callable(plan.verify), "引导必须返回有效 Plan")
                _assert(all(isinstance(s, Step) and s.name and all(callable(f) for f in (s.check, s.apply, s.undo)) for s in plan.steps),
                        "每个步骤必须有预检、应用和撤回")
                _assert(len({s.name for s in plan.steps}) == len(plan.steps), "步骤名重复")
                _assert(isinstance(plan.notes, list) and all(isinstance(note, str) for note in plan.notes), "notes 必须是文字列表")
                for step in plan.steps:
                    step.check()
                self.prepared[name] = (manifest, plan)
                rec.update(state="prepared", steps=[{"name": s.name, "state": "pending"} for s in plan.steps], notes=plan.notes)
                return self._save(rec)
            except BaseException as exc:
                rec.update(state="prepare_failed", error=str(exc))
                self._save(rec)
                raise PatchError("准备失败：" + str(exc)) from exc

    def _get(self, name, expected):
        self._name(name)
        rec = self.records.get(name)
        _assert(rec is not None and rec.get("digest") == expected, "补丁未准备或摘要不符")
        _assert(rec.get("boot") == self.boot and name in self.prepared, "补丁属于以前进程，不能重放或撤回")
        return dict(rec), self.prepared[name]

    def _undo(self, plan, rec, attempted):
        failed = False
        for i in reversed(attempted):
            try:
                plan.steps[i].undo()
                rec["steps"][i] = {"name": plan.steps[i].name, "state": "undone"}
            except BaseException as exc:
                failed = True
                rec["steps"][i] = {"name": plan.steps[i].name, "state": "undo_failed", "error": str(exc)}
        self.blocked |= failed
        rec["state"] = "rollback_failed" if failed else "rolled_back"
        return self._save(rec)

    def apply(self, name, expected):
        with self.lock:
            _assert(not self.blocked, "撤回不完整，暂停其他更新")
            rec, (manifest, plan) = self._get(name, expected)
            if rec["state"] == "applied":
                return self.view(rec)
            _assert(rec["state"] == "prepared", "补丁不处于可应用状态")
            self._sources(manifest)
            for step in plan.steps:
                step.check()
            rec["state"] = "applying"
            self._save(rec)
            attempted = []
            try:
                for i, step in enumerate(plan.steps):
                    attempted.append(i)  # apply 中途出错，这一步也必须尝试撤回。
                    step.apply()
                    rec["steps"][i] = {"name": step.name, "state": "applied"}
                    self._save(rec)
                plan.verify()
                rec["state"] = "applied"
                result = self._save(rec)
                self.applied.append(name)
                return {**result, "undo_available": True}
            except BaseException as exc:
                rec["error"] = str(exc)
                return self._undo(plan, rec, attempted)

    def acknowledge(self, name, expected, reason):
        # 仅收取旧进程异常记录的人工核对回执，不执行补丁，不自动声称副作用已经撤回。
        with self.lock:
            self._name(name)
            rec = self.records.get(name)
            _assert(rec is not None and rec.get("digest") == expected, "记录不存在或摘要不符")
            _assert(rec.get("boot") != self.boot and rec["state"] in ("applying", "rolling_back", "rollback_failed"),
                    "只确认旧进程留下的异常状态；当前进程不能跳过撤回失败")
            _assert(isinstance(reason, str) and 5 <= len(reason.strip()) <= 1000, "必须写明人工核对结果（5到1000字）")
            rec = {**rec, "previous_state": rec["state"], "previous_boot": rec["boot"],
                   "state": "acknowledged", "acknowledgement": reason.strip()}
            result = self._save(rec)
            self.blocked = any(r["state"] in ("applying", "rolling_back", "rollback_failed") for r in self.records.values())
            return result

    def rollback(self, name, expected):
        with self.lock:
            rec, (_, plan) = self._get(name, expected)
            if rec["state"] == "rolled_back":
                return self.view(rec)
            _assert(self.applied and self.applied[-1] == name and rec["state"] == "applied", "只允许按逆序撤回本进程最后一份成功补丁")
            rec["state"] = "rolling_back"
            self._save(rec)
            result = self._undo(plan, rec, list(range(len(plan.steps))))
            if result["state"] == "rolled_back":
                self.applied.pop()
            return result
