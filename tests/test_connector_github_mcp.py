"""GitHub connector MCP server + _shared helpers (connectors.md §5.3 / §6.
HTTP mocked by monkeypatching the modules' httpx. Tools are plain callables in
this FastMCP version, so we call them directly."""

from __future__ import annotations

import base64

import httpx
import pytest

from server.mcp_servers.connectors import _shared
from server.mcp_servers.connectors import github as gh
from tests.connector_runtime import patch_resource

# --- _shared ---------------------------------------------------------------


def test_truncate_caps_and_marks():
    assert _shared.truncate("short") == "short"
    big = "A" * (_shared.MAX_RESULT_BYTES + 100)
    out = _shared.truncate(big)
    assert len(out.encode()) < len(big.encode())
    assert "truncated" in out


def test_context_reads_authoritative_token_on_every_call(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "tok")
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "i-1")
    calls = {"n": 0}

    def fake_get(url, headers=None, timeout=None):
        calls["n"] += 1
        assert url.endswith("/api/connectors/i-1/token")
        return httpx.Response(200, json={"access_token": "AT", "expires_at_epoch": 0, "grant_stamp": "stamp"})

    monkeypatch.setattr(_shared.httpx, "get", fake_get)
    ctx = _shared.ConnectorContext()
    assert ctx.token_info()["access_token"] == "AT"
    assert ctx.token_info()["access_token"] == "AT"
    assert calls["n"] == 2


def test_context_token_401_returns_none(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "tok")
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "i-1")
    monkeypatch.setattr(_shared.httpx, "get", lambda *a, **k: httpx.Response(401))
    with pytest.raises(_shared.ConnectorTokenError) as failed:
        _shared.ConnectorContext().token_info()
    assert failed.value.kind == "unavailable"


def test_context_not_ready_returns_none(monkeypatch):
    monkeypatch.delenv("OCTOPUS_INSTALLATION_ID", raising=False)
    with pytest.raises(_shared.ConnectorTokenError) as failed:
        _shared.ConnectorContext().token_info()
    assert failed.value.kind == "configuration"


def test_mark_needs_reconnect_posts_for_current_installation(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "tok")
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "i-1")
    cap = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        cap["url"], cap["json"] = url, json
        return httpx.Response(200, json={"disposition": "obsolete"})

    monkeypatch.setattr(_shared.httpx, "post", fake_post)
    ctx = _shared.ConnectorContext()
    assert ctx.mark_needs_reconnect("stamp") == "obsolete"
    assert cap["url"].endswith("/api/connectors/i-1/mark-needs-reconnect")
    assert cap["json"] == {"grant_stamp": "stamp"}


# --- GitHub tools ----------------------------------------------------------


@pytest.fixture
def authed(monkeypatch):
    """ctx with a token; reconnect calls recorded."""
    monkeypatch.setattr(gh.ctx, "token_info", lambda: {"access_token": "tok", "grant_stamp": "stamp"})
    recon: list[str] = []
    monkeypatch.setattr(
        gh.ctx, "mark_needs_reconnect", lambda stamp: recon.append(stamp) or "applied"
    )
    return recon


async def test_search_issues_projects(monkeypatch, authed):
    def handler(method, url, **kw):
        assert method == "GET" and url.endswith("/search/issues")
        return httpx.Response(
            200,
            json={
                "total_count": 1,
                "items": [
                    {
                        "repository_url": "https://api.github.com/repos/o/n",
                        "number": 5,
                        "title": "Bug",
                        "state": "open",
                        "html_url": "https://github.com/o/n/issues/5",
                    }
                ],
            }
        )

    patch_resource(monkeypatch, handler)
    out = await gh.search_issues(query="is:open", limit=10)
    assert '"repo": "o/n"' in out
    assert '"number": 5' in out
    assert '"is_pr": false' in out


async def test_get_file_decodes_base64(monkeypatch, authed):
    content = base64.b64encode(b"hello world").decode()
    patch_resource(
        monkeypatch,
        lambda m, u, **k: httpx.Response(200, json={"encoding": "base64", "content": content}),
    )
    assert await gh.get_file(repo="o/n", path="README.md") == "hello world"


async def test_get_file_directory_listing(monkeypatch, authed):
    patch_resource(
        monkeypatch,
        lambda m, u, **k: httpx.Response(
            200,
            json=[{"name": "a.py", "type": "file"}, {"name": "sub", "type": "dir"}]
        ),
    )
    out = await gh.get_file(repo="o/n", path="src")
    assert "a.py" in out and "sub" in out


