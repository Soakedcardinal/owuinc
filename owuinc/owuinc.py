"""
title: owuinc
author: Soakedcardinal
git_url: https://github.com/soakedcardinal/owuinc
description: Manage files, tasks, and calendars via WebDAV and CalDAV.
requirements: caldav>=3.3.1,icalendar>=7.3.0,aiowebdav2>=0.6.2,pydantic>=2,tiktoken>=0.13,aiohttp>=3.13,python-dateutil>=2.9
version: 4.2.1
license: MIT
"""

import asyncio
import fnmatch
import functools
import inspect
import logging
import os
import re
import time
import urllib.parse
import uuid
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from typing import Any, Callable
from zoneinfo import ZoneInfo

import tiktoken
from aiohttp import ClientTimeout
from aiowebdav2 import Client as WebDAVClient
from aiowebdav2.client import ClientOptions
from aiowebdav2.exceptions import (
    ConnectionExceptionError,
    NoConnectionError,
    RemoteResourceNotFoundError,
    ResponseErrorCodeError,
)
from aiowebdav2.models import PropertyRequest
from caldav.aio import get_async_davclient
from caldav.lib.error import NotFoundError
from dateutil.rrule import rrule, rruleset, rrulestr
from icalendar import Alarm, Component, Event, vRecur
from pydantic import BaseModel, Field

# tiktoken ships with OpenWebUI, so the encoder is always available here.
_tokenizer = tiktoken.get_encoding("cl100k_base")

# Per-process caches; every entry is dropped whenever any request 404s, so a
# renamed/deleted sandbox or calendar can never stay stale beyond one call.
_SANDBOX_VERIFIED: set[tuple[str, str, str]] = set()
_CALENDAR_URL_CACHE: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}
_CALENDAR_CACHE_TTL_S = 60.0
_GREP_CONCURRENCY = 5
_GREP_SEARCH_TIMEOUT_S = 5.0
_GETETAG_REQ = PropertyRequest(name="getetag", namespace="DAV:")
_BINARY_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".bmp",
        ".webp",
        ".ico",
        ".tif",
        ".tiff",
        ".pdf",
        ".zip",
        ".gz",
        ".bz2",
        ".xz",
        ".tar",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".class",
        ".pyc",
        ".o",
        ".a",
        ".mp3",
        ".mp4",
        ".avi",
        ".mov",
        ".mkv",
        ".webm",
        ".ogg",
        ".wav",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".odt",
        ".ods",
        ".odp",
        ".sqlite",
        ".db",
    }
)


def _count_tokens(text: str) -> int:
    """Count tokens using tiktoken's cl100k_base encoder."""
    return len(_tokenizer.encode(text))


# ============================================================
# PATTERN CONSTANTS
# ============================================================

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_URL_RE = re.compile(r"https?://\S+")
# aiowebdav2 PROPFINDs a path as a collection ("<path>/"), so a missing target
# comes back as "Remote resource: missing.txt/ not found". That slash belongs to
# the request, not to the path the caller asked about, so it is dropped.
_TRAILING_SLASH_404_RE = re.compile(r"(\S[^/\s])/(?=\s+not found\b)")
# Nextcloud's WebDAV file root, so full server paths never surface in errors.
_WEBDAV_FILES_RE = re.compile(r"/remote\.php/dav/files/[^/\s]+(?:/[^/\s]*)*")
_CONNECTION_EXC = (
    ConnectionExceptionError,
    NoConnectionError,
    ConnectionError,
    TimeoutError,
)

# Client timeouts are their own failure class, not a plain connection error:
# the request may have completed on the server even though the client gave
# up waiting, so a timed-out write can have been applied and a blind retry
# would double-apply it. caldav.aio's HTTP backends surface timeouts as
# niquests.exceptions.Timeout (default backend) or httpx.TimeoutException.
_TIMEOUT_EXC: tuple[type[BaseException], ...] = (TimeoutError,)
try:
    from niquests.exceptions import Timeout as _NiquestsTimeout

    _TIMEOUT_EXC = _TIMEOUT_EXC + (_NiquestsTimeout,)
except ImportError:
    try:
        from httpx import (  # type: ignore[import-not-found]
            TimeoutException as _HttpxTimeout,
        )

        _TIMEOUT_EXC = _TIMEOUT_EXC + (_HttpxTimeout,)
    except ImportError:
        pass


# ============================================================
# SANITIZATION & ERROR REPORTING
# ============================================================


def _sanitize(msg: str, secrets: tuple[str, ...] = ()) -> str:
    """Clean error messages: strip URLs, UUIDs, WebDAV paths and request artifacts.

    Literal credential values in `secrets` are redacted first so they never
    surface verbatim in tool output or logs (aiohttp auth errors can echo
    configured credentials).
    """
    for secret in secrets:
        if secret:
            msg = msg.replace(secret, "<redacted>")
    msg = _URL_RE.sub("<url>", msg)
    msg = _UUID_RE.sub("<uuid>", msg)
    msg = _WEBDAV_FILES_RE.sub("<path>", msg)
    msg = _TRAILING_SLASH_404_RE.sub(r"\1", msg)
    return msg


_LIST_NOUNS = {
    "ls": "entries",
    "find": "hits",
    "tasks": "tasks",
    "task_lists": "lists",
    "calendar_events": "events",
    "calendars": "calendars",
}


def _fmt_tokens(n: int) -> str:
    """Compact token count: 940t / 1.3kt / 2.4Mt."""
    if n < 1000:
        return f"{n}t"
    if n < 1_000_000:
        s = f"{n / 1000:.1f}kt"
        return s.replace(".0k", "k")
    return f"{n / 1_000_000:.1f}Mt"


def _fmt_bytes(n: int) -> str:
    """Compact byte count: 214B / 12.4KB / 1.8MB."""
    if n < 1000:
        return f"{n}B"
    if n < 1_000_000:
        return f"{n / 1000:.1f}KB"
    return f"{n / 1_000_000:.1f}MB"


def _fmt_elapsed(seconds: float) -> str:
    """Compact duration: 38ms / 0.4s / 12.3s / 1m05s."""
    if seconds < 1:
        return f"{round(seconds * 1000)}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m{round(seconds % 60):02d}s"


def _message_text(message: dict) -> str:
    """Text content of one chat message, for token counting."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    else:
        text = ""
    tool_calls = message.get("toolCalls") or message.get("tool_calls")
    if isinstance(tool_calls, list):
        text += "\n".join(
            str(tc.get("function", {}).get("arguments", ""))
            for tc in tool_calls
            if isinstance(tc, dict)
        )
    return text


def _prompt_tokens(messages: list) -> int:
    """Token count of the full outgoing prompt (all messages)."""
    return _count_tokens(
        "\n".join(_message_text(m) for m in messages if isinstance(m, dict))
    )


def _ctx_tag(messages: list) -> str:
    """'ctx 5.1kt' — prompt size the call was made against."""
    return f"ctx {_fmt_tokens(_prompt_tokens(messages))}"


def _cmd_str(op: str, kwargs: dict) -> str:
    """Bash-style command rendering of the call, without result stats."""
    if op == "cat":
        path = kwargs.get("path", "")
        lines = ""
        if kwargs.get("offset") is not None:
            lines = f" -o {kwargs['offset']}"
            if kwargs.get("limit") is not None:
                lines += f" -l {kwargs['limit']}"
        return f"cat{lines} {path}"

    if op in ("write", "append"):
        return f"{op} {kwargs.get('path', '')}"

    if op == "edit":
        return f"edit {kwargs.get('path', '')}"

    if op == "mkdir":
        return f"mkdir -p {kwargs.get('path', '')}"

    if op == "ls":
        path = kwargs.get("path") or "."
        flags = " -la" if kwargs.get("detail") else ""
        return f"ls{flags} {path}"

    if op == "find":
        pattern = kwargs.get("pattern", "")
        path = kwargs.get("path")
        loc = f" {path}" if path else ""
        return f"find {pattern}{loc}"

    if op == "grep":
        pattern = kwargs.get("pattern", "")
        path = kwargs.get("path")
        include = kwargs.get("include")
        inc = f" --include={include}" if include else ""
        loc = f" {path}" if path else ""
        return f"grep -r{inc} '{pattern}'{loc}"

    if op == "stat":
        return f"stat {kwargs.get('path', '')}"

    if op == "rm":
        paths = kwargs.get("paths", [])
        paths_str = " ".join(paths) if isinstance(paths, list) else str(paths)
        return f"rm -rf {paths_str}"

    if op in ("mv", "cp"):
        flag = " -r" if op == "cp" else ""
        src, dst = kwargs.get("src", ""), kwargs.get("dst", "")
        return f"{op}{flag} {src} {dst}"

    if op in ("tasks", "calendar_events"):
        name = kwargs.get("list_name") if op == "tasks" else kwargs.get("calendar_name")
        return f"{op} {name or '(default)'}"

    if op in (
        "add_task",
        "edit_task",
        "complete_task",
        "delete_task",
        "edit_calendar_event",
        "delete_calendar_event",
    ):
        target = kwargs.get("summary") or kwargs.get("uid") or "(unknown)"
        name = kwargs.get("list_name") if "task" in op else kwargs.get("calendar_name")
        return f"{op} '{target}' {name or '(default)'}"

    if op == "create_calendar_event":
        summary = kwargs.get("summary", "")
        cal = kwargs.get("calendar_name") or "(default)"
        return f"create_event '{summary}' {cal}"

    return op


def _result_stats(op: str, kwargs: dict, data) -> list[str]:
    """Result-content segments: tokens, lines, bytes, counts."""
    stats: list[str] = []
    if data is None:
        return stats
    if op == "cat" and isinstance(data, str):
        if data:
            stats.append(_fmt_tokens(_count_tokens(data)))
            stats.append(f"{data.count(chr(10)) + 1}ln")
            stats.append(_fmt_bytes(len(data.encode("utf-8"))))
        return stats
    if op == "grep" and isinstance(data, dict):
        matches = data.get("matches")
        if isinstance(matches, list):
            stats.append(f"{len(matches)} matches")
            if matches:
                stats.append(
                    _fmt_tokens(_count_tokens("\n".join(str(m) for m in matches)))
                )
        if data.get("truncated"):
            stats.append("truncated")
        return stats
    if op == "rm" and isinstance(data, list):
        stats.append(f"{len(data)} deleted")
        failed = sum(
            1 for d in data if isinstance(d, dict) and d.get("result") == "False"
        )
        if failed:
            stats.append(f"{failed} failed")
        return stats
    if isinstance(data, dict) and isinstance(data.get("size_bytes"), int):
        stats.append(_fmt_bytes(data["size_bytes"]))
        return stats
    if isinstance(data, list) and data:
        stats.append(f"{len(data)} {_LIST_NOUNS.get(op, 'items')}")
        combined = "\n".join(
            (
                str(item["summary"])
                if isinstance(item, dict) and item.get("summary")
                else str(item)
            )
            for item in data
        )
        if combined.strip():
            stats.append(_fmt_tokens(_count_tokens(combined)))
    return stats


def _format_status(
    op: str,
    kwargs: dict,
    response: dict,
    elapsed: float | None = None,
    messages: list | None = None,
) -> str:
    """One dense status line: `cmd ▸ stats · 38ms · ctx 5.1kt`."""
    if response.get("result") == "False":
        stats = [f"✗ {_cmd_str(op, kwargs)}", str(response.get("details", "error"))]
    else:
        stats = [
            _cmd_str(op, kwargs),
            *_result_stats(op, kwargs, response.get("data")),
        ]
    if elapsed is not None:
        stats.append(_fmt_elapsed(elapsed))
    if messages:
        stats.append(_ctx_tag(messages))
    return " · ".join(str(s) for s in stats if s)


async def _emit(emitter, event: dict):
    """Emit an event through the OpenWebUI event emitter (best effort)."""
    if not emitter:
        return
    try:
        await emitter(event)
    except Exception:
        pass


def _merge_user_valves(admin, user, user_valves_cls):
    """Overlay per-user valves onto the admin-configured instance valves.

    A user valve wins only when it differs from the UserValves schema
    default: a user who has configured nothing (or set only, say, their
    credentials) keeps every admin-set value for the untouched fields. The
    one tradeoff is that a user cannot set a field *to* the schema default
    in order to override an admin-configured value. Fields that exist only
    on Valves (the connection layer and policy valves) are never
    overridable: keys outside the UserValves schema are ignored, even in a
    forged __user__ dict.

    The merged valves are returned as a new instance; `admin` is never
    mutated, and the Tools instance's own valve state is untouched.
    """
    if user is None or user_valves_cls is None:
        return admin
    data = user.model_dump() if isinstance(user, BaseModel) else dict(user)
    if not hasattr(type(admin), "model_fields"):
        return admin
    overrides = {
        key: data[key]
        for key, field in user_valves_cls.model_fields.items()
        if key in type(admin).model_fields
        and key in data
        and data[key] != field.default
    }
    if not overrides:
        logging.getLogger("owuinc").warning(
            "merge: user_valves received with 0 overrides (keys=%s)",
            sorted(data.keys()),
        )
        return admin
    merged = admin.model_dump()
    merged.update(overrides)
    logging.getLogger("owuinc").warning(
        "merge: overrides=%s webdav_user_len=%d",
        sorted(overrides.keys()),
        len(merged.get("WEBDAV_USERNAME") or ""),
    )
    return type(admin)(**merged)


def _invalidate_caches(valves) -> None:
    """Drop per-process cache entries for this user's server."""
    if valves is None:
        return
    base = getattr(valves, "NEXTCLOUD_BASE_URL", "")
    _CALENDAR_URL_CACHE.pop((base, getattr(valves, "NEXTCLOUD_USERNAME", "")), None)
    try:
        sandbox = _normalize_sandbox_dir(getattr(valves, "SANDBOX_DIR", ""))
    except ValueError:
        # An escaping value is rejected everywhere else; drop anything this
        # user has ever verified rather than leaving a stale entry behind.
        user = getattr(valves, "WEBDAV_USERNAME", "")
        for key in [k for k in _SANDBOX_VERIFIED if k[:2] == (base, user)]:
            _SANDBOX_VERIFIED.discard(key)
        return
    _SANDBOX_VERIFIED.discard((base, getattr(valves, "WEBDAV_USERNAME", ""), sandbox))


