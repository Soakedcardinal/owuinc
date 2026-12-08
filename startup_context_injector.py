"""
title: startup_context_injector
author: Soakedcardinal
git_url: https://github.com/soakedcardinal/owuinc
description: Injects files from nextcloud as system instructions on every request.
requirements: aiowebdav2>=0.6.2,aiohttp>=3.13,tiktoken>=0.13,tzdata>=2026.4,pydantic>=2
version: 4.2.1
license: MIT
"""

import asyncio
import logging
import os
import re
import urllib.parse
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import List, Optional
from zoneinfo import ZoneInfo

import tiktoken
from aiohttp import ClientTimeout
from aiowebdav2 import Client as WebDAVClient
from aiowebdav2.client import ClientOptions
from aiowebdav2.exceptions import WebDavError
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# tiktoken ships with OpenWebUI, so the encoder is always available here.
_tokenizer = tiktoken.get_encoding("cl100k_base")

# Invalid TIMEZONE values already warned about: the valve is operator
# configuration, a typo would otherwise be invisible (wrong daily-log date)
# and would log once per request without this.
_TZ_WARNED: set[str] = set()

# path -> (etag, content). Freshness is always decided by the server via
# If-None-Match conditional GETs — a changed file is re-downloaded in full on
# the very next call; only re-transmission of unchanged bytes is skipped.
_ETAG_CACHE: "OrderedDict[tuple[str, str], tuple[str, str]]" = OrderedDict()
_ETAG_CACHE_MAX = 256


def _token_count(text: str) -> int:
    """Count tokens using tiktoken's cl100k_base encoder."""
    return len(_tokenizer.encode(text))


# The injected context travels as its own system message — never merged
# into the operator's prompt — so no wrapper comment is emitted into the
# prompt text at all. A previous injection from an earlier provider call of
# the same turn is found structurally: our messages always open with the
# <file path="..."> wrapper, which no operator prompt
# does. The marker regexes below remain only to strip blocks an older
# (marker-wrapping) version merged into the operator prompt.
_CTX_TOKEN = "7f3c9ab2d41e"
_CTX_BEGIN = f"<!-- owuinc:context:begin:{_CTX_TOKEN} -->"
_CTX_END = f"<!-- owuinc:context:end:{_CTX_TOKEN} -->"
_CTX_BEGIN_LEGACY = "<!-- owuinc:context:begin -->"
_CTX_END_LEGACY = "<!-- owuinc:context:end -->"
_CTX_BLOCK_RE = re.compile(
    re.escape(_CTX_BEGIN)
    + r".*?"
    + re.escape(_CTX_END)
    + "|"
    + re.escape(_CTX_BEGIN_LEGACY)
    + r".*?"
    + re.escape(_CTX_END_LEGACY),
    re.DOTALL,
)

# <current_time> and <session_start> kept only so in-flight bodies from
# older versions (the time line, the older name) are still recognized
# across a hot reload.
_INJECTED_LEAD_RE = re.compile(r'^(?:<file path="|<current_time>|<session_start>)')


def _is_turn_start(messages: list) -> bool:
    """True only for the first provider call of a user turn.

    OpenWebUI re-runs the request hook once per provider call in a
    tool-calling loop; continuation calls end with an assistant or tool
    message instead of the user message.
    """
    return bool(messages) and messages[-1].get("role") == "user"


def _sanitize_content(content: str) -> str:
    """Escape markup metacharacters in downloaded content.

    The content is embedded verbatim inside a ``<file>`` wrapper in the system
    prompt, so a literal ``</file>`` (or a forged ``<file ...>`` / context
    marker) in a file could break out of the wrapper and corrupt the injected
    prompt. Escaping ``&``, ``<`` and ``>`` keeps the wrapper structurally
    intact and the path-tag semantics unchanged; the text is still readable.
    """
    return content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _try_inject(
    contexts: list[str],
    injected_info: list[dict],
    filename: str,
    content: Optional[str],
    count_tokens: bool = True,
):
    """Wrap downloaded content in XML tags and append to contexts.

    Returns a dict with name/tokens if injected, None otherwise. The token
    count feeds the UI status line only, so callers that will not emit a
    status may pass count_tokens=False and skip the (CPU-costly) encode.
    """
    if content:
        # Filenames may contain '/' (daily logs) or other characters that
        # make them invalid as raw tag names, so use an attribute instead.
        safe = filename.replace("<", "").replace(">", "").replace('"', "")
        body = _sanitize_content(content)
        contexts.append(f'<file path="{safe}">\n{body}\n</file>')
        info = {
            "name": filename,
            "tokens": _token_count(body) if count_tokens else 0,
        }
        injected_info.append(info)
        return info
    return None


