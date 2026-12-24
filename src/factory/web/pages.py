"""Everything outside `/api`: the files of the UI build, without a session (FEAT-003.AC1, AC4, AC5)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

import factory
from factory.review import read_bytes
from factory.web.errors import error

MAX_FILE = 16 * 1024 * 1024
# not `mimetypes`: what it answers depends on the machine
TYPES = {
    ".css": "text/css",
    ".gif": "image/gif",
    ".html": "text/html",
    ".ico": "image/x-icon",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "text/javascript",
    ".json": "application/json",
    ".map": "application/json",
    ".mjs": "text/javascript",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".webmanifest": "application/manifest+json",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}
# shown before any login: no absolute path; no inline style or script (the policy blocks them)
NO_BUILD = """<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chưa build giao diện</title>
</head>
<body>
<h1>Giao diện web chưa được build</h1>
<p>Trong thư mục <code>ui</code> của mã nguồn factory, chạy:</p>
<pre>npm ci
npm run build</pre>
<p>Sau đó tải lại trang này. Không cần khởi động lại máy chủ.</p>
</body>
</html>
"""


def ui_dir() -> Path | None:
    """`ui/dist` of the factory's own source checkout, built or not; None outside a checkout.

    Never relative to the current directory: that may be a project agents write to.
    """
    if factory.__file__ is None:
        return None
    src = Path(factory.__file__).resolve().parent.parent
    root = src.parent
    checkout = (root / "pyproject.toml").is_file() and (root / "ui" / "package.json").is_file()
    return root / "ui" / "dist" if src.name == "src" and checkout else None


class Pages:
    def __init__(self, ui: Path | None) -> None:
        self.ui = ui

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # in a thread: reading the disk must not block the event loop
        response = await run_in_threadpool(self._answer, scope["method"], scope["path"])
        await response(scope, receive, send)

    def _answer(self, method: str, path: str) -> Response:
        if method in ("GET", "HEAD"):
            if path == "/":
                # looked up at every request: a build shows up without a restart
                page = self._read("index.html")
                return Response(NO_BUILD if page is None else page, media_type="text/html")
            # `path` is already decoded, once; refuse odd segments before the disk is touched
            root, *parts = path.split("/")
            if not root and not any(p in ("", ".", "..") or "\0" in p or "\\" in p for p in parts):
                content = self._read("/".join(parts))
                if content is not None:
                    suffix = PurePosixPath(path).suffix.lower()
                    return Response(content, media_type=TYPES.get(suffix, "application/octet-stream"))
        return error(404, "not_found", "no such page")

    def _read(self, rel: str) -> bytes | None:
        if self.ui is None:
            return None
        try:
            return read_bytes(self.ui, rel, limit=MAX_FILE)[0]
        except ValueError:  # a name the file system cannot hold
            return None