# ============================================================
# ERROR-WRAPPING DECORATORS
# ============================================================


def _safe(func: Callable) -> Callable:
    """Unified decorator: catches ALL exceptions, returns dict, never raises.

    - Emits detailed status events with args + results to UI.
    - Connection/timeout errors return "connection error" plus the exception type.
    - All other exceptions surface sanitized str(e) for actionable diagnostics.
    """

    @functools.wraps(func)
    async def wrapper(*args, **kwargs) -> dict:
        op = func.__name__

        valves = None
        if args and hasattr(args[0], "valves"):
            # Per-request reassignment, matching how OpenWebUI itself sets
            # module.valves from the DB before each tool call: the merged
            # valves must be visible to the tool method body and its client
            # factories, which read self.valves directly.
            valves = _merge_user_valves(
                args[0].valves,
                (
                    kwargs.get("__user__", {}).get("valves")
                    if isinstance(kwargs.get("__user__"), dict)
                    else None
                ),
                (
                    type(args[0]).UserValves
                    if hasattr(type(args[0]), "UserValves")
                    else None
                ),
            )
            args[0].valves = valves
        emitter = kwargs.get("__event_emitter__")
        messages = kwargs.get("__messages__")
        if not isinstance(messages, list):
            messages = None
        t0 = time.perf_counter()

        secrets: tuple[str, ...] = ()
        if valves is not None:
            secrets = tuple(
                s
                for s in (
                    getattr(valves, "NEXTCLOUD_APP_PASSWORD", ""),
                    getattr(valves, "NEXTCLOUD_USERNAME", ""),
                )
                if s
            )

        try:
            result = func(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            response = {"result": "True"}
            if result is not None:
                response["data"] = result

            desc = _format_status(
                op,
                kwargs,
                response,
                elapsed=time.perf_counter() - t0,
                messages=messages,
            )
            await _emit(
                emitter,
                {
                    "type": "status",
                    "data": {
                        "description": desc,
                        "done": True,
                    },
                },
            )
            return response

        except Exception as e:
            if isinstance(e, (RemoteResourceNotFoundError, NotFoundError)):
                _invalidate_caches(valves)
            if isinstance(e, _TIMEOUT_EXC):
                details = (
                    _sanitize(str(e), secrets) or _sanitize(type(e).__name__, secrets)
                ) + (
                    " — the request may still have completed on the server; "
                    "verify before retrying"
                )
            elif isinstance(e, _CONNECTION_EXC):
                details = f"connection error ({type(e).__name__})"
            else:
                details = _sanitize(str(e), secrets) or _sanitize(
                    type(e).__name__, secrets
                )

            await _emit(
                emitter,
                {
                    "type": "status",
                    "data": {
                        "description": _format_status(
                            op,
                            kwargs,
                            {"result": "False", "details": details},
                            elapsed=time.perf_counter() - t0,
                            messages=messages,
                        ),
                        "done": True,
                    },
                },
            )

            if isinstance(e, _CONNECTION_EXC):
                await _emit(
                    emitter,
                    {
                        "type": "notification",
                        "data": {"content": f"{op}: connection error"},
                    },
                )

            return {"result": "False", "details": details}

    return wrapper


def caldav_safe(func: Callable) -> Callable:
    return _safe(func)


def webdav_safe(func: Callable) -> Callable:
    return _safe(func)


# ============================================================
# ReDoS PROTECTION
# ============================================================


def _regex_line_hits(pattern: re.Pattern, content: str) -> list[tuple[int, str]]:
    return [
        (num, line)
        for num, line in enumerate(content.splitlines(), start=1)
        if pattern.search(line)
    ]


def _expand_braces(pattern: str) -> list[str]:
    """Expand brace groups in a glob: '*.{py,js}' -> ['*.py', '*.js'].

    Multiple groups per pattern work; nesting is not supported.
    """
    start = pattern.find("{")
    if start == -1:
        return [pattern]
    end = pattern.find("}", start + 1)
    if end == -1:
        return [pattern]
    prefix, suffix = pattern[:start], pattern[end + 1 :]
    out: list[str] = []
    for alt in pattern[start + 1 : end].split(","):
        out.extend(_expand_braces(prefix + alt + suffix))
    return out


def _glob_match(rel_path: str, pattern: str) -> bool:
    """Match a search-dir-relative path against a glob pattern.

    A pattern without '/' matches the basename at any depth ('*.py' finds
    everything). '**/' spans directories; '*' and '?' never cross '/'.
    """
    if "/" not in pattern:
        return fnmatch.fnmatch(os.path.basename(rel_path), pattern)
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            if i == 0 or pattern[i - 1] == "/":
                parts.append("(?:.*/)?")
            else:
                # 'a**/b': the globstar is glued to a name, so it is not a
                # segment boundary — the separator slash is mandatory and
                # must not vanish (that would make the pattern match 'ab').
                parts.append(".*")
                parts.append("/")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                parts.append(re.escape("["))
                i += 1
            else:
                cls = pattern[i + 1 : end]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                parts.append("[" + cls + "]")
                i = end + 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.match("^" + "".join(parts) + "$", rel_path) is not None


def _check_redos_risk(pattern: str) -> None:
    """Raise ValueError if pattern contains nested quantifiers that can cause ReDoS."""
    try:
        from re import _parser as re_parser  # type: ignore[attr-defined]
        from re._constants import _NamedIntConstant  # type: ignore[attr-defined, import-not-found]
    except ImportError:
        # Private stdlib modules moved/renamed: degrade to a length cap.
        if len(pattern) > 500:
            raise ValueError("pattern too long for safe ReDoS analysis")
        return

    def _token_name(t):
        return t.name if isinstance(t, _NamedIntConstant) else str(t)

    # flags must match the caller's re.compile(pattern): parsing with
    # re.VERBOSE strips whitespace/#-comments, validating a different
    # pattern than the one that actually runs.
    parsed = list(re_parser.parse(pattern, 0))
    _Q = {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}

    def _has_nested(tokens, inside_q=False):
        for tt, tv in tokens:
            tn = _token_name(tt)
            if tn in _Q:
                if inside_q:
                    return True
                if _has_nested(tv[2], inside_q=True):
                    return True
            elif tn == "SUBPATTERN":
                if _has_nested(tv[3], inside_q):
                    return True
            elif tn == "BRANCH":
                for branch in tv[1]:
                    if _has_nested(branch, inside_q):
                        return True
        return False

    if _has_nested(parsed):
        raise ValueError("nested quantifiers are not allowed")


# ============================================================
# PATH HELPERS
# ============================================================


def _webdav_path(p: str) -> str:
    """Ensure path has leading / for aiowebdav2."""
    return p if p.startswith("/") else "/" + p


def _strip_leading_slash(p: str) -> str:
    """Strip leading / from aiowebdav2 paths to match webdavclient3 format."""
    return p.lstrip("/") if p else p


def _normalize_sandbox_dir(raw: str) -> str:
    """Normalize the SANDBOX_DIR valve value for path prefixing.

    Strips surrounding whitespace, collapses dot segments and redundant
    slashes, and drops the leading slash (the valve docs already call it
    optional). Values that name the Nextcloud root ("", ".", "/", "./",
    "/./", ...) normalize to "" — the single "no sandbox" representation —
    so root access yields clean "/file.txt" paths instead of "./"-segment
    URLs whose resolution depends on the WebDAV server's dot-segment
    handling.

    The OpenWebUI valve UI renders plain-string valves as a required text
    field, so a blank value cannot be saved from there; and the "Default"
    button resets to the pydantic default ("owuinc"), not the root. "." is
    therefore the UI-reachable way to select the root and is treated
    identically to an empty value.

    Values containing a '..' segment are rejected before collapsing: the
    prefix is admin-set, but validate_path only checks the user path, never
    the prefix, so '../evil' would point WebDAV requests outside the files
    root. 'owuinc/..' is rejected too, so it cannot silently normalize to
    the root sandbox.
    """
    value = str(raw or "").strip()
    if any(seg == ".." for seg in value.split("/")):
        raise ValueError(
            f"SANDBOX_DIR {raw!r} contains '..': traversal outside the files root is not allowed"
        )
    value = os.path.normpath(value).strip("/")
    if value in ("", "."):
        return ""
    return value


def validate_path(path, valves):
    """Validate and normalize file paths for WebDAV operations.

    SECURITY MODEL:
    - All operations are confined to SANDBOX_DIR (e.g., "owuinc/")
    - Path traversal ("..") is explicitly blocked
    - Absolute paths ("/etc/passwd") are stripped and treated as relative
      to sandbox root ("/etc/passwd" -> "owuinc/etc/passwd")

    NOTE: SANDBOX_DIR is auto-created on first use if it doesn't exist.
    A SANDBOX_DIR of "" or "." means the Nextcloud root: the prefix is
    "/" and no directory is created.

    Args:
        path: User-provided path (can be relative, absolute, or empty)
        valves: Configuration object with SANDBOX_DIR setting

    Returns:
        Full WebDAV path prefixed with sandbox directory
        (e.g., "owuinc/Documents/file.py")

    Raises:
        Exception: If path contains traversal attempts ("..")

    Examples:
        validate_path("", valves)         # -> "owuinc/"
        validate_path(".", valves)        # -> "owuinc/"
        validate_path("/", valves)        # -> "owuinc/"
        validate_path("Documents/", valves)  # -> "owuinc/Documents/"
        validate_path("/etc", valves)     # -> "owuinc/etc" (strips leading /)
        validate_path("../etc", valves)   # -> Exception (traversal blocked)
    """
    prefix = _normalize_sandbox_dir(valves.SANDBOX_DIR) + "/"

    if not path:
        return prefix

    path = path.strip()

    # Iteratively decode URL encoding to catch multi-layer attacks.
    prev = None
    while prev != path:
        prev = path
        path = urllib.parse.unquote(path)

    # Only actual parent-directory SEGMENTS traverse; names like "..hidden"
    # or "a..b" are legitimate filenames.
    if any(seg == ".." for seg in path.split("/")):
        raise Exception("Invalid Path: traversal not allowed")

    if any(ord(c) < 32 for c in path):
        raise Exception("Invalid Path: control characters not allowed")

    if path in ("", ".", "/"):
        return prefix

    if path.startswith("/"):
        path = path.lstrip("/")

    full_path = prefix + os.path.normpath(path)
    if full_path.startswith(prefix):
        return full_path

    raise Exception("Invalid Path: outside sandbox.")


# ============================================================
# REMINDER PARSING
# ============================================================


def parse_reminders(reminders: list | None = None) -> list:
    """Parse reminder strings like '15min', '1h', '3d', '2w' into dicts.

    Units can compound ('1w3d', '1 hour 30min') and use fractions ('2.5
    weeks'); the total is summed in minutes and kept integral when it is
    one. Every digit must pair with a unit, so bare numbers, unknown units
    and unattached digits still raise.
    """
    if not reminders:
        return []

    parsed = []
    for r in reminders:
        r = str(r).strip().lower()
        if r in ("0", "0min", "0 min"):
            parsed.append({"minutes": 0, "action": "DISPLAY"})
            continue

        minutes = 0.0
        covered: set[int] = set()
        for m in _REMINDER_TOKEN.finditer(r):
            unit_minutes = _REMINDER_UNIT_MINUTES.get(m.group(2))
            if unit_minutes is None:
                raise ValueError(f"unrecognized reminder format: {r!r}")
            minutes += float(m.group(1)) * unit_minutes
            covered.update(range(m.start(), m.end()))
        # Every non-space character must belong to a number+unit token, so
        # bare numbers ('15'), unknown units ('15sec', 'PT15M') and digits
        # without a unit ('2w3') are rejected instead of silently dropped.
        if not covered or any(
            not r[i].isspace() for i in range(len(r)) if i not in covered
        ):
            raise ValueError(f"unrecognized reminder format: {r!r}")
        whole = int(minutes)
        parsed.append(
            {"minutes": whole if whole == minutes else minutes, "action": "DISPLAY"}
        )
    return parsed


# One number+unit token; a unit word must follow every number, so '15' and
# 'PT15M' (unit 'm') are rejected rather than silently read as minutes.
_REMINDER_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)")

_REMINDER_UNIT_MINUTES = {
    "min": 1,
    "mins": 1,
    "minute": 1,
    "minutes": 1,
    "h": 60,
    "hr": 60,
    "hrs": 60,
    "hour": 60,
    "hours": 60,
    "d": 1440,
    "day": 1440,
    "days": 1440,
    "w": 10080,
    "wk": 10080,
    "wks": 10080,
    "week": 10080,
    "weeks": 10080,
}