def is_blacklisted(blacklist: str, path: str) -> bool:
    """Check if path is under any blacklisted directory prefix.

    Mirrors the owuinc tool's FILE_BLACKLIST semantics exactly: entries are
    normalized (stripped), and matching is boundary-safe (path == prefix or
    path starts with prefix + "/").
    """
    if not blacklist:
        return False
    cleaned = {s.strip().strip("/") for s in blacklist.split(",") if s.strip()}
    cleaned.discard("")
    for prefix in cleaned:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _webdav_path(p: str) -> str:
    """Ensure path has leading / for aiowebdav2."""
    return p if p.startswith("/") else "/" + p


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
    prefix is admin-set, but validate_path only checks the read path, never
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

    NOTE: Read-only here — paths are used only to download files from WebDAV,
    so SANDBOX_DIR is never created. A SANDBOX_DIR of "" or "." means the
    Nextcloud root (prefix "/").

    Args:
        path: User-provided path (can be relative, absolute, or empty)
        valves: Configuration object with SANDBOX_DIR setting

    Returns:
        Full WebDAV path prefixed with sandbox directory
        (e.g., "owuinc/Documents/file.py")

    Raises:
        Exception: If path contains traversal attempts ("..")

    Examples:
        validate_path("", valves)           # -> "owuinc/"
        validate_path(".", valves)          # -> "owuinc/"
        validate_path("/", valves)          # -> "owuinc/"
        validate_path("Documents/", valves) # -> "owuinc/Documents/"
        validate_path("/etc", valves)       # -> "owuinc/etc" (strips leading /)
        validate_path("../etc", valves)     # -> Exception (traversal blocked)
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