async def test_get_file_truncates_large(monkeypatch, authed):
    content = base64.b64encode(b"A" * (_shared.MAX_RESULT_BYTES + 500)).decode()
    patch_resource(
        monkeypatch,
        lambda m, u, **k: httpx.Response(200, json={"encoding": "base64", "content": content}),
    )
    out = await gh.get_file(repo="o/n", path="big.txt")
    assert "truncated" in out


async def test_401_marks_reconnect(monkeypatch, authed):
    patch_resource(monkeypatch, lambda m, u, **k: httpx.Response(401))
    out = await gh.get_issue(repo="o/n", number=1)
    assert "reconnect" in out.lower()
    assert authed == ["stamp"]


async def test_retry_on_429_then_success(monkeypatch, authed):
    seq = [httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(200, json=[])]
    patch_resource(monkeypatch, lambda m, u, **k: seq.pop(0))
    out = await gh.list_repos()
    assert out == "[]"  # second attempt succeeded with an empty repo list


async def test_create_issue_writes(monkeypatch, authed):
    cap = {}

    def handler(method, url, **kw):
        cap["method"], cap["url"], cap["json"] = method, url, kw.get("json")
        return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/o/n/issues/7"})

    patch_resource(monkeypatch, handler)
    out = await gh.create_issue(repo="o/n", title="T", body="B")
    assert cap["method"] == "POST"
    assert cap["json"] == {"title": "T", "body": "B"}
    assert '"number": 7' in out


async def test_token_unavailable_returns_error(monkeypatch):
    def unavailable():
        raise _shared.ConnectorTokenError("unavailable", kind="temporary", code="transport")
    monkeypatch.setattr(gh.ctx, "token_info", unavailable)
    out = await gh.search_issues(query="x")
    assert "reconnect" in out.lower() or "unavailable" in out.lower()


_BAD_REPOS = [
    "", "owner", "owner/name/extra", "owner/../other", "../name",
    "owner/name?x=1", "owner/name#frag", "owner\\name", "owner/name\n", " /name",
]


@pytest.mark.parametrize("repo", _BAD_REPOS)
async def test_github_repo_tools_reject_malformed_repo_without_http(monkeypatch, authed, repo):
    called = []
    patch_resource(monkeypatch, lambda m, u, **kw: called.append((m, u)) or httpx.Response(200, json={}))
    assert (await gh.get_issue(repo=repo, number=1)).startswith("Error: repo must be")
    assert (await gh.get_pr(repo=repo, number=1)).startswith("Error: repo must be")
    assert (await gh.create_issue(repo=repo, title="T")).startswith("Error: repo must be")
    assert (await gh.comment(repo=repo, number=1, body="B")).startswith("Error: repo must be")
    assert called == []


async def test_github_repo_tools_percent_encode_segments_and_check_number(monkeypatch, authed):
    seen = []

    def handler(method, url, **kw):
        seen.append((method, url))
        if method == "POST" and url.endswith("/comments"):
            return httpx.Response(201, json={"id": 9, "html_url": "https://github.com/owner/re.po-s_1/issues/2#issuecomment-9"})
        if method == "POST":
            return httpx.Response(201, json={"number": 2, "html_url": "https://github.com/owner/re.po-s_1/issues/2"})
        return httpx.Response(200, json={"number": 2, "title": "T", "state": "open", "html_url": "https://github.com/owner/re.po-s_1/issues/2"})

    patch_resource(monkeypatch, handler)
    assert "Error:" in await gh.get_issue(repo="owner/re.po-s_1", number=0)
    assert "Error:" in await gh.get_pr(repo="owner/re.po-s_1", number=-1)
    assert "Error:" in await gh.comment(repo="owner/re.po-s_1", number=0, body="B")
    assert seen == []
    await gh.get_issue(repo="owner/re.po-s_1", number=2)
    await gh.get_pr(repo="owner/re.po-s_1", number=2)
    await gh.create_issue(repo="owner/re.po-s_1", title="T")
    await gh.comment(repo="owner/re.po-s_1", number=2, body="B")
    assert [u for _, u in seen] == [
        "https://api.github.com/repos/owner/re.po-s_1/issues/2",
        "https://api.github.com/repos/owner/re.po-s_1/pulls/2",
        "https://api.github.com/repos/owner/re.po-s_1/issues",
        "https://api.github.com/repos/owner/re.po-s_1/issues/2/comments",
    ]


async def test_github_api_rejects_absolute_url_path(monkeypatch, authed):
    called = []
    patch_resource(monkeypatch, lambda m, u, **kw: called.append(u) or httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="start with '/'"):
        await gh._gh("GET", "https://evil.example/steal", retry_safe=True, decode=lambda v: v)
    assert called == []