def _as_date_only(value: object) -> date | None:
    """Return the value if it's a plain date (all-day), else None."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return None


def _parse_rrule(rrule: str) -> vRecur:
    """Parse and validate an RRULE string into an icalendar vRecur value.

    Not optional: Component.add("rrule", <str>) calls vRecur(<str>), which is a
    CaselessDict and raises on a string; and a raw assignment
    (component["rrule"] = "FREQ=WEEKLY;BYDAY=MO") serializes through vText,
    which escapes the separators and writes 'FREQ=WEEKLY\\;BYDAY=MO'.
    """
    text = rrule.strip()
    if text.upper().startswith("RRULE:"):
        text = text.split(":", 1)[1].strip()
    if not text:
        raise ValueError("empty RRULE")
    try:
        parsed = vRecur.from_ical(text)
    except Exception as e:
        raise ValueError(f"invalid RRULE: {e}") from None
    if not any(k.upper() == "FREQ" for k in parsed):
        raise ValueError("RRULE must contain FREQ (e.g. 'FREQ=WEEKLY;BYDAY=MO')")
    try:
        # dateutil catches semantically broken rules that parse fine as key=value.
        rrulestr(text, dtstart=datetime.now(timezone.utc))
    except Exception as e:
        raise ValueError(f"invalid RRULE: {e}") from None
    return parsed


def _resolve_timezone(user: dict | None, default: str = "UTC") -> ZoneInfo:
    """Timezone from OpenWebUI's __user__, falling back to default.

    OpenWebUI may omit __user__ entirely or lack the "timezone" key (e.g.
    API-key access without OAuth), and __user__["timezone"] then raised
    KeyError, which surfaced as the useless error "'timezone'".
    """
    name = (user or {}).get("timezone") or default or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def _parse_date_loose(value: str, tz: ZoneInfo) -> date:
    """Parse an ISO date or datetime string into the user's date part.

    A plain date passes through; a datetime is read in the user's timezone,
    so an offset-stamped value (e.g. a UTC-stamped datetime derived from a
    stored midnight-crossing due date) yields the user's local date rather
    than the value's own.
    """
    try:
        return date.fromisoformat(value)
    except ValueError:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(tz).date() if dt.tzinfo else dt.date()


def _task_due_matches(due_prop, want: date, tz: ZoneInfo) -> bool:
    """True if a task's DUE property falls on the given date, read in tz."""
    if due_prop is None:
        return False
    dt = due_prop.dt
    if isinstance(dt, datetime):
        # A stored midnight-crossing datetime (UTC 00:30 is 17:30 the day
        # before in a tz behind UTC) reads as the user's local date,
        # matching how the user's hint date was parsed.
        if dt.tzinfo:
            dt = dt.astimezone(tz)
        return dt.date() == want
    return dt == want


def _event_starts_on(dtstart_prop, want: date, tz: ZoneInfo) -> bool:
    """True if an event's DTSTART falls on the given date, read in tz."""
    if dtstart_prop is None:
        return False
    dt = dtstart_prop.dt
    if isinstance(dt, datetime):
        if dt.tzinfo:
            dt = dt.astimezone(tz)
        return dt.date() == want
    return dt == want


def _get_parent_uid(component) -> str | None:
    """Parent UID from a component's RELATED-TO properties, or None.

    RELATED-TO may occur several times (single value or list). A missing
    RELTYPE parameter means PARENT per RFC 5545; CHILD reverse-relations
    added by caldav's _handle_reverse_relations are ignored.
    """
    rel = component.get("related-to")
    if rel is None:
        return None
    for r in rel if isinstance(rel, list) else [rel]:
        if str(r.params.get("RELTYPE", "PARENT")).upper() == "PARENT":
            return str(r)
    return None


