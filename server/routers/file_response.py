"""Serve the checked file even if an application rebuild replaces its name."""

import os
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Receive, Scope, Send

from ..monitor.files import check_public_file


class CheckedStaticFiles(StaticFiles):
    def file_response(self, full_path: str | os.PathLike[str], stat_result: os.stat_result,
                      scope: Scope, status_code: int = 200) -> Response:
        # Defer even a 304 until we know which file will supply its ETag.
        response = CheckedFileResponse(full_path, status_code=status_code)
        response.revalidate = self.is_not_modified
        return response

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        # Include Starlette's HTML fallback, which bypasses file_response().
        if isinstance(response, FileResponse) and not isinstance(response, CheckedFileResponse):
            return CheckedFileResponse(response.path, status_code=response.status_code)
        return response


class CheckedFileResponse(FileResponse):
    revalidate: Callable[[Headers, Headers], bool] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = Path(self.path)
        try:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
        except OSError as error:
            raise HTTPException(404, "Not found") from error
        try:
            try:
                self.stat_result = check_public_file(path, fd)
            except OSError as error:
                raise HTTPException(404, "Not found") from error
            self.set_stat_headers(self.stat_result)
            if self.revalidate and self.revalidate(self.headers, Headers(scope=scope)):
                await NotModifiedResponse(self.headers)(scope, receive, send)
                return
            # Starlette opens this name for full and range reads. Keep the
            # descriptor alive until the final send, never delegate the path.
            self.path = f"/proc/self/fd/{fd}"
            extensions = dict(scope.get("extensions", {}))
            extensions.pop("http.response.pathsend", None)
            await super().__call__({**scope, "extensions": extensions}, receive, send)
        finally:
            os.close(fd)
