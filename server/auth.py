"""Admit current account bearers and authorized runtime scopes.

Setup proof belongs only to the setup endpoint. These guards return the
presented business bearer; request-scoped dependencies resolve its owner.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

_bearer = HTTPBearer()


async def _allowed(presented: str, *, request: Request | None = None) -> bool:
    from .deps import resolve_principal

    return await resolve_principal(presented, request=request) is not None


async def verify_token(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> str:
    if not await _allowed(creds.credentials, request=request):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return creds.credentials


def session_tool(namespace: str, tool: str | dict[str, str]):
    """Allow an account, or the selected tool for this session operation."""
    from .mcp_identity import permits_session_tool, verify

    async def authorize(request: Request, token: Annotated[str, Depends(verify_token)]) -> str:
        scope = verify(token)
        if scope is not None:
            name = tool if isinstance(tool, str) else tool[request.method]
            if not await permits_session_tool(scope, namespace, name):
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
        return token

    return authorize


async def verify_ws_token(token: str = Query(...)) -> str:
    if not await _allowed(token):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return token