def _to_aware(value: date | datetime, tz: ZoneInfo) -> datetime:
    """Coerce an iCal date/datetime value to an aware datetime in tz."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time(), tzinfo=tz)
    if value.tzinfo is None:
        return value.replace(tzinfo=tz)
    return value


def _expand_occurrences(
    rrule_str: str,
    dtstart: datetime,
    window_start: datetime,
    window_end: datetime,
    exdates: list[datetime] | None = None,
    overrides: dict[datetime, datetime | None] | None = None,
) -> list[tuple[datetime, datetime | None]]:
    """Occurrence starts of a recurring series inside [window_start, window_end].

    Returns (start, replaced_instance) tuples sorted by start; replaced_instance
    is the original instance start when an override applied, else None.
    dtstart/window bounds must be aware datetimes. EXDATE instances are dropped;
    overrides maps RECURRENCE-ID instance starts to their new start, or None
    when the instance was cancelled. An occurrence beginning exactly at
    window_start is included.
    """
    rset = rruleset()
    rule = rrulestr(rrule_str, dtstart=dtstart)
    if not isinstance(rule, rrule):
        raise ValueError("unsupported RRULE value")
    rset.rrule(rule)
    for ex in exdates or []:
        rset.exdate(ex)
    ov = overrides or {}

    result: list[tuple[datetime, datetime | None]] = []
    seen: set[datetime] = set()
    for start in rset.between(window_start, window_end, inc=True):
        replaced = None
        if start in ov:
            new = ov[start]
            if new is None:
                continue
            start, replaced = new, start
            if not (window_start <= start <= window_end):
                continue
        if start in seen:
            continue
        seen.add(start)
        result.append((start, replaced))
    for orig, new in ov.items():
        # Override moved an instance from outside the window into it.
        if new is not None and new not in seen and window_start <= new <= window_end:
            seen.add(new)
            result.append((new, orig))
    result.sort(key=lambda item: item[0])
    return result


def _render_recurring_series(
    comp: Component,
    siblings: list[Component],
    tz: ZoneInfo,
    window_start: datetime,
    window_end: datetime,
    base: dict,
) -> list[dict]:
    """Render every in-window occurrence of a recurring master series.

    `siblings` is the master's uid group as raw components (the master plus
    any RECURRENCE-ID override components). EXDATE values and override
    RECURRENCE-IDs are matched by absolute instant, so a server that
    serializes them with a different TZID — or floating vs aware — than the
    master's DTSTART still lines them up against the generated occurrences.
    """
    dtstart_val = comp.get("dtstart")
    dtend_val = comp.get("dtend")
    if dtstart_val is None:
        return []  # RRULE without DTSTART is malformed; skip
    rrule_raw = comp["rrule"].to_ical()
    rrule_value = (
        rrule_raw.decode("utf-8") if isinstance(rrule_raw, bytes) else str(rrule_raw)
    )
    duration = dtend_val.dt - dtstart_val.dt if dtend_val else timedelta(hours=1)
    master_start = _to_aware(dtstart_val.dt, tz)

    exdates: list[datetime] = []
    ex = comp.get("exdate")
    if ex is not None:
        for x in ex if isinstance(ex, list) else [ex]:
            # vDDDLists wraps one or more vDDDTypes values
            dts = getattr(x, "dts", None)
            for d in dts if dts is not None else [x]:
                exdates.append(_to_aware(d.dt, tz))

    overrides: dict[datetime, datetime | None] = {}
    override_comps: dict[datetime, Component] = {}
    for sc in siblings:
        rid = sc.get("recurrence-id")
        if rid is None:
            continue
        orig = _to_aware(rid.dt, tz)
        if str(sc.get("status") or "").upper() == "CANCELLED":
            overrides[orig] = None
        elif (override_start := sc.get("dtstart")) is not None:
            overrides[orig] = _to_aware(override_start.dt, tz)
        override_comps[orig] = sc

    rendered: list[dict] = []
    for occ_start, replaced in _expand_occurrences(
        rrule_value,
        master_start,
        window_start,
        window_end,
        exdates=exdates,
        overrides=overrides,
    ):
        occ = dict(base)
        occ["rrule"] = rrule_value
        end = occ_start + duration
        if replaced is not None and (oc := override_comps.get(replaced)) is not None:
            for field in ["summary", "description", "location", "organizer", "url"]:
                if val := oc.get(field):
                    occ[field] = str(val)
            if (override_end := oc.get("dtend")) is not None:
                end = _to_aware(override_end.dt, tz)
        occ["dtstart"] = occ_start.isoformat()
        occ["dtend"] = end.isoformat()
        rendered.append(occ)
    return rendered


# ============================================================
# WHITELIST / BLACKLIST CHECKS
# ============================================================


def is_whitelisted(whitelist: str, item: str) -> bool:
    """Check if item is in comma-separated whitelist."""
    if not whitelist:
        return False
    return item in {s.strip() for s in whitelist.split(",") if s.strip()}


def is_blacklisted(blacklist: str, path: str) -> bool:
    """Check if path is under any blacklisted directory prefix.

    Blacklist entries are normalized (leading/trailing slashes stripped)
    so "secret", "secret/", and "/secret" are all equivalent.
    """
    if not blacklist:
        return False
    cleaned = {s.strip().strip("/") for s in blacklist.split(",") if s.strip()}
    cleaned.discard("")
    for prefix in cleaned:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


# ============================================================
# MAIN TOOLS CLASS
# ============================================================


class Tools:
    valves: "Valves"

    def __init__(self):
        self.valves = self.Valves()

    class Valves(BaseModel):
        NEXTCLOUD_BASE_URL: str = Field("", description="Nextcloud server address")
        WEBDAV_USERNAME: str = Field(
            "",
            description=("Username from your WebDAV URL (Files app > Files settings)"),
        )
        NEXTCLOUD_USERNAME: str = Field(
            "",
            description="Your Nextcloud username",
        )
        NEXTCLOUD_APP_PASSWORD: str = Field(
            "",
            description="App password from Personal Settings > Security",
            json_schema_extra={"secret": True, "input": {"type": "password"}},
        )
        SANDBOX_DIR: str = Field(
            default=".",
            description=(
                "Folder all file operations stay inside, auto-created if "
                "missing. '.' = the whole Nextcloud, no sandbox."
            ),
        )
        DEFAULT_CALENDAR: str = Field(
            default="Personal", description="Calendar used when none is given"
        )
        DEFAULT_TASK_LIST: str = Field(
            default="Tasks", description="Task list used when none is given"
        )
        DEFAULT_TIMEZONE: str = Field(
            default="UTC",
            description="Timezone used when the user profile has none",
        )
        CALENDAR_WHITELIST: str = Field(
            default="Personal",
            description="Allowed calendars, comma-separated (default-deny)",
        )
        TASK_LIST_WHITELIST: str = Field(
            default="Tasks",
            description="Allowed task lists, comma-separated (default-deny)",
        )
        FILE_BLACKLIST: str = Field(
            default="",
            description=(
                "Sandbox-relative paths excluded from all file operations, "
                "comma-separated. Empty = no restrictions."
            ),
        )
        READ_ONLY_PATHS: str = Field(
            default="",
            description=(
                "Sandbox-relative paths the agent can read but not modify, "
                "comma-separated. Empty = no restrictions."
            ),
        )
        WEBDAV_TIMEOUT: int = Field(
            default=10,
            ge=1,
            le=120,
            description="WebDAV timeout in seconds (1-120)",
        )
        CALDAV_TIMEOUT: int = Field(
            default=30,
            ge=1,
            le=120,
            description=(
                "CalDAV request timeout in seconds (1-120). CalDAV writes "
                "(create/edit/delete) can take far longer than WebDAV file "
                "ops on a busy Nextcloud; raise this if writes time out."
            ),
        )

    class UserValves(BaseModel):
        """Per-user valve overrides.

        Set per user in OpenWebUI's user-valve UI; a value here overrides
        the instance (admin) valve whenever it differs from the default.
        One shared owuinc instance can therefore serve every Nextcloud
        account: each user configures their own credentials and sandbox.
        Fields left at their default fall through to the instance valves.

        Deliberately not derived from Valves: NEXTCLOUD_BASE_URL,
        WEBDAV_TIMEOUT and CALDAV_TIMEOUT exist only there (the shared
        connection layer), so OpenWebUI never offers them to users and
        stored per-user values for them are dropped. Defaults here must
        mirror the Valves defaults (guarded by
        test_user_valves_schema_subset).
        """

        WEBDAV_USERNAME: str = Field(
            "",
            description=("Username from your WebDAV URL (Files app > Files settings)"),
        )
        NEXTCLOUD_USERNAME: str = Field("", description="Your Nextcloud username")
        NEXTCLOUD_APP_PASSWORD: str = Field(
            "",
            description="Your owuinc app password (Personal Settings > Security)",
            json_schema_extra={"secret": True, "input": {"type": "password"}},
        )
        SANDBOX_DIR: str = Field(
            default=".",
            description=(
                "Folder all file operations stay inside, auto-created if "
                "missing. '.' = your whole Nextcloud, no sandbox."
            ),
        )
        DEFAULT_CALENDAR: str = Field(
            default="Personal", description="Calendar used when none is given"
        )
        DEFAULT_TASK_LIST: str = Field(
            default="Tasks", description="Task list used when none is given"
        )
        DEFAULT_TIMEZONE: str = Field(
            default="UTC",
            description="Timezone used when the user profile has none",
        )
        CALENDAR_WHITELIST: str = Field(
            default="Personal",
            description="Allowed calendars, comma-separated (default-deny)",
        )
        TASK_LIST_WHITELIST: str = Field(
            default="Tasks",
            description="Allowed task lists, comma-separated (default-deny)",
        )
        FILE_BLACKLIST: str = Field(
            default="",
            description=(
                "Sandbox-relative paths excluded from all file operations, "
                "comma-separated. Empty = no restrictions."
            ),
        )
        READ_ONLY_PATHS: str = Field(
            default="",
            description=(
                "Sandbox-relative paths the agent can read but not modify, "
                "comma-separated. Empty = no restrictions."
            ),
        )

    # -- Client factories --

    def _webdav_client(self):
        """Create a WebDAV client configured from valves."""
        base = self.valves.NEXTCLOUD_BASE_URL
        wd_user = self.valves.WEBDAV_USERNAME
        if not base:
            raise ValueError(
                "NEXTCLOUD_BASE_URL is empty: set your Nextcloud server "
                "address in the tool admin valves"
            )
        url = f"{base}/remote.php/dav/files/{wd_user}/"
        return WebDAVClient(
            url,
            self.valves.NEXTCLOUD_USERNAME,
            self.valves.NEXTCLOUD_APP_PASSWORD,
            options=ClientOptions(
                timeout=ClientTimeout(total=self.valves.WEBDAV_TIMEOUT)
            ),
        )

    async def _caldav_client(self):
        """Create a CalDAV client configured from valves."""
        base = self.valves.NEXTCLOUD_BASE_URL
        if not base:
            raise ValueError(
                "NEXTCLOUD_BASE_URL is empty: set your Nextcloud server "
                "address in the tool admin valves"
            )
        url = f"{base}/remote.php/dav"
        return await get_async_davclient(
            username=self.valves.NEXTCLOUD_USERNAME,
            password=self.valves.NEXTCLOUD_APP_PASSWORD,
            url=url,
            features="nextcloud",
            enable_rfc6764=False,
            timeout=self.valves.CALDAV_TIMEOUT,
        )

    # -- Internal helpers --

    async def _get_calendar(self, principal, calendar_name: str):
        """Get a calendar by name, working around caldav.aio's broken calendar().

        caldav.aio.CalendarSet.calendar(name=...) calls get_calendars() and
        get_display_name() internally without awaiting them, which fails for
        async clients. This helper properly awaits all async calls.

        The display-name -> URL mapping is cached briefly per (server, user)
        to avoid one PROPFIND per calendar on every operation; the cache is
        dropped whenever any CalDAV call 404s, so a renamed or deleted
        calendar can never be reused stale beyond a single failed call.

        Raises NotFoundError if no match or multiple matches found.
        """
        key = (self.valves.NEXTCLOUD_BASE_URL, self.valves.NEXTCLOUD_USERNAME)
        cached = _CALENDAR_URL_CACHE.get(key)
        if cached and cached[0] > time.monotonic():
            url = cached[1].get(calendar_name)
            if url:
                return principal.client.calendar(url=url)
        _CALENDAR_URL_CACHE.pop(key, None)
        calendars = await principal.get_calendars()
        mapping: dict[str, str] = {}
        names: list[str] = []
        matches = []
        for cal in calendars:
            display_name = await cal.get_display_name()
            if display_name:
                mapping[display_name] = str(cal.url)
                names.append(display_name)
            if display_name == calendar_name:
                matches.append(cal)
        if len(names) == len(set(names)):
            _CALENDAR_URL_CACHE[key] = (
                time.monotonic() + _CALENDAR_CACHE_TTL_S,
                mapping,
            )
        if len(matches) > 1:
            raise NotFoundError(f"multiple calendars named {calendar_name!r}")
        if len(matches) == 1:
            return matches[0]
        raise NotFoundError(f"No calendar with name {calendar_name!r} found")

    async def _resolve_task_uid(self, cal, identifier: str, todos=None) -> str:
        """Resolve a parent-task identifier to its UID.

        `identifier` may be a UID (matched exactly first) or a summary. A
        summary match is required to be unique; ambiguity is reported by due
        date, mirroring _find_task_by_summary.

        `todos` may be a pre-fetched task list; each cal.todos() call is a
        full collection download, so callers doing several lookups on the
        same list should fetch once and pass it in.
        """
        if todos is None:
            todos = await cal.todos()
        # An exact UID match wins over any summary that happens to collide.
        for t in todos:
            if str(t.component.get("uid")) == identifier:
                return identifier
        norm_identifier = identifier.strip().lower()
        matches = [
            t
            for t in todos
            if norm_identifier == str(t.component.get("summary") or "").strip().lower()
        ]
        if not matches:
            raise Exception(f"parent task with uid or summary {identifier!r} not found")
        if len(matches) > 1:
            options = []
            for t in matches:
                due_val = t.component.get("due")
                due_s = due_val.dt.isoformat() if due_val else "no due date"
                options.append(f"due {due_s}")
            raise Exception(
                f"{len(matches)} tasks named {identifier!r} — "
                + "; ".join(options)
                + ". This parent reference is ambiguous; rename one of the "
                "tasks or use edit_task's due=/description_contains= on the "
                "child after creating it to set the parent unambiguously."
            )
        return str(matches[0].component["uid"])

    async def _find_task_by_summary(
        self,
        cal,
        summary: str,
        due: str | None = None,
        description_contains: str | None = None,
        todos=None,
        tz: ZoneInfo | None = None,
    ):
        """Find a task by summary, narrowing on due/description if ambiguous.

        Raises if not found or still ambiguous. The error names each
        candidate by due date and description snippet only; a UID is only
        surfaced by add_task()'s return or tasks() with include_uid=True,
        so the summary disambiguation itself never surfaces one.

        `tz` is the user's timezone (falling back to DEFAULT_TIMEZONE): the
        due hint and the stored DUE are both read in it, so a midnight-
        crossing due date narrows on the user's local date.
        """
        norm_summary = summary.strip().lower()
        if todos is None:
            todos = await cal.todos()
        matches = [
            t
            for t in todos
            if norm_summary == str(t.component.get("summary") or "").strip().lower()
        ]
        if not matches:
            raise Exception(f"no task named {summary!r} found")

        if len(matches) > 1 and due:
            user_tz = tz or _resolve_timezone(None, self.valves.DEFAULT_TIMEZONE)
            want = _parse_date_loose(due, user_tz)
            narrowed = [
                t
                for t in matches
                if _task_due_matches(t.component.get("due"), want, user_tz)
            ]
            if narrowed:
                matches = narrowed

        if len(matches) > 1 and description_contains:
            needle = description_contains.strip().lower()
            narrowed = [
                t
                for t in matches
                if needle in str(t.component.get("description") or "").lower()
            ]
            if narrowed:
                matches = narrowed

        if len(matches) > 1:
            options = []
            for t in matches:
                due_val = t.component.get("due")
                due_s = due_val.dt.isoformat() if due_val else "no due date"
                desc = str(t.component.get("description") or "").strip()
                desc_s = f", description starting {desc[:40]!r}" if desc else ""
                options.append(f"due {due_s}{desc_s}")
            raise Exception(
                f"{len(matches)} tasks named {summary!r} — "
                + "; ".join(options)
                + ". Retry with due= and/or description_contains= to pick one."
            )
        return matches[0]

    async def _find_event_by_summary(
        self,
        cal,
        summary: str,
        on_date: str | None = None,
        description_contains: str | None = None,
        tz: ZoneInfo | None = None,
    ):
        """Find an event by summary, narrowing on start date/description if
        ambiguous. Raises if not found or still ambiguous. Candidates are
        described by start time and description only; a UID is only surfaced
        by create_calendar_event()'s return or calendar_events() with
        include_uid=True, so this disambiguation never surfaces one.

        `tz` is the user's timezone (falling back to DEFAULT_TIMEZONE): the
        start hint and the stored DTSTART are both read in it, so a
        midnight-crossing start narrows on the user's local date.
        """
        norm_summary = summary.strip().lower()
        events = await cal.events()
        matches = [
            e
            for e in events
            if norm_summary == str(e.component.get("summary") or "").strip().lower()
        ]
        if not matches:
            raise NotFoundError(f"no event named {summary!r} found")

        if len(matches) > 1 and on_date:
            user_tz = tz or _resolve_timezone(None, self.valves.DEFAULT_TIMEZONE)
            want = _parse_date_loose(on_date, user_tz)
            narrowed = [
                e
                for e in matches
                if _event_starts_on(e.component.get("dtstart"), want, user_tz)
            ]
            if narrowed:
                matches = narrowed

        if len(matches) > 1 and description_contains:
            needle = description_contains.strip().lower()
            narrowed = [
                e
                for e in matches
                if needle in str(e.component.get("description") or "").lower()
            ]
            if narrowed:
                matches = narrowed

        if len(matches) > 1:
            options = []
            for e in matches:
                dtstart = e.component.get("dtstart")
                start_s = dtstart.dt.isoformat() if dtstart else "no start time"
                desc = str(e.component.get("description") or "").strip()
                desc_s = f", description starting {desc[:40]!r}" if desc else ""
                options.append(f"starts {start_s}{desc_s}")
            raise NotFoundError(
                f"{len(matches)} events named {summary!r} — "
                + "; ".join(options)
                + ". Retry with on_date= and/or description_contains= to pick one."
            )
        return matches[0]

    async def _find_task_by_uid(self, cal, uid: str, todos=None):
        """Find a task by its UID. Raises NotFoundError if no VTODO carries it.

        UIDs are unique per RFC 5545, so no disambiguation is needed. A
        recurring task that was completed can leave a COMPLETED copy under the
        same UID alongside the live master, so when several match the open one
        is preferred.
        """
        if todos is None:
            todos = await cal.todos()
        matches = [t for t in todos if str(t.component.get("uid")) == uid]
        if not matches:
            raise NotFoundError("no task with that uid found")
        if len(matches) > 1:
            for t in matches:
                if str(t.component.get("status") or "").upper() != "COMPLETED":
                    return t
        return matches[0]

    async def _find_event_by_uid(self, cal, uid: str):
        """Find an event by its UID. Raises NotFoundError if none carries it.

        Overrides of a recurring series share the master UID but carry a
        RECURRENCE-ID, so they are filtered out and the master is returned;
        editing a single instance by UID is not addressed here, mirroring the
        summary lookup.
        """
        events = await cal.events()
        matches = [
            e
            for e in events
            if str(e.component.get("uid")) == uid
            and e.component.get("recurrence-id") is None
        ]
        if not matches:
            raise NotFoundError("no event with that uid found")
        return matches[0]

    # -- Sandbox & blacklist helpers --

    async def _ensure_sandbox(self, client):
        """Ensure sandbox directory exists (must be called within webdav context)."""
        sandbox = _normalize_sandbox_dir(self.valves.SANDBOX_DIR)
        if not sandbox:
            return
        key = (
            self.valves.NEXTCLOUD_BASE_URL,
            self.valves.WEBDAV_USERNAME,
            sandbox,
        )
        if key in _SANDBOX_VERIFIED:
            return
        try:
            await client.list_files(_webdav_path(sandbox + "/"))
        except RemoteResourceNotFoundError:
            await client.mkdir(_webdav_path(sandbox))
        _SANDBOX_VERIFIED.add(key)

    async def _get_etag_state(self, client, res_path: str) -> tuple[bool, str | None]:
        """Resolve (exists, etag) for a resource, keeping every state distinct.

        - ``(False, None)``: 404 — the resource is absent.
        - ``(True, None)``:  the resource exists but the server exposes no usable
          getetag (no ETag support, or a provider that omits it).
        - ``(True, etag)``:  the resource exists and has a usable getetag.

        A single PROPFIND keeps the states distinct: a genuine 404 surfaces as
        RemoteResourceNotFoundError, while a 200 with an empty getetag means
        "present but untagged". Splitting existence and getetag into two
        requests could not tell those apart, and conflating them is exactly
        what made append clobber an untagged file, so the states are returned
        separately and every caller branches on both.
        """
        try:
            prop = await client.get_property(res_path, _GETETAG_REQ)
        except RemoteResourceNotFoundError:
            # Genuine 404 only — connection/server errors are other types.
            return (False, None)
        if prop is None or not prop.value:
            return (True, None)
        return (True, str(prop.value))

    def _require_etag(self, etag: str | None, *, op: str) -> str:
        """Fail closed when the server exposes no ETag for a write target.

        Without an ETag the guarded If-Match write cannot detect a
        concurrent writer, so append/edit refuse to proceed rather than
        risk silently replacing someone else's content.
        """
        if etag is None:
            raise ValueError(
                "server does not provide an ETag for this resource; "
                f"{op} cannot be performed safely"
            )
        return etag

    async def _conditional_upload(
        self, client, res_path: str, payload: bytes, headers_ext: dict
    ) -> bool:
        """PUT with conditional headers; False on precondition failure (412).

        Returns True when the write succeeded, False when the server
        answered 412 (the precondition named by the headers no longer
        holds); any other error propagates.
        """
        response = None
        try:
            response = await client.execute_request(
                "upload", res_path, data=payload, headers_ext=headers_ext
            )
            return True
        except ResponseErrorCodeError as e:
            if e.code == 412:
                return False
            raise
        finally:
            # Return the connection to the pool; an unreleased response is only
            # cleaned up at GC time, which older aiohttp versions log as an
            # "Unclosed connection" error.
            if response is not None:
                response.release()

    async def _conditional_put(
        self, client, res_path: str, payload: bytes, etag: str | None
    ) -> bool:
        """PUT guarded by If-Match so the server rejects stale writes (412).

        Returns False when the ETag no longer matches (someone else wrote
        the file since we read it), True on success. Nextcloud's WebDAV
        locker grants every LOCK without enforcing it, so LOCK is not real
        conflict protection; If-Match is enforced by both Nextcloud and
        standard WebDAV servers.
        """
        headers = {"If-Match": etag} if etag else {}
        return await self._conditional_upload(client, res_path, payload, headers)

    async def _conditional_create(self, client, res_path: str, payload: bytes) -> bool:
        """Create a resource only if it does not already exist (If-None-Match: *).

        Returns True on create, False when the server reports a precondition
        failure (412) meaning the file appeared between the existence check and
        this write — the caller then re-reads and appends under If-Match instead
        of clobbering the winner.

        Limitation (documented, not silently assumed): a conditional create only
        protects the race when the server enforces If-None-Match on PUT. Nextcloud
        and WsgiDAV ignore the header for a genuinely-missing resource (there is
        nothing to match, so the create proceeds) but answer 412 when the resource
        exists at write time — which is exactly the concurrent-creation race we
        guard. A server that ignores If-None-Match on PUT unconditionally offers no
        protection here; that is best-effort, not full optimistic concurrency.
        """
        return await self._conditional_upload(
            client, res_path, payload, {"If-None-Match": "*"}
        )

    def _check_blacklisted(self, rel_path: str) -> None:
        """Raise ValueError if rel_path (relative to sandbox) is blacklisted."""
        rel_path = rel_path.strip("/")
        if rel_path and is_blacklisted(self.valves.FILE_BLACKLIST, rel_path):
            raise ValueError("Access denied")

    def _assert_no_protected_descendant(
        self, item_paths: Any, *, paths: str, root: str, deny: str
    ) -> None:
        """Shared descendant guard for the recursive protection checks.

        Listings echo the root entry back and may emit empty or trailing-
        slash paths; those are skipped. Any other descendant whose
        sandbox-relative path matches an entry of ``paths`` raises
        ValueError(deny).

        Real servers return full WebDAV hrefs ('remote.php/dav/files/...')
        as listing paths, which _get_rel_path cannot anchor — so both the
        root and each item are converted with _href_rel, which resolves
        full hrefs, sandbox-anchored paths, and plain names alike.
        """
        root_rel = self._href_rel(root)
        for item_path in item_paths:
            item = self._href_rel(item_path)
            if not item or item == root_rel:
                continue
            if is_blacklisted(paths, item):
                raise ValueError(deny)

    async def _check_blacklisted_recursive(self, client, full_path: str) -> None:
        """Raise ValueError if full_path or any descendant is blacklisted.

        Fail-closed: if the descendant listing cannot be retrieved the
        operation is denied — a transient server error must not let a delete
        or move proceed unchecked.
        """
        rel_path = self._get_rel_path(full_path).strip("/")
        self._check_blacklisted(rel_path)
        if not self.valves.FILE_BLACKLIST:
            return
        root = _strip_leading_slash(full_path).rstrip("/")
        try:
            infos = await client.list_with_infos(
                _webdav_path(full_path), recursive=True
            )
        except RemoteResourceNotFoundError:
            raise
        except Exception:
            # Fail-closed, but reported as what it is: a verification
            # failure, not a policy denial.
            raise ValueError(
                "unable to verify protection state "
                "(transient WebDAV error); operation denied"
            )
        self._assert_no_protected_descendant(
            (str(info.get("path", "")) for info in infos),
            paths=self.valves.FILE_BLACKLIST,
            root=root,
            deny="Access denied",
        )

    def _is_result_blacklisted(self, rel_path: str) -> bool:
        """Check if a result path (relative to sandbox) should be hidden."""
        rel_path = rel_path.strip("/")
        return bool(rel_path) and is_blacklisted(self.valves.FILE_BLACKLIST, rel_path)

    def _check_not_sandbox_root(self, full_path: str) -> None:
        """Reject operations that target the sandbox root itself (rm/mv)."""
        target = _strip_leading_slash(full_path).strip("/")
        root = _strip_leading_slash(self._sandbox_prefix).strip("/")
        if target == root:
            raise ValueError("operation on sandbox root is not allowed")

    def _check_read_only(self, rel_path: str) -> None:
        """Raise ValueError if rel_path is on the read-only protection list."""
        rel_path = rel_path.strip("/")
        if rel_path and is_blacklisted(self.valves.READ_ONLY_PATHS, rel_path):
            raise ValueError("path is read-only")

    async def _check_read_only_recursive(
        self, client, full_path: str, *, missing_ok: bool = False
    ) -> None:
        """Raise ValueError if full_path or any descendant is read-only.

        Protects destructive operations (rm/mv) and writes whose destination is
        an existing directory (cp/mv): a directory cannot be removed or moved out
        from under a protected file it contains, and nothing can be copied or
        moved into a folder holding a protected file (e.g. an injected
        MEMORY.md) — the recursion would clobber it. The target itself is checked
        first, then descendants via a recursive listing. A plain file has no
        descendants, so the root check already covers it and the listing is
        skipped.

        Fail-closed: if the tree cannot be listed the operation is denied. A
        genuine 404 propagates so the caller reports a destructive source as
        missing, unless ``missing_ok`` is set for a cp/mv destination that does
        not exist yet — such a target has no descendants to protect, so it is
        safe and the check passes.
        """
        self._check_read_only(self._get_rel_path(full_path))
        if not self.valves.READ_ONLY_PATHS:
            return
        target = _webdav_path(full_path)
        try:
            if not await client.is_dir(target):
                return
            paths = await client.list_files(target, recursive=True)
        except RemoteResourceNotFoundError:
            if missing_ok:
                return
            raise
        except Exception:
            # Fail-closed, but reported as what it is: a verification
            # failure, not a policy denial.
            raise ValueError(
                "unable to verify protection state "
                "(transient WebDAV error); operation denied"
            )
        root = _strip_leading_slash(full_path).rstrip("/")
        self._assert_no_protected_descendant(
            paths,
            paths=self.valves.READ_ONLY_PATHS,
            root=root,
            deny="path is read-only",
        )

    def _secrets(self) -> tuple[str, ...]:
        return tuple(
            s
            for s in (
                self.valves.NEXTCLOUD_APP_PASSWORD,
                self.valves.NEXTCLOUD_USERNAME,
            )
            if s
        )

    @property
    def _sandbox_prefix(self) -> str:
        """Return the sandbox prefix string (e.g., 'owuinc/'; '/' for the root)."""
        return _normalize_sandbox_dir(self.valves.SANDBOX_DIR) + "/"

    def _get_rel_path(self, full_path: str) -> str:
        """Convert a sandbox-prefixed full_path to a relative path."""
        if full_path.startswith(self._sandbox_prefix):
            return full_path[len(self._sandbox_prefix) :]
        return full_path

    def _webdav_files_root(self) -> str:
        """The WebDAV files root for this user, as an href anchor.

        This is the path a full WebDAV href ('remote.php/dav/files/<user>/...')
        must be split on to recover the user-file-root-relative path. It is the
        meaningful anchor for the root sandbox, where the sandbox prefix is just
        '/' and carries no position of its own.
        """
        return f"remote.php/dav/files/{self.valves.WEBDAV_USERNAME}/"

    def _href_rel(self, href: str) -> str:
        """Convert a WebDAV listing href to a sandbox-relative path.

        Listings may be rooted at the WebDAV root
        ('remote.php/dav/files/<user>/owuinc/...'), already sandbox-relative,
        or plain names. A mid-string sandbox prefix is stripped too: that is
        the only sandbox-anchored reading of a root-rooted href, and without
        it blacklist filtering and displayed paths would silently degrade to
        basenames on Nextcloud. When the prefix never appears, the whole
        normalized path is returned as-is: it is the only reading that keeps
        subpath structure for blacklist matching (a basename would let a
        'secrets/creds' href slip past a 'secrets' blacklist entry), and an
        href that cannot be proven to live under the sandbox degrades to an
        odd-looking name rather than to a plausible one. Trailing slashes
        are removed.

        For the root sandbox (prefix '/'), the anchor is the WebDAV files root
        instead: '/' appears in every href, so splitting on it would strip a
        real path segment rather than the sandbox.
        """
        raw = _strip_leading_slash(str(href)).rstrip("/")
        prefix = self._sandbox_prefix
        if prefix == "/":
            anchor = self._webdav_files_root()
            if raw.startswith(anchor):
                return raw[len(anchor) :]
            if anchor in raw:
                return raw.split(anchor, 1)[1]
            return raw
        if raw.startswith(prefix):
            return raw[len(prefix) :]
        if prefix in raw:
            return raw.split(prefix, 1)[1]
        return raw

    # -- Display formatting helpers --

    def _format_size(self, size_str: str) -> str:
        """Format file size to human-readable string.

        WebDAV reports no getcontentlength for a collection (and some servers
        omit it entirely), so an absent size is reported as "n/a" instead of an
        empty string: there is no aggregate size for a directory to show.
        """
        if size_str is None or not str(size_str).strip():
            return "n/a"
        try:
            size: float = int(size_str)
        except (ValueError, TypeError):
            return size_str
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if abs(size) < 1024:
                return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
        return f"{size:.1f} PB"

    def _format_datetime(self, dt_str: str) -> str:
        """Format WebDAV datetime string to a readable format."""
        if not dt_str:
            return "n/a"
        for fmt in (
            "%a, %d %b %Y %H:%M:%S %Z",
            "%Y-%m-%dT%H:%M:%SZ",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S",
        ):
            try:
                parsed = datetime.strptime(dt_str.replace(" +0000", "+00:00"), fmt)
                return parsed.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
        try:
            parsed = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return dt_str

    # ============================================================
    # CALDAV LIST OPERATIONS
    # ============================================================

    async def _filtered_collection_names(
        self, whitelist: str, component: str
    ) -> list[str]:
        """Unique display names of whitelisted collections supporting `component`.

        calendars() (VEVENT) and task_lists() (VTODO) are the same walk over
        the principal's collections. A collection that declares supported
        components but does not include `component` belongs to the sibling
        tool; collections that declare nothing are accepted by both.
        """
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            calendars = await principal.get_calendars()
            seen: set[str] = set()
            result: list[str] = []
            for cal in calendars:
                name = await cal.get_display_name()
                if not name or not is_whitelisted(whitelist, name):
                    continue
                components = [c.upper() for c in await cal.get_supported_components()]
                if components and component not in components:
                    continue
                if name not in seen:
                    result.append(name)
                    seen.add(name)
            return result
        finally:
            await client.close()

    @caldav_safe
    async def calendars(
        self, __user__: dict = {}, __event_emitter__=None, __messages__: list = []
    ) -> list[str]:
        """get available calendars"""
        return await self._filtered_collection_names(
            self.valves.CALENDAR_WHITELIST, "VEVENT"
        )

    @caldav_safe
    async def task_lists(
        self,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> list[str]:
        """get available task lists"""
        return await self._filtered_collection_names(
            self.valves.TASK_LIST_WHITELIST, "VTODO"
        )

    # ============================================================
    # WEBDAV FILE OPERATIONS
    # ============================================================

    @webdav_safe
    async def mkdir(
        self,
        path: str,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Create a directory, mkdir -p semantics."""
        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            await client.mkdir(_webdav_path(full_path), recursive=True)
        finally:
            await client.close()

    @webdav_safe
    async def ls(
        self,
        path: str | None = None,
        detail: bool = False,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> list[str]:
        """List files and directories. detail=True adds size/type/modified."""
        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)

            if detail:
                raw_items = await client.list_with_infos(_webdav_path(full_path))
                # list_with_infos yields full hrefs ('remote.php/dav/files/<user>/<sandbox>/...')
                # and does not strip the PROPFIND self-entry, so the collection itself
                # arrives here; drop it by matching the full DAV href too.
                self_href = (
                    f"remote.php/dav/files/{self.valves.WEBDAV_USERNAME}/" + full_path
                ).rstrip("/")
                result_list = []
                for item in raw_items:
                    full_item_path = _strip_leading_slash(item.get("path", "")).rstrip(
                        "/"
                    )
                    if full_item_path in (
                        _strip_leading_slash(full_path).rstrip("/"),
                        self_href,
                    ):
                        continue
                    rel_item = self._href_rel(item.get("path", ""))
                    if self._is_result_blacklisted(rel_item):
                        continue
                    is_dir = str(item.get("isdir", "False")).lower() == "true"
                    name = item.get("name") or os.path.basename(full_item_path)
                    content_type = item.get("content_type") or "-"
                    size_str = self._format_size(item.get("size", "0"))
                    modified = self._format_datetime(item.get("modified", ""))
                    created = self._format_datetime(item.get("created", ""))
                    if is_dir:
                        perms = "drwxr-xr-x"
                        size_str = "       -"
                        content_type = "-"
                        display = f"{name}/"
                    else:
                        perms = "-rw-r--r--"
                        display = name
                    result_list.append(
                        f"{perms} {size_str:>10} {content_type:<18} {modified}  {display}"
                    )
                    if created != "n/a":
                        result_list[-1] += f" (created: {created})"
                return result_list

            # Simple listing mode.
            raw_paths = await client.list_files(_webdav_path(full_path))
            parent = _strip_leading_slash(full_path).rstrip("/")
            result_list = []
            for rp in raw_paths:
                if _strip_leading_slash(rp).rstrip("/") == parent:
                    continue
                item = self._href_rel(rp)
                if not self._is_result_blacklisted(item):
                    result_list.append(item)
            return result_list
        finally:
            await client.close()

    @webdav_safe
    async def find(
        self,
        pattern: str,
        path: str | None = None,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> list[str]:
        """Find files by glob pattern, always recursive."""
        target_dir = validate_path(path if path else "", self.valves)
        rel_path = self._get_rel_path(target_dir)
        self._check_blacklisted(rel_path)
        if len(pattern) > 200:
            raise ValueError("pattern too long")

        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)

            all_files = await client.list_with_infos(
                _webdav_path(target_dir), recursive=True
            )
            files_only = [
                f for f in all_files if str(f.get("isdir", "False")).lower() != "true"
            ]

            patterns_to_match = _expand_braces(pattern)

            target_root = target_dir.rstrip("/")
            matched: list[tuple[str, str]] = []
            for file_info in files_only:
                raw_path = _strip_leading_slash(file_info.get("path", ""))
                # Normalize path: aiowebdav2 may return full hrefs or paths
                # relative to the search dir; re-anchor the bare ones so the
                # sandbox prefix is present for the relativity computations.
                if target_root + "/" not in raw_path:
                    raw_path = target_root + "/" + raw_path

                # Sandbox-relative and search-dir-relative views.
                sandbox_rel = self._href_rel(raw_path)
                filename = os.path.basename(raw_path)
                if sandbox_rel.startswith(rel_path + "/"):
                    rel_to_target = sandbox_rel[len(rel_path) + 1 :]
                elif rel_path:
                    rel_to_target = filename
                else:
                    rel_to_target = sandbox_rel

                if any(_glob_match(rel_to_target, pat) for pat in patterns_to_match):
                    matched.append((file_info.get("modified") or "", sandbox_rel))

            matched.sort()

            result = []
            for _modified, rel in matched:
                if self._is_result_blacklisted(rel):
                    continue
                result.append(rel)

            return result
        finally:
            await client.close()

    @webdav_safe
    async def grep(
        self,
        pattern: str,
        path: str | None = None,
        include: str | None = None,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> dict:
        """Search file contents with regex, recursively. binary files are skipped.

        :param include: Glob filter on file names relative to path,
            e.g. '*.py' or '*.{md,txt}' (brace expansion supported).
        """
        target_dir = validate_path(path if path else "", self.valves)
        search_rel = self._get_rel_path(target_dir)
        self._check_blacklisted(search_rel)

        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)

            all_items = await client.list_with_infos(
                _webdav_path(target_dir), recursive=True
            )
            if not all_items:
                return {"matches": [], "skipped": [], "summary": "no files found"}

            file_list = [
                _strip_leading_slash(item.get("path", item))
                for item in all_items
                if str(item.get("isdir", "False")).lower() != "true"
            ]

            # Expand brace syntax on include filter; same semantics as find
            # (multiple groups: '*.{py,js}', 'a{x,y}b{c,d}').
            patterns_to_match = _expand_braces(include) if include else []

            try:
                compiled_regex = re.compile(pattern)
            except re.error as e:
                raise ValueError(f"Invalid regex pattern: {e}")
            _check_redos_risk(pattern)

            results = []
            skipped = []
            sem = asyncio.Semaphore(_GREP_CONCURRENCY)
            # The listing returns full hrefs (rooted at
            # /remote.php/dav/files/<user>/), so fetch the listed
            # path itself instead of re-deriving it from rel.
            root_prefix = self._webdav_files_root()

            async def search_one(full_path: str) -> None:
                rel = self._href_rel(full_path)

                if self._is_result_blacklisted(rel):
                    return

                filename = os.path.basename(rel)

                if patterns_to_match:
                    # Same relative view as find: include patterns scope to
                    # the search dir, so 'sub/*.py' matches only under sub/
                    # instead of every .py anywhere.
                    if rel.startswith(search_rel + "/"):
                        rel_to_target = rel[len(search_rel) + 1 :]
                    elif search_rel:
                        rel_to_target = filename
                    else:
                        rel_to_target = rel
                    if not any(
                        _glob_match(rel_to_target, pat) for pat in patterns_to_match
                    ):
                        return

                if os.path.splitext(filename)[1].lower() in _BINARY_EXTS:
                    skipped.append(rel)
                    return

                buf = BytesIO()
                async with sem:
                    try:
                        if full_path.startswith(root_prefix):
                            fetch_path = "/" + full_path[len(root_prefix) :]
                        else:
                            fetch_path = _webdav_path(validate_path(rel, self.valves))
                        await client.resource(fetch_path).read_from(buf)
                    except Exception:
                        return

                try:
                    content = buf.getvalue().decode("utf-8")
                except UnicodeDecodeError:
                    skipped.append(rel)
                    return

                # Note: wait_for cancels the awaitable but cannot kill the
                # worker thread (Python cannot forcibly terminate threads),
                # so a pathological pattern that passes _check_redos_risk
                # can still burn one pool thread past the timeout. The
                # nested-quantifier check plus the short timeout bound the
                # practical exposure; a subprocess boundary would be the only
                # full fix and is deliberately out of scope for this artifact.
                try:
                    hits = await asyncio.wait_for(
                        asyncio.to_thread(_regex_line_hits, compiled_regex, content),
                        timeout=_GREP_SEARCH_TIMEOUT_S,
                    )
                except TimeoutError:
                    raise ValueError(
                        f"regex execution timed out on {rel} after "
                        f"{int(_GREP_SEARCH_TIMEOUT_S)}s; search aborted"
                    )
                for line_num, line in hits:
                    results.append(
                        {
                            "file": rel,
                            "line": line_num,
                            "content": line.strip(),
                        }
                    )

            outcomes = await asyncio.gather(
                *(search_one(fp) for fp in file_list), return_exceptions=True
            )
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

            results.sort(key=lambda x: (x["file"], x["line"]))
            return {
                "matches": results,
                "skipped": skipped,
                "summary": f"{len(results)} matches in {len(file_list)} files",
            }
        finally:
            await client.close()

    @webdav_safe
    async def write(
        self,
        path: str,
        content: str | None = None,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> None:
        """Write to a file, overwriting existing content."""
        if content is None:
            content = ""
        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        self._check_read_only(self._get_rel_path(full_path))
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            await client.resource(_webdav_path(full_path)).write_to(
                BytesIO(content.encode("utf-8"))
            )
        finally:
            await client.close()

    @webdav_safe
    async def cat(
        self,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> str:
        """Read a file.

        :param offset: 1-based line number to start reading from.
        :param limit: Maximum number of lines to return.
        """
        if not path:
            raise ValueError("path cannot be empty")
        if offset is not None and offset < 1:
            raise ValueError(f"offset must be >= 1, got {offset}")
        if limit is not None and limit <= 0:
            raise ValueError(f"limit must be > 0, got {limit}")

        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            buf = BytesIO()
            await client.resource(_webdav_path(full_path)).read_from(buf)
            try:
                lines = buf.getvalue().decode("utf-8").splitlines()
            except UnicodeDecodeError:
                raise ValueError("not a text file")

            if offset is not None:
                lines = lines[offset - 1 :]
            if limit is not None:
                lines = lines[:limit]

            return "\n".join(lines)
        finally:
            await client.close()

    @webdav_safe
    async def append(
        self,
        path: str,
        content: str | None = None,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> None:
        """Append content to a file, creating it if missing. If the existing content does not end in a newline, one is inserted"""
        if content is None:
            content = ""
        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        self._check_read_only(self._get_rel_path(full_path))
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            res_path = _webdav_path(full_path)
            payload = content.encode("utf-8")
            for _attempt in range(2):
                exists, etag = await self._get_etag_state(client, res_path)
                if not exists:
                    if await self._conditional_create(client, res_path, payload):
                        return
                    continue
                etag = self._require_etag(etag, op="append")
                buf = BytesIO()
                await client.resource(res_path).read_from(buf)
                try:
                    existing = buf.getvalue().decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError("not a text file")
                if existing and not existing.endswith("\n"):
                    merged = existing + "\n" + content
                else:
                    merged = existing + content
                if await self._conditional_put(
                    client, res_path, merged.encode("utf-8"), etag
                ):
                    return
            raise ValueError(
                "file kept changing during append; concurrent writer conflict"
            )
        finally:
            await client.close()

    @webdav_safe
    async def edit(
        self,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> None:
        """Exact string replacement. Requires unique match unless replace_all=True."""
        if not old_string:
            raise ValueError("old_string cannot be empty")
        if old_string == new_string:
            raise ValueError("old_string and new_string must be different")

        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        self._check_read_only(self._get_rel_path(full_path))
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            res_path = _webdav_path(full_path)
            for _attempt in range(2):
                exists, etag = await self._get_etag_state(client, res_path)
                if not exists:
                    raise ValueError("file not found")
                etag = self._require_etag(etag, op="edit")
                buf = BytesIO()
                await client.resource(res_path).read_from(buf)
                try:
                    content = buf.getvalue().decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError("not a text file")

                count = content.count(old_string)
                if count == 0:
                    raise ValueError("String not found")
                if count > 1 and not replace_all:
                    raise ValueError(f"Found {count} matches, but replace_all is false")

                replacement_count = 1 if not replace_all else -1
                modified = content.replace(old_string, new_string, replacement_count)
                if await self._conditional_put(
                    client, res_path, modified.encode("utf-8"), etag
                ):
                    return
            raise ValueError(
                "file kept changing during edit; concurrent writer conflict"
            )
        finally:
            await client.close()

    @webdav_safe
    async def rm(
        self,
        paths: list[str],
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> list[dict]:
        """Delete files or directories. Each path is attempted independently and reported per path."""
        client = self._webdav_client()
        results: list[dict] = []
        try:
            await self._ensure_sandbox(client)
            for p in paths:
                try:
                    full_path = validate_path(p, self.valves)
                    self._check_not_sandbox_root(full_path)
                    await self._check_read_only_recursive(client, full_path)
                    await self._check_blacklisted_recursive(client, full_path)
                    await client.clean(_webdav_path(full_path))
                    results.append({"path": p, "result": "True"})
                except Exception as e:
                    results.append(
                        {
                            "path": p,
                            "result": "False",
                            "details": _sanitize(str(e), self._secrets()),
                        }
                    )
            return results
        finally:
            await client.close()

    async def _recursive_cp(
        self, client, src_full: str, dst_full: str, _copied: list | None = None
    ) -> None:
        """Recursively copy a file or directory.

        Args:
            _copied: internal list tracking successfully copied paths.
                     Populated on failure so the caller can see partial progress.
        """
        src_path = _webdav_path(src_full)
        dst_path = _webdav_path(dst_full)
        if _copied is None:
            _copied = []
        if await client.is_dir(src_path):
            try:
                await client.mkdir(dst_path, recursive=True)
            except Exception as mkdir_err:
                try:
                    await client.is_dir(dst_path)
                except Exception:
                    # The destination really is missing: surface the original
                    # mkdir failure, not the follow-up not-found check.
                    raise mkdir_err
            items = await client.list_files(src_path)
            src_stripped = _strip_leading_slash(src_full)
            for item in items:
                item_stripped = _strip_leading_slash(item).rstrip("/")
                if item_stripped == src_stripped:
                    continue
                name = os.path.basename(item_stripped)
                if not name:
                    continue
                await self._recursive_cp(
                    client,
                    src_full.rstrip("/") + "/" + name,
                    dst_full.rstrip("/") + "/" + name,
                    _copied,
                )
            _copied.append(dst_full)
        else:
            await client.copy(
                remote_path_from=src_path,
                remote_path_to=dst_path,
            )
            _copied.append(dst_full)

    @staticmethod
    def _dst_inside_src(src: str, dst: str) -> bool:
        """Return True if dst equals src or is a descendant of src."""
        s = _strip_leading_slash(src).rstrip("/")
        d = _strip_leading_slash(dst).rstrip("/")
        return d == s or d.startswith(s + "/")

    @webdav_safe
    async def mv(
        self,
        src: str,
        dst: str,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Move or rename a file or directory (recursive for directories)."""
        src_full = validate_path(src, self.valves)
        dst_full = validate_path(dst, self.valves)

        self._check_not_sandbox_root(src_full)
        self._check_not_sandbox_root(dst_full)
        # dst read-only is enforced by _check_read_only_recursive below,
        # which starts with the same root check.

        if self._dst_inside_src(src_full, dst_full):
            raise ValueError("destination is inside or equal to source")

        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            await self._check_read_only_recursive(client, src_full)
            await self._check_blacklisted_recursive(client, src_full)
            self._check_blacklisted(self._get_rel_path(dst_full))
            await self._check_read_only_recursive(client, dst_full, missing_ok=True)
            await client.move(
                remote_path_from=_webdav_path(src_full),
                remote_path_to=_webdav_path(dst_full),
                overwrite=True,
            )
        finally:
            await client.close()

    @webdav_safe
    async def cp(
        self,
        src: str,
        dst: str,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Copy a file or directory recursively."""
        src_full = validate_path(src, self.valves)
        dst_full = validate_path(dst, self.valves)

        if self._dst_inside_src(src_full, dst_full):
            raise ValueError("destination is inside or equal to source")

        # dst read-only is enforced by _check_read_only_recursive below,
        # which starts with the same root check.

        client = self._webdav_client()
        copied: list[str] = []
        try:
            await self._ensure_sandbox(client)
            await self._check_blacklisted_recursive(client, src_full)
            self._check_blacklisted(self._get_rel_path(dst_full))
            await self._check_read_only_recursive(client, dst_full, missing_ok=True)
            await self._recursive_cp(client, src_full, dst_full, copied)
        except Exception as e:
            if copied:
                # Embed str(e): _safe reports str() of this ValueError, so
                # the cause must be in the message for the model to see why
                # the copy failed. `from e` preserves it for tracebacks.
                raise ValueError(
                    f"partial copy: {len(copied)} path(s) copied before failure: {e}"
                ) from e
            raise
        finally:
            await client.close()

    @webdav_safe
    async def stat(
        self,
        path: str,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> dict:
        """Check a path: exists, isdir, size, modified, created."""
        if not path:
            raise ValueError("path cannot be empty")
        full_path = validate_path(path, self.valves)
        self._check_blacklisted(self._get_rel_path(full_path))
        rel = self._get_rel_path(full_path)
        client = self._webdav_client()
        try:
            await self._ensure_sandbox(client)
            res_path = _webdav_path(full_path)
            try:
                info = await client.info(res_path)
            except RemoteResourceNotFoundError:
                return {
                    "path": rel,
                    "exists": False,
                    "isdir": False,
                    "size": None,
                    "size_bytes": None,
                    "modified": None,
                    "created": None,
                }
            raw_size = info.get("size")
            try:
                size_bytes: int | None = int(raw_size)
            except (TypeError, ValueError):
                size_bytes = None
            return {
                "path": rel,
                "exists": True,
                "isdir": await client.is_dir(res_path),
                "size": self._format_size(info.get("size", "0")),
                "size_bytes": size_bytes,
                "modified": self._format_datetime(info.get("modified", "")),
                "created": self._format_datetime(info.get("created", "")),
            }
        finally:
            await client.close()

    # ============================================================
    # TASK OPERATIONS
    # ============================================================

    @caldav_safe
    async def tasks(
        self,
        list_name: str | None = None,
        include_uid: bool = False,
        include_completed: bool = False,
        __event_emitter__=None,
        __user__: dict = {},
        __messages__: list = [],
    ) -> list[dict]:
        """get tasks from a list. Completed tasks are hidden unless
        include_completed=True (this includes the filed occurrences of
        completed recurring tasks).

        :param include_uid: Include task uids in the results, so tasks can
        be targeted by uid later.
        """
        list_name = list_name or self.valves.DEFAULT_TASK_LIST
        if not is_whitelisted(self.valves.TASK_LIST_WHITELIST, list_name):
            raise Exception(f"{list_name!r} not whitelisted")

        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, list_name)
            todos = await cal.todos(include_completed=include_completed)

            # Build flat task map.
            def _task_val(comp, key: str):
                v = comp.get(key)
                if v is None:
                    return None
                if key == "due":
                    return v.dt.isoformat() if hasattr(v, "dt") else str(v)
                return str(v)

            task_map: dict[str, dict] = {}
            for todo in todos:
                uid = str(todo.component["uid"])
                parent_id = _get_parent_uid(todo.component)

                # omit null fields entirely to keep tool output lean
                task_map[uid] = {
                    key: val
                    for key in [
                        "summary",
                        "description",
                        "location",
                        "url",
                        "priority",
                        "status",
                        "percent-complete",
                        "due",
                    ]
                    if (val := _task_val(todo.component, key)) is not None
                }
                if parent_id is not None:
                    task_map[uid]["related-to"] = parent_id

            # Build parent->children map.
            subtasks_map: dict[str, list[str]] = {}
            for uid, task_data in task_map.items():
                parent_id = task_data.get("related-to")
                if parent_id and parent_id in task_map:
                    subtasks_map.setdefault(parent_id, []).append(uid)

            def build_subtree(task_id, _visited: set | None = None):
                if _visited is None:
                    _visited = set()
                if task_id in _visited:
                    return {"cyclic": True}
                _visited = _visited | {task_id}
                task_data = task_map.get(task_id)
                if not task_data:
                    if include_uid:
                        return {"uid": task_id, "missing": True}
                    return {"missing": True}
                node = {k: v for k, v in task_data.items() if k != "related-to"}
                if include_uid:
                    node = {"uid": task_id, **node}
                if task_id in subtasks_map:
                    node["subtasks"] = [
                        build_subtree(child_id, _visited)
                        for child_id in subtasks_map[task_id]
                    ]
                return node

            # Collect root tasks (no parent or parent not in map).
            tree = []
            for task_id, task_data in task_map.items():
                parent_id = task_data.get("related-to")
                if not parent_id or parent_id not in task_map:
                    tree.append(build_subtree(task_id))

            return tree

        finally:
            await client.close()

    @caldav_safe
    async def add_task(
        self,
        summary: str,
        list_name: str | None = None,
        priority: int | None = 0,
        description: str | None = None,
        categories: list[str] | None = None,
        url: str | None = None,
        location: str | None = None,
        parent: str | None = None,
        due: str | None = None,
        start: str | None = None,
        rrule: str | None = None,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> dict:
        """Add a task. Use parent (a task's uid or summary) to make a subtask.
        rrule makes it recurring (e.g. 'FREQ=DAILY;COUNT=5').
        Returns {uid, summary} so the new task can be targeted by uid."""
        list_name = list_name or self.valves.DEFAULT_TASK_LIST
        if not is_whitelisted(self.valves.TASK_LIST_WHITELIST, list_name):
            raise Exception(f"{list_name!r} not whitelisted")

        zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)

        def _iso_to_dt(value: str, label: str) -> datetime:
            try:
                dt = datetime.fromisoformat(value)
            except (TypeError, ValueError):
                raise ValueError(f"{label} must be an ISO 8601 date or datetime")
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=zi)
            return dt

        uid = str(uuid.uuid4())
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, list_name)
            kwargs = {
                "uid": uid,
                "summary": summary,
                "priority": max(0, min(9, int(priority or 0))),
                "description": description,
                "categories": categories,
                "url": url,
                "location": location,
            }
            if due:
                kwargs["due"] = _iso_to_dt(due, "due")
            if start:
                kwargs["dtstart"] = _iso_to_dt(start, "start")
            if rrule:
                kwargs["rrule"] = _parse_rrule(rrule)
            if parent:
                kwargs["parent"] = [await self._resolve_task_uid(cal, parent)]
            await cal.save_todo(**kwargs)
            return {"uid": uid, "summary": summary}
        finally:
            await client.close()

    @caldav_safe
    async def edit_task(
        self,
        summary: str | None = None,
        uid: str | None = None,
        due: str | None = None,
        description_contains: str | None = None,
        new_summary: str | None = None,
        list_name: str | None = None,
        new_priority: int | None = None,
        new_location: str | None = None,
        new_description: str | None = None,
        new_url: str | None = None,
        new_categories: list[str] | None = None,
        new_related_to: str | None = None,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Edit a task. Exactly one of uid (exact) or summary is required. Only
        provided fields change. If more than one task shares a summary, pass
        its due date and/or description_contains (a substring of its
        description) to pick one. new_related_to: parent task's uid or summary
        (reparenting is cycle-safe)."""
        list_name = list_name or self.valves.DEFAULT_TASK_LIST
        if not is_whitelisted(self.valves.TASK_LIST_WHITELIST, list_name):
            raise Exception(f"{list_name!r} not whitelisted")

        zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, list_name)
            # The target lookup, the parent resolution, and the cycle walk
            # below all read the same todos, and every cal.todos() call is a
            # full collection download — so fetch once and reuse.
            if uid:
                todos = await cal.todos()
                todo = await self._find_task_by_uid(cal, uid, todos)
            elif summary:
                todos = await cal.todos()
                todo = await self._find_task_by_summary(
                    cal,
                    summary,
                    due=due,
                    description_contains=description_contains,
                    todos=todos,
                    tz=zi,
                )
            else:
                raise ValueError("provide uid or summary")

            if new_summary is not None:
                todo.component["summary"] = new_summary.strip()
            if new_location is not None:
                todo.component["location"] = new_location
            if new_description is not None:
                todo.component["description"] = new_description
            if new_categories is not None:
                todo.component["categories"] = new_categories
            if new_priority is not None:
                # Coerce like add_task, so a model-supplied "5" is clamped
                # instead of raising TypeError on the min/max comparison.
                todo.component["priority"] = max(0, min(9, int(new_priority)))
            if new_url is not None:
                todo.component["url"] = new_url

            # Set parent with cycle detection.
            if new_related_to:
                my_uid = str(todo.component["uid"])
                parent_uid = await self._resolve_task_uid(cal, new_related_to, todos)
                if parent_uid == my_uid:
                    raise ValueError("task cannot be its own parent")

                # Build ancestor chain to detect cycles.
                parent_map: dict[str, str] = {}
                for t in todos:
                    tid = str(t.component["uid"])
                    rel_parent = _get_parent_uid(t.component)
                    if rel_parent is not None:
                        parent_map[tid] = rel_parent

                visited = {my_uid}
                cur = parent_uid
                while cur in parent_map and cur not in visited:
                    visited.add(cur)
                    cur = parent_map[cur]
                if cur in visited:
                    raise ValueError(
                        "setting this parent would create a circular reference"
                    )
                todo.component.pop("related-to", None)
                todo.component.add(
                    "related-to", parent_uid, parameters={"RELTYPE": "PARENT"}
                )

            await todo.save()
        finally:
            await client.close()

    @caldav_safe
    async def complete_task(
        self,
        summary: str | None = None,
        uid: str | None = None,
        due: str | None = None,
        description_contains: str | None = None,
        list_name: str | None = None,
        entire_series: bool = False,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> str:
        """Mark a task as completed. Exactly one of uid (exact) or summary is
        required. Completing one occurrence of a recurring task files that occurrence
        as a separate completed task (hidden from tasks() unless
        include_completed=True) and continues the series; the series' next
        due is measured from the completion time (flexible deadline).
        entire_series=True ends the whole series."""
        list_name = list_name or self.valves.DEFAULT_TASK_LIST
        if not is_whitelisted(self.valves.TASK_LIST_WHITELIST, list_name):
            raise Exception(f"{list_name!r} not whitelisted")

        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, list_name)
            zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
            if uid:
                todo = await self._find_task_by_uid(cal, uid)
            elif summary:
                todo = await self._find_task_by_summary(
                    cal,
                    summary,
                    due=due,
                    description_contains=description_contains,
                    tz=zi,
                )
            else:
                raise ValueError("provide uid or summary")
            comp = todo.component
            label = str(comp.get("summary") or summary or "task")

            # STATUS is optional in RFC 5545 and caldav's save_todo() doesn't
            # emit it, so an absent STATUS means "still open". The old
            # `== "NEEDS-ACTION"` gate therefore skipped exactly the tasks this
            # tool creates: it saved an unchanged todo and reported success.
            if str(comp.get("status") or "").upper() == "COMPLETED":
                return f"{label} (already completed)"

            now = datetime.now(timezone.utc).replace(microsecond=0)

            # Marking a recurring master COMPLETED ends the entire series,
            # because STATUS applies to the series. Default to completing just
            # the current occurrence: caldav files an independent completed
            # copy and advances the master to its next occurrence. If the
            # series is exhausted (COUNT down to one, UNTIL in the past) or
            # malformed, fall through to a plain completion.
            series_ended_fallback = False
            if "RRULE" in comp and not entire_series:
                # caldav's "safe" mode files the done occurrence as a
                # standalone todo whose link to the master is lost. Re-run
                # its pure build step so the filed copy can carry
                # X-OWUINC-COMPLETION-OF back to the master; delete_task
                # sweeps filed copies by that property.
                build_copy = getattr(todo, "_build_recurring_safe_completed", None)
                try:
                    copy = build_copy(now) if build_copy is not None else None
                except (ValueError, NotImplementedError):
                    # Only caldav's recognized "this recurrence cannot be
                    # modeled" signals (malformed RRULE -> ValueError, exotic
                    # recurrence shapes -> NotImplementedError) fall back to a
                    # plain completion. Any other failure — network, auth, 5xx
                    # or an unexpected bug — must surface; otherwise a transient
                    # error would silently mark the whole series completed.
                    copy = None
                if copy is not None:
                    copy.icalendar_component.add(
                        "x-owuinc-completion-of", str(comp.get("uid"))
                    )
                    await copy.save()
                    await todo.save()
                    return f"{label} (occurrence completed; series continues)"
                if build_copy is None:
                    # caldav without the pure build step: use the library's
                    # bundled save sequence (the filed copy stays unlinked).
                    try:
                        result = todo.complete(
                            completion_timestamp=now,
                            handle_rrule=True,
                            rrule_mode="safe",
                        )
                        if inspect.isawaitable(result):
                            await result
                        return f"{label} (occurrence completed; series continues)"
                    except (ValueError, NotImplementedError):
                        pass

                # Both fallbacks above failed on known-unsupported recurrence
                # (malformed or exotic RRULE); the plain completion below ends
                # the whole series. Say so: a bare label would read as an
                # ordinary one-off completion.
                series_ended_fallback = True

            if "RRULE" in comp:
                comp.pop("rrule", None)  # a completed series must not recur
            for key, value in (
                ("status", "COMPLETED"),
                ("percent-complete", 100),
                ("completed", now),
                ("last-modified", now),
            ):
                comp.pop(key, None)  # add() appends, so drop any existing value
                comp.add(key, value)

            await todo.save()
            if entire_series or series_ended_fallback:
                return f"{label} (series ended)"
            return label
        finally:
            await client.close()

    @caldav_safe
    async def delete_task(
        self,
        summary: str | None = None,
        uid: str | None = None,
        due: str | None = None,
        description_contains: str | None = None,
        list_name: str | None = None,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Delete a task. Exactly one of uid (exact) or summary is required.
        If more than one task shares a summary, pass due and/or description_contains to
        disambiguate. Also removes the completed occurrences that
        complete_task filed under a recurring task."""
        list_name = list_name or self.valves.DEFAULT_TASK_LIST
        if not is_whitelisted(self.valves.TASK_LIST_WHITELIST, list_name):
            raise Exception(f"{list_name!r} not whitelisted")

        zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, list_name)
            if uid:
                todo = await self._find_task_by_uid(cal, uid)
            elif summary:
                todo = await self._find_task_by_summary(
                    cal,
                    summary,
                    due=due,
                    description_contains=description_contains,
                    tz=zi,
                )
            else:
                raise ValueError("provide uid or summary")
            target_uid = str(todo.component["uid"])
            await todo.delete()
            # complete_task files each completed occurrence of a recurring
            # task as a standalone todo tagged X-OWUINC-COMPLETION-OF with
            # the master's uid; remove those too so deleting a series (or a
            # series that completed itself) leaves no orphans behind.
            for other in await cal.todos(include_completed=True):
                other_uid = other.component.get("uid")
                if other_uid is None or str(other_uid) == target_uid:
                    continue
                if (
                    str(other.component.get("x-owuinc-completion-of") or "")
                    == target_uid
                ):
                    await other.delete()
        finally:
            await client.close()

    # ============================================================
    # CALENDAR EVENT OPERATIONS
    # ============================================================

    @caldav_safe
    async def create_calendar_event(
        self,
        summary: str,
        calendar_name: str | None = None,
        start: str | None = None,
        end: str | None = None,
        description: str | None = None,
        location: str | None = None,
        alarms: list[str] | None = None,
        rrule: str | None = None,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> dict:
        """Create an event. alarms are relative offsets e.g. ['0min', '15min', '1h', '3d', '2w']. Default: ['0min'].
        Returns {uid, summary} so the new event can be targeted by uid."""
        if alarms is None:
            alarms = ["0min"]
        calendar_name = calendar_name or self.valves.DEFAULT_CALENDAR
        if not is_whitelisted(self.valves.CALENDAR_WHITELIST, calendar_name):
            raise Exception(f"{calendar_name!r} not in whitelist")

        parsed_rrule = _parse_rrule(rrule) if rrule else None

        zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
        now = datetime.now(zi).replace(second=0, microsecond=0)
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, calendar_name)

            uid = str(uuid.uuid4())
            e = Event()
            e.add("uid", uid)
            e.add("summary", summary)
            e.add("dtstamp", now)
            e.add("created", now)
            e.add("last-modified", now)

            # Start/end: default now/now+1h; apply user timezone if naive.
            # Date-only values create all-day events (DTSTART;VALUE=DATE).
            date_only = r"\d{4}-\d{2}-\d{2}"
            start_s = start.strip() if start else ""
            end_s = end.strip() if end else ""
            if start_s and re.fullmatch(date_only, start_s):
                if end_s and not re.fullmatch(date_only, end_s):
                    raise ValueError(
                        "all-day start (date-only) requires a date-only end"
                    )
                day_start = date.fromisoformat(start_s)
                # Omitted end means a single day (inclusive end == start day).
                day_end = date.fromisoformat(end_s) if end_s else day_start
                if day_end < day_start:
                    raise ValueError("end must not be before start")
                e.add("dtstart", day_start)
                # DTEND is exclusive for all-day events; inclusive user intent.
                # A one-day event (start==day_end) serializes DTEND = start + 1.
                e.add("dtend", day_end + timedelta(days=1))
            else:
                dtstart = datetime.fromisoformat(start) if start else now
                if dtstart.tzinfo is None:
                    dtstart = dtstart.replace(tzinfo=zi)
                dtend = (
                    datetime.fromisoformat(end)
                    if end
                    else dtstart + timedelta(hours=1.0)
                )
                if dtend.tzinfo is None:
                    dtend = dtend.replace(tzinfo=zi)
                if dtend <= dtstart:
                    raise ValueError("end must be after start")
                e.add("dtstart", dtstart)
                e.add("dtend", dtend)

            if description:
                e.add("description", description)
            if location:
                e.add("location", location)
            if parsed_rrule is not None:
                e.add("rrule", parsed_rrule)

            # Add alarm triggers.
            if alarms:
                for r in parse_reminders(alarms):
                    a = Alarm()
                    a.add("action", "DISPLAY")
                    a.add("trigger", timedelta(minutes=-r.get("minutes")))
                    a.add("description", summary)
                    e.add_component(a)

            await cal.save_event(ical=e)
            return {"uid": uid, "summary": summary}
        finally:
            await client.close()

    @caldav_safe
    async def edit_calendar_event(
        self,
        summary: str | None = None,
        uid: str | None = None,
        __user__: dict = {},
        on_date: str | None = None,
        description_contains: str | None = None,
        calendar_name: str | None = None,
        new_summary: str | None = None,
        new_start: str | None = None,
        new_end: str | None = None,
        new_description: str | None = None,
        new_location: str | None = None,
        new_alarms: list[str] | None = None,
        new_rrule: str | None = None,
        remove_rrule: bool = False,
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Edit an event. Exactly one of uid (exact) or summary is required. Only provided fields change. new_alarms: replaces all existing alarms."""
        calendar_name = calendar_name or self.valves.DEFAULT_CALENDAR
        if not is_whitelisted(self.valves.CALENDAR_WHITELIST, calendar_name):
            raise Exception(f"{calendar_name!r} not in whitelist")
        if remove_rrule and new_rrule:
            raise ValueError("pass either new_rrule or remove_rrule, not both")

        parsed_rrule = _parse_rrule(new_rrule) if new_rrule else None

        zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, calendar_name)
            if uid:
                e = await self._find_event_by_uid(cal, uid)
            elif summary:
                e = await self._find_event_by_summary(
                    cal,
                    summary,
                    on_date=on_date,
                    description_contains=description_contains,
                    tz=zi,
                )
            else:
                raise ValueError("provide uid or summary")

            start_s = new_start.strip() if new_start else ""
            end_s = new_end.strip() if new_end else ""
            if start_s or end_s:
                date_only = r"\d{4}-\d{2}-\d{2}"

                def _parse_new(value: str) -> date | datetime:
                    if re.fullmatch(date_only, value):
                        return date.fromisoformat(value)
                    dt = datetime.fromisoformat(value)
                    return dt.replace(tzinfo=zi) if dt.tzinfo is None else dt

                new_sv: date | datetime | None = (
                    _parse_new(start_s) if start_s else None
                )
                new_ev: date | datetime | None = _parse_new(end_s) if end_s else None

                def _prop_dt(name: str) -> Any:
                    # component.get() returns a vDDDTypes wrapper; .dt is
                    # the native date/datetime.
                    val = e.component.get(name)
                    return val.dt if hasattr(val, "dt") else val

                old_s = _prop_dt("dtstart")
                old_e = _prop_dt("dtend")
                eff_s = new_sv if new_sv is not None else old_s
                eff_e = new_ev if new_ev is not None else old_e
                s_day = _as_date_only(eff_s)
                e_day = _as_date_only(eff_e)
                if eff_e is not None and (s_day is None) != (e_day is None):
                    raise ValueError(
                        "start and end must both be date-only or both datetime"
                    )

                if s_day is not None:
                    # All-day: DTEND is exclusive, user-facing end is inclusive.
                    old_day = _as_date_only(old_s)
                    if isinstance(new_ev, date):
                        day_end: Any = new_ev + timedelta(days=1)
                    else:
                        day_end = old_e
                        if day_end is not None and old_day is not None:
                            # Start-only move: shift the end to keep the
                            # event's length instead of failing.
                            day_end = day_end + (s_day - old_day)
                    if day_end is not None and day_end <= s_day:
                        raise ValueError("end must not be before start")
                    e.component.pop("dtstart", None)
                    e.component.pop("dtend", None)
                    e.component.pop("duration", None)
                    e.component.add("dtstart", s_day)
                    if day_end is not None:
                        e.component.add("dtend", day_end)
                else:
                    if not isinstance(eff_s, datetime):
                        raise ValueError(
                            "new_start must be an ISO 8601 date or datetime"
                        )
                    s_dt = eff_s if eff_s.tzinfo else eff_s.replace(tzinfo=zi)
                    e_dt: datetime | None = None
                    shifted = False
                    if eff_e is not None:
                        if not isinstance(eff_e, datetime):
                            raise ValueError(
                                "new_end must be an ISO 8601 date or datetime"
                            )
                        e_dt = eff_e if eff_e.tzinfo else eff_e.replace(tzinfo=zi)
                        if new_ev is None and new_sv is not None:
                            old_dt = old_s if isinstance(old_s, datetime) else None
                            if old_dt is not None:
                                old_aware = (
                                    old_dt
                                    if old_dt.tzinfo
                                    else old_dt.replace(tzinfo=zi)
                                )
                                # Wall-clock addition on a ZoneInfo-aware
                                # datetime re-derives the offset, so a shift
                                # landing in a DST fold silently loses an
                                # hour. Shift in absolute time instead.
                                delta = s_dt - old_aware
                                e_dt = (
                                    e_dt.astimezone(timezone.utc) + delta
                                ).astimezone(zi)
                                shifted = True
                        if e_dt <= s_dt:
                            raise ValueError("end must be after start")
                    if start_s:
                        e.component.pop("dtstart", None)
                        e.component.add("dtstart", s_dt)
                    if (end_s or shifted) and e_dt is not None:
                        e.component.pop("dtend", None)
                        e.component.pop("duration", None)
                        e.component.add("dtend", e_dt)
            if new_summary is not None:
                e.component["summary"] = new_summary.strip()
            if new_location is not None:
                e.component["location"] = new_location
            if new_description is not None:
                e.component["description"] = new_description

            # Recurrence is only touched on explicit request. The old code
            # popped RRULE whenever new_rrule was omitted, so editing the
            # location of a weekly meeting quietly turned it into a one-off.
            if remove_rrule:
                e.component.pop("rrule", None)
            elif parsed_rrule is not None:
                e.component.pop("rrule", None)
                e.component.add("rrule", parsed_rrule)

            if new_alarms is not None:
                valarm_subs = [
                    sub for sub in e.component.subcomponents if sub.name == "VALARM"
                ]
                for sub in valarm_subs[:]:
                    e.component.subcomponents.remove(sub)
                for reminder in parse_reminders(new_alarms):
                    a = Alarm()
                    a.add("action", "DISPLAY")
                    a.add("trigger", timedelta(minutes=-reminder.get("minutes")))
                    a.add("description", e.component["summary"])
                    e.component.add_component(a)

            # Bump SEQUENCE/LAST-MODIFIED so sync clients notice the change.
            seq = int(e.component.get("sequence", 0) or 0)
            e.component.pop("sequence", None)
            e.component.add("sequence", seq + 1)
            e.component.pop("last-modified", None)
            e.component.add("last-modified", datetime.now(timezone.utc))

            await e.save()
        finally:
            await client.close()

    @caldav_safe
    async def calendar_events(
        self,
        calendar_name: str | None = None,
        start: str | None = None,
        days: int = 30,
        include_uid: bool = False,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> list[dict]:
        """Retrieve events from a calendar (next 30 days by default).

        :param include_uid: Include event uids in the results, so events
        can be targeted by uid later.
        """
        calendar_name = calendar_name or self.valves.DEFAULT_CALENDAR
        if not is_whitelisted(self.valves.CALENDAR_WHITELIST, calendar_name):
            raise Exception(f"{calendar_name!r} not in whitelist")
        days = max(1, min(int(days), 365))

        event_data = []
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, calendar_name)
            tz = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
            if start:
                try:
                    window_start: datetime = datetime.fromisoformat(start)
                except (TypeError, ValueError):
                    raise ValueError("start must be an ISO 8601 date or datetime")
                if window_start.tzinfo is None:
                    window_start = window_start.replace(tzinfo=tz)
            else:
                window_start = datetime.now(tz)
            window_end = window_start + timedelta(days=days)
            events = await cal.search(
                start=window_start,
                end=window_end,
                expand=False,
                event=True,
            )

            def _ignores_time_range(items) -> bool:
                """True if a non-recurring result clearly lies outside the
                requested window, proving the server did not honour the
                time-range filter (recurring masters legitimately precede the
                window, so they are not counted)."""
                for it in items:
                    cc = it.component
                    if (
                        cc.get("recurrence-id") is not None
                        or cc.get("rrule") is not None
                    ):
                        continue
                    ds = cc.get("dtstart")
                    if ds is None:
                        continue
                    de = cc.get("dtend")
                    ev_start = _to_aware(ds.dt, tz)
                    ev_end = _to_aware(de.dt, tz) if de else ev_start
                    if ev_end < window_start or ev_start > window_end:
                        return True
                return False

            if not events or _ignores_time_range(events):
                # Nothing back, or items outside the window: the server ignored
                # or misapplied the time-range filter (Radicale is a known
                # offender), so this set is untrustworthy and may even be
                # partial. Refetch the authoritative full list and let the
                # client-side window checks below do the filtering.
                events = await cal.events()

            # Group components by uid so RECURRENCE-ID overrides render
            # together with their master (servers return overrides as
            # separate VEVENT components).
            by_uid: dict[str, list] = {}
            for e in events:
                by_uid.setdefault(str(e.component.get("uid") or ""), []).append(e)

            for e in events:
                comp = e.component
                if comp.get("recurrence-id") is not None:
                    continue  # rendered via its master series below

                event_dict: dict[str, str | list[str]] = {}

                if include_uid:
                    event_dict["uid"] = str(comp.get("uid") or "")

                for field in ["summary", "description", "location", "organizer", "url"]:
                    if val := comp.get(field):
                        event_dict[field] = str(val)

                if cats := comp.get("categories"):
                    event_dict["categories"] = [str(c) for c in cats.cats]

                if comp.alarms.times:
                    event_dict["alarms"] = [
                        str(time.trigger) for time in comp.alarms.times
                    ]

                dtstart_val = comp.get("dtstart")
                dtend_val = comp.get("dtend")

                if comp.get("rrule") is None:
                    # One-off: keep only if it overlaps the window, even when
                    # the server ignored the time-range filter.
                    if dtstart_val:
                        ev_start = _to_aware(dtstart_val.dt, tz)
                        ev_end = _to_aware(dtend_val.dt, tz) if dtend_val else ev_start
                        if ev_end < window_start or ev_start > window_end:
                            continue
                        event_dict["dtstart"] = dtstart_val.dt.isoformat()
                    if dtend_val:
                        event_dict["dtend"] = dtend_val.dt.isoformat()
                    event_data.append(event_dict)
                    continue

                # Recurring: expand into every occurrence inside the window,
                # honoring EXDATE exclusions and RECURRENCE-ID overrides.
                # (expand=True is server-side and unsupported by many
                # servers, e.g. Radicale, so the expansion happens here.)
                uid_group = by_uid.get(str(comp.get("uid") or ""), [])
                event_data.extend(
                    _render_recurring_series(
                        comp,
                        [sib.component for sib in uid_group],
                        tz,
                        window_start,
                        window_end,
                        event_dict,
                    )
                )

            return event_data
        finally:
            await client.close()

    @caldav_safe
    async def delete_calendar_event(
        self,
        summary: str | None = None,
        uid: str | None = None,
        on_date: str | None = None,
        description_contains: str | None = None,
        calendar_name: str | None = None,
        __user__: dict = {},
        __event_emitter__=None,
        __messages__: list = [],
    ) -> None:
        """Delete an event, by uid (exact) or by summary."""
        calendar_name = calendar_name or self.valves.DEFAULT_CALENDAR
        if not is_whitelisted(self.valves.CALENDAR_WHITELIST, calendar_name):
            raise Exception(f"{calendar_name!r} not in whitelist")

        zi = _resolve_timezone(__user__, self.valves.DEFAULT_TIMEZONE)
        client = await self._caldav_client()
        try:
            principal = await client.principal()
            cal = await self._get_calendar(principal, calendar_name)
            if uid:
                event = await self._find_event_by_uid(cal, uid)
            elif summary:
                event = await self._find_event_by_summary(
                    cal,
                    summary,
                    on_date=on_date,
                    description_contains=description_contains,
                    tz=zi,
                )
            else:
                raise ValueError("provide uid or summary")
            await event.delete()
        finally:
            await client.close()
