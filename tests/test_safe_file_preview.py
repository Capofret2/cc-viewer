"""会话内安全只读文件预览（Reader）后端安全边界自动化测试。

直接从 core/routes.py 与 server.py 提取真实路由函数与缓存中间件并挂载到独立 FastAPI 应用，
使用 TestClient 在临时目录中验证路径穿越拒绝、符号链接越界拒绝、隐藏文件拒绝、
256 KiB 大小上限（413）、共享会话/非本人拒绝以及 private, no-store 禁缓存头。
"""
import ast
import mimetypes
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_functions(path: Path, names: set[str], ns: dict):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    selected = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            selected.append(node)
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(t in names for t in targets):
                selected.append(node)
    mod = ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[]))
    exec(compile(mod, str(path), "exec"), ns)


class SafeFilePreviewSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.workdir = self.base / "work"
        self.uploads = self.base / "cc_uploads" / "sid-private"
        self.outside = self.base / "outside"
        self.workdir.mkdir(parents=True)
        self.uploads.mkdir(parents=True)
        self.outside.mkdir(parents=True)

        (self.workdir / "hello.py").write_text("print('ok')\n", encoding="utf-8")
        (self.workdir / "exact.txt").write_bytes(b"a" * (256 * 1024))
        (self.workdir / "over.txt").write_bytes(b"a" * (256 * 1024 + 1))
        (self.workdir / "doc.pdf").write_bytes(b"%PDF-1.7\n")
        (self.workdir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.workdir / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.workdir / ".ssh").mkdir()
        (self.workdir / ".ssh" / "id_rsa").write_text("PRIVATE\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text("OUTSIDE\n", encoding="utf-8")
        (self.workdir / "escape.txt").symlink_to(self.outside / "secret.txt")
        (self.uploads / "up.log").write_text("uploaded log\n", encoding="utf-8")

        self.state = SimpleNamespace(
            readonly=False,
            multi=True,
            me=SimpleNamespace(name="alice", admin=False, stale=""),
            owners={"sid-private": {"owner": "alice", "visible": [], "links": {}}},
        )

        self.tab = SimpleNamespace(
            sid="sid-private",
            cwd=lambda: str(self.workdir),
            brief=lambda: {"id": "tab1", "sid": "sid-private"},
            session=SimpleNamespace(lock=nullcontext(), items=[], gen="g1", poll=lambda: None),
            live=SimpleNamespace(records=lambda _s: None),
        )

        self.app = FastAPI()
        state = self.state
        tab = self.tab
        uploads_root = self.base / "cc_uploads"

        def who():
            return state.me

        def seen_tab(tid, me):
            if tid != "tab1":
                raise HTTPException(404, "会话不存在")
            return tab

        def used_tab(tid, me):
            rec = state.owners.get(tab.sid)
            if not rec or rec.get("owner") != me.name:
                raise HTTPException(403, "无权操作此会话")
            return tab

        ns = {
            "Path": Path,
            "quote": quote,
            "mimetypes": mimetypes,
            "Depends": Depends,
            "HTTPException": HTTPException,
            "Request": Request,
            "FileResponse": FileResponse,
            "JSONResponse": JSONResponse,
            "Response": Response,
            "StreamingResponse": StreamingResponse,
            "router": self.app,
            "app": self.app,
            "Who": SimpleNamespace,
            "who": who,
            "seen_tab": seen_tab,
            "used_tab": used_tab,
            "tab_path": lambda _t, p: Path(p),
            "upload_dir": lambda t: uploads_root / t.sid,
            "hostfs": SimpleNamespace(SPLIT=False),
            "isolation": SimpleNamespace(for_sid=lambda _sid: None),
            "Json": lambda payload: JSONResponse(payload),
            "config": SimpleNamespace(),
            "users": SimpleNamespace(),
        }
        # 动态代理 readonly / MULTI / owners 方便单测按用例切换状态
        class _ConfigProxy:
            @property
            def readonly(self):
                return state.readonly

        class _UsersProxy:
            @property
            def MULTI(self):
                return state.multi

            @property
            def owners(self):
                return state.owners

        ns["config"] = _ConfigProxy()
        ns["users"] = _UsersProxy()

        _extract_functions(
            REPO_ROOT / "core" / "routes.py",
            {"IMAGE_FILES", "PREVIEW_MAX_BYTES", "PREVIEW_EXTS", "_reader_owner", "get_items", "get_file", "download_file"},
            ns,
        )
        _extract_functions(REPO_ROOT / "server.py", {"no_cache"}, ns)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_private_owner_preview_ok_and_headers(self):
        r_meta = self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "check": "1", "preview": "1"})
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(r_meta.json(), {"name": "hello.py", "size": 12})
        self.assertEqual(r_meta.headers.get("x-reader-owner"), "alice")
        self.assertEqual(r_meta.headers.get("cache-control"), "private, no-store")

        r_body = self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "preview": "1"})
        self.assertEqual(r_body.status_code, 200)
        self.assertEqual(r_body.text, "print('ok')\n")
        self.assertEqual(r_body.headers.get("x-reader-owner"), "alice")
        self.assertEqual(r_body.headers.get("cache-control"), "private, no-store")

        r_items = self.client.get("/api/tabs/tab1/items")
        self.assertEqual(r_items.status_code, 200)
        self.assertEqual(r_items.json().get("readerOwner"), "alice")

    def test_upload_dir_file_preview_ok(self):
        up_path = str(self.uploads / "up.log")
        r = self.client.get("/api/tabs/tab1/file", params={"path": up_path, "download": "1", "preview": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text, "uploaded log\n")
        self.assertEqual(r.headers.get("cache-control"), "private, no-store")

    def test_size_boundary_256kib_and_413(self):
        r_exact = self.client.get("/api/tabs/tab1/file", params={"path": "exact.txt", "download": "1", "check": "1", "preview": "1"})
        self.assertEqual(r_exact.status_code, 200)
        self.assertEqual(r_exact.json()["size"], 256 * 1024)

        r_exact_body = self.client.get("/api/tabs/tab1/file", params={"path": "exact.txt", "download": "1", "preview": "1"})
        self.assertEqual(r_exact_body.status_code, 200)
        self.assertEqual(len(r_exact_body.content), 256 * 1024)

        for check in ("1", "0"):
            r_over = self.client.get("/api/tabs/tab1/file", params={"path": "over.txt", "download": "1", "check": check, "preview": "1"})
            self.assertEqual(r_over.status_code, 413)
            self.assertEqual(r_over.headers.get("cache-control"), "private, no-store")

    def test_path_traversal_symlink_and_hidden_files_denied(self):
        cases = [
            "../outside/secret.txt",
            str(self.outside / "secret.txt"),
            "escape.txt",
            ".env",
            ".ssh/id_rsa",
        ]
        for bad in cases:
            with self.subTest(path=bad):
                r = self.client.get("/api/tabs/tab1/file", params={"path": bad, "download": "1", "preview": "1"})
                self.assertEqual(r.status_code, 403)
                self.assertEqual(r.headers.get("cache-control"), "private, no-store")

    def test_shared_session_and_non_owner_denied(self):
        # 分享给他人
        self.state.owners["sid-private"] = {"owner": "alice", "visible": ["bob"], "links": {}}
        r_shared = self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "preview": "1"})
        self.assertEqual(r_shared.status_code, 403)
        self.assertEqual(r_shared.headers.get("cache-control"), "private, no-store")
        self.assertIsNone(self.client.get("/api/tabs/tab1/items").json().get("readerOwner"))

        # 生成了公开链接
        self.state.owners["sid-private"] = {"owner": "alice", "visible": [], "links": {"tok1": {"created": 1}}}
        r_link = self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "preview": "1"})
        self.assertEqual(r_link.status_code, 403)
        self.assertEqual(r_link.headers.get("cache-control"), "private, no-store")

        # 非本人访问
        self.state.owners["sid-private"] = {"owner": "alice", "visible": [], "links": {}}
        self.state.me = SimpleNamespace(name="bob", admin=False, stale="")
        r_other = self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "preview": "1"})
        self.assertEqual(r_other.status_code, 403)
        self.assertEqual(r_other.headers.get("cache-control"), "private, no-store")

        # 身份过期或只读模式
        self.state.me = SimpleNamespace(name="alice", admin=False, stale="expired")
        self.assertEqual(
            self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "preview": "1"}).status_code,
            403,
        )
        self.state.me = SimpleNamespace(name="alice", admin=False, stale="")
        self.state.readonly = True
        self.assertEqual(
            self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "download": "1", "preview": "1"}).status_code,
            403,
        )

    def test_disallowed_extensions_and_original_download_preserved(self):
        for bad_ext in ("doc.pdf", "pic.png"):
            r = self.client.get("/api/tabs/tab1/file", params={"path": bad_ext, "download": "1", "preview": "1"})
            self.assertEqual(r.status_code, 403)
            self.assertEqual(r.headers.get("cache-control"), "private, no-store")

        # 缺少 download=1 拒绝预览
        r_nodl = self.client.get("/api/tabs/tab1/file", params={"path": "hello.py", "preview": "1"})
        self.assertEqual(r_nodl.status_code, 403)
        self.assertEqual(r_nodl.headers.get("cache-control"), "private, no-store")

        # 原下载路径保持 no-cache 且不受 256 KiB 限制
        r_dl = self.client.get("/api/tabs/tab1/file", params={"path": "over.txt", "download": "1"})
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(len(r_dl.content), 256 * 1024 + 1)
        self.assertEqual(r_dl.headers.get("cache-control"), "no-cache")


if __name__ == "__main__":
    unittest.main()
