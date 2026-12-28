"""Static App visibility and icon discovery shared with offline account import."""

import logging
import os
import re
from pathlib import Path, PurePosixPath

from .monitor.files import check_public_file, is_metrics_file

logger = logging.getLogger(__name__)


def resolve_within(app_dir: str, rel_path: str) -> str | None:
    """Resolve an app path, returning None for NUL bytes or an escape.

    Leading slashes are app-relative. Check containment after resolving
    parent components and symlinks. The static-file route uses 404 for
    paths that cannot be resolved inside the app.
    """
    if "\x00" in rel_path:
        return None
    base = os.path.realpath(app_dir)
    target = os.path.realpath(os.path.join(base, rel_path.lstrip("/")))
    if target != base and os.path.commonpath([base, target]) != base:
        return None
    return target


def resolve_static_path(app_dir: str, rel_path: str) -> str | None:
    """Check both names before using a static file or directory default."""
    if ".git" in PurePosixPath(rel_path).parts:
        return None
    target = resolve_within(app_dir, rel_path)
    if target is None or ".git" in Path(os.path.relpath(target, os.path.realpath(app_dir))).parts:
        return None
    if os.path.isfile(target) and (not os.access(target, os.R_OK, effective_ids=True) or is_metrics_file(Path(target))):
        return None
    return target


# Icon discovery (feature request: "let an Application supply its own icon").
#
# Two sources, because neither alone covers how apps actually ship a logo:
# a conventional file at the root (what `compose_build_prompt` now asks agents
# to write), and the `<link rel="icon">` the app already declares in its own
# entry point. Real apps overwhelmingly do the second — one points at a file in
# a subdirectory, another inlines a `data:` SVG — and a convention-only
# implementation would light up neither.
_ICON_CANDIDATES = (
    "icon.svg",
    "icon.png",
    "favicon.svg",
    "favicon.png",
    "apple-touch-icon.png",
    "favicon.ico",
)

# A file this big isn't a sidebar icon. Skipping it keeps a stray large asset
# from being fetched on every render.
_MAX_ICON_BYTES = 512 * 1024

# A `data:` icon is stored inline on the row and shipped in every API response,
# so it has to stay small. A real inline SVG favicon is well under a kilobyte.
_MAX_DATA_ICON_CHARS = 64 * 1024

_ICON_LINK_RE = re.compile(
    r"""<link\b[^>]*\brel\s*=\s*["'][^"']*\bicon\b[^"']*["'][^>]*>""",
    re.IGNORECASE,
)
# Capture the opening quote and stop only at the MATCHING one: a data: URI
# routinely contains the other quote character (`<svg xmlns='…'>` inside a
# double-quoted href), and a naive [^"']+ truncates it mid-payload.
_HREF_RE = re.compile(r"""\bhref\s*=\s*(["'])(.*?)\1""", re.IGNORECASE | re.DOTALL)


def _usable_icon_file(app_dir: str, rel_path: str) -> str | None:
    """`rel_path` if it's a sane icon file inside `app_dir`, else None.

    Goes through `resolve_static_path`, so escapes and Git metadata are
    rejected exactly as they are for the static route — an icon is just another
    file the app asked us to serve.
    """
    target = resolve_static_path(app_dir, rel_path)
    if target is None or not os.path.isfile(target):
        return None
    try:
        if os.path.getsize(target) > _MAX_ICON_BYTES:
            logger.info("icon candidate %s is too large; skipping", rel_path)
            return None
    except OSError:
        return None
    return rel_path.lstrip("/")


def discover_icon_src(app_dir: str, entrypoint: str) -> str | None:
    """What the UI should put in an `<img src>` for this app, or None.

    Returns either a path relative to the app directory (served through
    `/apps/{id}/…`) or a `data:` URI to use verbatim. Server-owned: callers
    never pass this in, so a rebuild can refresh it and a deleted icon clears
    it, without ever touching the emoji a user typed.
    """
    for candidate in _ICON_CANDIDATES:
        found = _usable_icon_file(app_dir, candidate)
        if found:
            return found

    return entry_icon_src(app_dir, entrypoint)


def entry_icon_src(app_dir: str, entrypoint: str) -> str | None:
    """Read the icon declaration from the current public page."""
    entry = resolve_static_path(app_dir, entrypoint)
    if entry is None:
        return None
    try:
        # Pin without opening a substituted FIFO or device for reading.
        fd = os.open(entry, os.O_PATH | os.O_NOFOLLOW)
        try:
            check_public_file(Path(entry), fd)
            with open(f"/proc/self/fd/{fd}", encoding="utf-8", errors="replace") as fh:
                head = fh.read(64 * 1024)
        finally:
            os.close(fd)
    except OSError:
        return None

    for tag in _ICON_LINK_RE.findall(head):
        match = _HREF_RE.search(tag)
        if not match:
            continue
        href = match.group(2).strip()
        if not href:
            continue
        low = href.lower()
        if low.startswith("data:"):
            # Inline SVG/PNG favicons are common and are the app's real mark.
            # Rendered through <img src>, so scripts inside an SVG don't run.
            if not low.startswith("data:image/"):
                continue
            if len(href) > _MAX_DATA_ICON_CHARS:
                logger.info("inline icon for %s is too large; skipping", app_dir)
                continue
            return href
        if "://" in low or low.startswith("//"):
            continue  # remote icon: not ours to serve, and not always reachable
        found = _usable_icon_file(app_dir, href.split("?")[0].split("#")[0])
        if found:
            return found
    return None


def entry_available(app_dir: str, entrypoint: str) -> bool:
    path = resolve_static_path(app_dir, entrypoint)
    return path is not None and os.path.isfile(path)