class Filter:
    def _merge_user_valves(self, admin, user, user_valves_cls):
        """Overlay per-user valves onto the admin-configured instance valves.

        A user valve wins only when it differs from the UserValves schema
        default: a user who has configured nothing keeps every admin-set
        value. Fields that exist only on Valves (the connection layer and
        policy valves) are never overridable: keys outside the UserValves
        schema are ignored, even in a forged __user__ dict. The merged
        valves are returned as a new instance; `admin` is never mutated.
        """
        if user is None:
            return admin
        data = user.model_dump() if isinstance(user, BaseModel) else dict(user)
        overrides = {
            key: data[key]
            for key, field in user_valves_cls.model_fields.items()
            if key in type(admin).model_fields
            and key in data
            and data[key] != field.default
        }
        if not overrides:
            logger.warning(
                "injector merge: 0 overrides (user keys=%s)", sorted(data.keys())
            )
            return admin
        merged = admin.model_dump()
        merged.update(overrides)
        logger.warning(
            "injector merge: overrides=%s webdav_user_len=%d",
            sorted(overrides.keys()),
            len(merged.get("WEBDAV_USERNAME") or ""),
        )
        return type(admin)(**merged)

    """OWUI Filter that auto-injects system files as context before every LLM request.

    Prepends all as system messages in the chat body.
    """

    valves: "Valves"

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
                "Folder the injected files live in. Must match the owuinc tool's "
                "SANDBOX_DIR."
            ),
        )
        FILE_BLACKLIST: str = Field(
            default="",
            description=(
                "Sandbox-relative paths never read or injected. Must match the "
                "owuinc tool's FILE_BLACKLIST."
            ),
        )
        priority: int = Field(
            default=0,
            description="Ordering against other filters.",
        )
        FILES_TO_INJECT: str = Field(
            default="AGENTS.md",
            description=(
                "Files to inject, in order, comma-separated. Missing files are "
                "skipped. Daily logs go after MEMORY.md per the INJECT_* "
                "switches."
            ),
        )
        INJECT_TODAY: bool = Field(
            False,
            description="Inject the daily log from memory/<today>.md",
        )
        INJECT_YESTERDAY: bool = Field(
            False,
            description="Inject the daily log from memory/<yesterday>.md",
        )
        INJECT_2_DAYS_AGO: bool = Field(
            False,
            description="Inject the daily log from 2 days ago",
        )
        INJECT_3_DAYS_AGO: bool = Field(
            False,
            description="Inject the daily log from 3 days ago",
        )
        TIMEZONE: str = Field(
            default="",
            description=(
                'Timezone deciding what "today" means for daily logs, e.g. '
                '"America/New_York". Empty = the user profile timezone.'
            ),
        )
        REQUEST_TIMEOUT: int = Field(
            default=10,
            ge=1,
            le=120,
            description="WebDAV timeout in seconds (1-120)",
        )

    class UserValves(BaseModel):
        """Per-user valve overrides.

        Set per user in OpenWebUI's user-valve UI; a value here overrides
        the instance (admin) valve whenever it differs from the default.
        One shared injector can therefore serve every Nextcloud account:
        each user configures their own credentials, sandbox and file list.
        Fields left at their default fall through to the instance valves.

        Deliberately not derived from Valves: NEXTCLOUD_BASE_URL,
        REQUEST_TIMEOUT and priority exist only there, so
        OpenWebUI never offers them to users and stored per-user values for
        them are dropped. Defaults here must mirror the Valves defaults
        (guarded by test_user_valves_schema_subset).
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
                "Folder the injected files live in. Must match the owuinc tool's "
                "SANDBOX_DIR."
            ),
        )
        FILE_BLACKLIST: str = Field(
            default="",
            description="Sandbox-relative paths never read or injected.",
        )
        FILES_TO_INJECT: str = Field(
            default="AGENTS.md",
            description=(
                "Files to inject, in order, comma-separated. Missing files are "
                "skipped. Daily logs go after MEMORY.md per the INJECT_* "
                "switches."
            ),
        )
        INJECT_TODAY: bool = Field(
            False,
            description="Inject the daily log from memory/<today>.md",
        )
        INJECT_YESTERDAY: bool = Field(
            False,
            description="Inject the daily log from memory/<yesterday>.md",
        )
        INJECT_2_DAYS_AGO: bool = Field(
            False,
            description="Inject the daily log from 2 days ago",
        )
        INJECT_3_DAYS_AGO: bool = Field(
            False,
            description="Inject the daily log from 3 days ago",
        )
        TIMEZONE: str = Field(
            default="",
            description=(
                'Timezone deciding what "today" means for daily logs, e.g. '
                '"America/New_York". Empty = the user profile timezone.'
            ),
        )

    def __init__(self):
        self.valves = self.Valves()

    async def _download_file(self, client: WebDAVClient, path: str) -> Optional[str]:
        """Fetch a file with a conditional GET (If-None-Match).

        The server revalidates the cached ETag on every call: unchanged files
        return 304 with no body (content taken from cache), changed files are
        re-downloaded in full. Never serves stale content.

        A 304 to an unconditional GET (no cached entry) is a server bug: the
        empty body is not read into the cache — instead the request is retried
        once without the conditional header, and a second 304 means the file
        is skipped rather than cached as ("", etag), an entry that would serve
        an empty file until its real ETag changes.
        """
        wp = _webdav_path(path)
        key = (str(client.get_url("")), wp)
        cached = _ETAG_CACHE.get(key)
        headers = {"If-None-Match": cached[0]} if cached else {}
        try:
            response = await client.execute_request("download", wp, headers_ext=headers)
            if response.status == 304 and cached is not None:
                _ETAG_CACHE.move_to_end(key)
                return cached[1]
            if response.status == 304 and cached is None:
                response.release()
                response = await client.execute_request("download", wp)
                if response.status == 304:
                    response.release()
                    return None
            try:
                data = await response.read()
            finally:
                # Return the connection to the pool. Left alone, the response is
                # only cleaned up at GC time, which older aiohttp versions log
                # as an "Unclosed connection" error for every stale connection.
                response.release()
            text = data.decode("utf-8")
        except (WebDavError, UnicodeDecodeError):
            # RemoteResourceNotFoundError is a WebDavError subclass; a 404 here
            # just means "nothing to inject" and drops the cache entry.
            _ETAG_CACHE.pop(key, None)
            return None
        etag = response.headers.get("ETag")
        if etag:
            _ETAG_CACHE[key] = (etag, text)
            _ETAG_CACHE.move_to_end(key)
            while len(_ETAG_CACHE) > _ETAG_CACHE_MAX:
                _ETAG_CACHE.popitem(last=False)
        return text

    def _user_tz(self, user: dict | None):
        """Timezone for date math: TIMEZONE valve, then __user__, else server-local.

        The valve wins because it exists to correct a container clock that is not the
        user's local date; OpenWebUI does not always report a user timezone at all.
        An unparseable valve value falls back instead of failing, so a typo degrades
        to the previous behavior rather than losing the whole injection — but it logs
        a one-shot warning, because a typo otherwise silently dates the daily memory
        log with the wrong timezone.
        """
        tz_name = self.valves.TIMEZONE.strip()
        if tz_name:
            try:
                return ZoneInfo(tz_name)
            except Exception:
                if tz_name not in _TZ_WARNED:
                    _TZ_WARNED.add(tz_name)
                    logger.warning(
                        "TIMEZONE valve %r is not a valid IANA timezone; falling "
                        "back to the user/server timezone (daily log dates may "
                        "be wrong)",
                        tz_name,
                    )
        if user and user.get("timezone"):
            try:
                return ZoneInfo(user["timezone"])
            except Exception:
                pass
        return None

    def _get_log_filename(self, days_ago: int, tz=None) -> str:
        today = datetime.now(tz).date() if tz is not None else date.today()
        return (today - timedelta(days=days_ago)).strftime("%Y-%m-%d") + ".md"

    async def _emit_status(self, emitter, description: str, done: bool):
        """Emit a UI status event."""
        if emitter:
            await emitter(
                {
                    "type": "status",
                    "data": {
                        "description": description,
                        "done": done,
                    },
                }
            )

    def _plan_file_paths(self, user: dict | None = None) -> list[tuple[str, str]]:
        """Ordered (label, webdav-path) pairs, honoring FILE_BLACKLIST.

        Daily logs are inserted after MEMORY.md (or appended when absent).
        """
        # An empty FILES_TO_INJECT (e.g. the valve form saved an untouched
        # field as "") means misconfiguration, not "inject nothing" — fall
        # back to the schema default list.
        raw = self.valves.FILES_TO_INJECT.strip()
        if not raw:
            raw = type(self.valves).model_fields["FILES_TO_INJECT"].default
        files_to_inject = [f.strip() for f in raw.split(",") if f.strip()]
        sandbox_prefix = validate_path("", self.valves)
        user_tz = self._user_tz(user)

        file_paths: list[tuple[str, str]] = []
        seen: set[str] = set()
        for filename in files_to_inject:
            # A duplicate entry (or a daily log also listed explicitly) would
            # otherwise be downloaded and injected twice.
            if filename in seen:
                continue
            seen.add(filename)
            try:
                validated = validate_path(filename, self.valves)
            except Exception:
                continue
            rel = validated[len(sandbox_prefix) :].strip("/")
            if is_blacklisted(self.valves.FILE_BLACKLIST, rel):
                continue
            file_paths.append((filename, validated.rstrip("/")))
        memory_base = validate_path("memory", self.valves).rstrip("/")
        daily_paths: list[tuple[str, str]] = []
        for days_ago, enabled in [
            (0, self.valves.INJECT_TODAY),
            (1, self.valves.INJECT_YESTERDAY),
            (2, self.valves.INJECT_2_DAYS_AGO),
            (3, self.valves.INJECT_3_DAYS_AGO),
        ]:
            if not enabled:
                continue
            log_file = self._get_log_filename(days_ago, user_tz)
            log_rel = f"memory/{log_file}"
            if is_blacklisted(self.valves.FILE_BLACKLIST, log_rel) or log_rel in seen:
                continue
            seen.add(log_rel)
            daily_paths.append((log_rel, f"{memory_base}/{log_file}"))

        # Daily logs go last, not beside MEMORY.md. They are the only injected
        # files that change during the day, since the agent appends to them, so
        # placed early every append invalidates the prefix cache for every static
        # file behind them. At the tail an append costs only its own new tokens.
        file_paths.extend(daily_paths)
        return file_paths

    async def _build_context(
        self, user: dict | None = None, count_tokens: bool = True
    ) -> tuple[list[str], list[dict]]:
        base = self.valves.NEXTCLOUD_BASE_URL.rstrip("/")
        wd_user = self.valves.WEBDAV_USERNAME.strip()
        if not base:
            raise ValueError(
                "NEXTCLOUD_BASE_URL is empty: set your Nextcloud server "
                "address in the injector admin valves"
            )
        nc_url = f"{base}/remote.php/dav/files/{wd_user}/"

        client = WebDAVClient(
            nc_url,
            self.valves.NEXTCLOUD_USERNAME,
            self.valves.NEXTCLOUD_APP_PASSWORD,
            options=ClientOptions(
                timeout=ClientTimeout(total=self.valves.REQUEST_TIMEOUT)
            ),
        )

        try:
            file_paths = self._plan_file_paths(user)

            # Download all content.
            # return_exceptions: one unreachable file (or a broken base URL) must
            # degrade to "skip it and inject what's available", not kill the
            # whole injection. Failures are mapped to None and logged.
            results = await asyncio.gather(
                *(self._download_file(client, wpath) for _, wpath in file_paths),
                return_exceptions=True,
            )
            content_map = {}
            for filename, result in zip((f for f, _ in file_paths), results):
                if isinstance(result, BaseException):
                    logger.warning(
                        "skipping %r: download failed: %s", filename, repr(result)
                    )
                    result = None
                content_map[filename] = result

            contexts: List[str] = []
            injected_info: list[dict] = []

            for filename, _wpath in file_paths:
                content = content_map.get(filename)
                _try_inject(contexts, injected_info, filename, content, count_tokens)

            return contexts, injected_info
        finally:
            await client.close()

    def _strip_injected(self, messages: list) -> None:
        """Drop context injected by earlier provider calls of this turn.

        `request` runs once per provider call in a tool-calling turn and the
        body's message list is shared across those calls, so the previous
        injection is removed before a fresh one is inserted. An injected
        message is recognized structurally: it is a system message opening
        with the <file path="..."> wrapper. Blocks left
        inside the operator prompt by an older marker-wrapping version are
        stripped too; an operator prompt is never mistaken for one because
        none of ours starts with those wrappers (nor contains the legacy
        markers).
        """
        kept = []
        for m in messages:
            if m.get("role") != "system":
                kept.append(m)
                continue
            content = _CTX_BLOCK_RE.sub("", m.get("content") or "").strip()
            if not content or _INJECTED_LEAD_RE.match(content):
                continue
            if content != (m.get("content") or "").strip():
                m = dict(m, content=content)
            kept.append(m)
        messages[:] = kept

    def _place_injected(self, messages: list, content: str) -> None:
        """Insert the injected context as its own system message.

        Right after the operator's prompt, never merged into it: the prompt
        is static per model, so keeping it first and untouched preserves the
        cached prefix; appending the volatile context into it instead would
        rewrite the prompt every call.
        """
        message = {"role": "system", "content": content}
        if messages and messages[0].get("role") == "system":
            messages.insert(1, message)
        else:
            messages.insert(0, message)

    async def request(
        self, body: dict, __user__: dict = {}, __event_emitter__=None
    ) -> dict:
        # Background jobs (title, tag, autocomplete generation) go through this
        # hook too and don't need the memory context — skip the fetch entirely.
        if (body.get("metadata") or {}).get("task"):
            return body

        # Per-request reassignment, matching how OpenWebUI re-derives filter
        # valves from the DB per call: user valve overrides must be visible
        # to _build_context and the WebDAV client factory, which read
        # self.valves directly.
        self.valves = self._merge_user_valves(
            self.valves, __user__.get("valves"), type(self).UserValves
        )

        try:
            messages = body.setdefault("messages", [])
            # OpenWebUI re-runs this hook once per provider call in a tool-calling
            # loop. Inject every time (each call needs the context), but emit status
            # only on the first call of a turn, otherwise the injection status block
            # is replayed before every tool call and buries the tool's own status.
            emit = __event_emitter__ if _is_turn_start(messages) else None
            # Token counts feed only the status lines, so the (CPU-costly)
            # tiktoken encode runs only when a status is actually emitted.
            contexts, injected_info = await self._build_context(
                __user__, count_tokens=emit is not None
            )
            if not contexts:
                if emit is not None:
                    await self._emit_status(
                        emit,
                        "Context injection: no files available (check valves/Nextcloud)",
                        True,
                    )
                return body

            content = "\n\n".join(contexts)

            # One compact status line instead of one row per file: the UI
            # collapses status history, but each row is clamped to a single
            # line and a file-per-row report stacks up over a long chat. The
            # per-file breakdown goes to the log instead, where space is free.
            total = sum(f["tokens"] for f in injected_info)
            if emit is not None:
                logger.info(
                    "injected context: %d tokens in %d files (%s)",
                    total,
                    len(injected_info),
                    ", ".join(f"{f['name']} {f['tokens']}" for f in injected_info),
                )
            await self._emit_status(
                emit,
                f"Context injected: {total} tokens in {len(injected_info)} files",
                True,
            )

            self._strip_injected(messages)
            self._place_injected(messages, content)

            return body

        except ValueError as e:
            # Actionable config errors (e.g. empty NEXTCLOUD_BASE_URL) say why,
            # not just "error". No placeholder message is injected.
            if _is_turn_start(body.get("messages") or []):
                await self._emit_status(
                    __event_emitter__,
                    f"Context injection failed: {e}",
                    done=True,
                )
            return body
        except Exception:
            logger.exception("Context injection failed")
            if _is_turn_start(body.get("messages") or []):
                await self._emit_status(
                    __event_emitter__,
                    "Context injection failed: error",
                    done=True,
                )
        return body
