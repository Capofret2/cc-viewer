# 代码更新只认本机独立口令，不继承网页登录或配置重读权限。
import asyncio
import hmac
import fcntl
import os
from pathlib import Path
import secrets
import tempfile
import uuid
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from ops.live_updates import Manager, PatchError, function_version

router = APIRouter(prefix="/api/admin/code-updates")
HEADER = "X-Code-Update-Token"


class Command(BaseModel):
    patch: str = Field(min_length=1, max_length=80)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=1000)


class Service:
    def __init__(self, code, data, port, app, readonly=False):
        self.readonly = readonly
        self.token = secrets.token_urlsafe(32)
        self.token_file = Path(data) / f".code_update_token.{port}"
        self.manager = None if readonly else Manager(Path(code), Path(data), port, app)
        self.job = None
        self.task = None
        self.snapshot = self.manager.status() if self.manager else {}
        self.lock_fd = None
        if not readonly:
            lock_fd = os.open(self.manager.state / "instance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(lock_fd)
                raise
            self.lock_fd = lock_fd
            try:
                fd, name = tempfile.mkstemp(prefix=".code-update-", dir=data)
            except BaseException:
                os.close(self.lock_fd)
                self.lock_fd = None
                raise
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(self.token)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(name, self.token_file)
            except BaseException:
                os.close(self.lock_fd)
                self.lock_fd = None
                raise
            finally:
                if os.path.exists(name):
                    os.unlink(name)

    def authorize(self, request):
        if self.readonly:
            raise HTTPException(403, "只读实例不允许更新代码")
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            raise HTTPException(403, "代码更新入口只接受本机连接")
        if request.headers.get("origin"):
            raise HTTPException(403, "请使用本机命令行代码更新入口")
        if not hmac.compare_digest(request.headers.get(HEADER, ""), self.token):
            raise HTTPException(403, "代码更新需要独立部署口令，网页登录和配置重读口令无效")

    async def submit(self, action, body):
        if self.task and not self.task.done():
            if self.job["action"] == action and self.job["patch"] == body.patch and self.job["digest"] == body.digest:
                return dict(self.job)
            raise HTTPException(409, "另一个代码更新操作正在执行，请先查看状态")
        job = {"id": uuid.uuid4().hex, "action": action, "patch": body.patch,
               "digest": body.digest, "state": "running"}
        self.job = job
        async def run():
            try:
                args = (body.patch, body.digest, body.reason) if action == "acknowledge" else (body.patch, body.digest)
                result = await asyncio.to_thread(getattr(self.manager, action), *args)
                job.update(state="done", result=result)
            except Exception as exc:
                job.update(state="failed", error=str(exc))
            finally:
                self.snapshot = self.manager.status()
        self.task = asyncio.create_task(run())
        return dict(job)

    async def close(self):
        # 不取消正在迁移的一半步骤；正常关闭等这一份操作收尾。补丁不得做无界等待。
        try:
            if self.task:
                await asyncio.shield(self.task)
            if not self.readonly and self.token_file.exists() and self.token_file.read_text() == self.token:
                self.token_file.unlink()
        finally:
            if self.lock_fd is not None:
                os.close(self.lock_fd)
                self.lock_fd = None


def service(request):
    s = getattr(request.app.state, "code_updates", None)
    if s is None:
        raise HTTPException(503, "代码更新框架尚未初始化")
    s.authorize(request)
    return s


@router.get("")
async def status(request: Request):
    s = service(request)
    return {**s.snapshot, "job": s.job}


@router.get("/function")
async def inspect_function(request: Request, module: str, name: str):
    import sys
    import types
    s = service(request)
    if s.task and not s.task.done():
        raise HTTPException(409, "更新过程中不读取函数版本")
    m = sys.modules.get(module)
    fn = vars(m).get(name) if m else None
    try:
        if not isinstance(fn, types.FunctionType) or not Path(m.__file__).resolve().is_relative_to(s.manager.code):
            raise PatchError("只检查已经加载的项目模块中的普通顶层函数")
        return {"module": module, "name": name, "version": function_version(fn), "boot": s.manager.boot}
    except (PatchError, AttributeError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/{action}")
async def command(action: str, body: Command, request: Request):
    s = service(request)
    if action not in ("prepare", "apply", "rollback", "acknowledge"):
        raise HTTPException(404, "未知代码更新操作")
    return await s.submit(action, body)
