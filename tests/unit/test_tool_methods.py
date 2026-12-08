"""Unit tests for Tools internal methods and additional validate_path edge cases."""

import pytest

from owuinc.owuinc import (
    Tools,
    is_blacklisted,
    validate_path,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def valves():
    """Mock valves with a sandbox."""
    from pydantic import BaseModel

    class MockValves(BaseModel):
        SANDBOX_DIR: str = "owuinc"
        FILE_BLACKLIST: str = ""

    return MockValves()


@pytest.fixture
def tool(valves):
    """Minimal Tools instance with mock valves."""
    t = object.__new__(Tools)
    t.valves = valves
    return t


# ---------------------------------------------------------------------------
# validate_path — additional edge cases not covered by test_helpers.py
# ---------------------------------------------------------------------------


class TestValidatePathAdditional:
    """Edge cases for validate_path that agents realistically trigger."""

    def test_null_byte_rejected(self, valves):
        """Null bytes are rejected by validate_path."""
        with pytest.raises(Exception, match="control characters"):
            validate_path("foo\x00bar", valves)

    def test_null_byte_only_rejected(self, valves):
        """Null byte alone is rejected."""
        with pytest.raises(Exception, match="control characters"):
            validate_path("\x00", valves)

    def test_repeated_slashes(self, valves):
        """Many slashes normalize to root prefix (os.path.normpath('') == '.')."""
        result = validate_path("/////", valves)
        assert result in ("owuinc/", "owuinc/.")

    def test_path_with_control_chars_rejected(self, valves):
        """Control characters are rejected by validation."""
        with pytest.raises(Exception, match="control characters"):
            validate_path("foo\x01bar", valves)

    def test_tab_in_path_rejected(self, valves):
        """Embedded tab characters are rejected (leading/trailing stripped
        by .strip(), but embedded are caught as control characters)."""
        with pytest.raises(Exception, match="control characters"):
            validate_path("foo\tbar", valves)

    def test_unicode_path(self, valves):
        """Unicode filenames should pass through."""
        result = validate_path("\u4e16\u754c/file.txt", valves)
        assert "\u4e16\u754c/file.txt" in result

    def test_percent_no_encoding(self, valves):
        """A bare % that isn't valid encoding should survive."""
        result = validate_path("50%discount.txt", valves)
        assert "50%discount.txt" in result

    def test_deeply_nested_path(self, valves):
        """Deep nesting is valid."""
        result = validate_path("a/b/c/d/e/f/g.txt", valves)
        assert result == "owuinc/a/b/c/d/e/f/g.txt"

    def test_path_ends_with_dot(self, valves):
        """Trailing dot is not the same as '.'."""
        result = validate_path("foo.", valves)
        assert result == "owuinc/foo."

    def test_double_dots_in_filename_allowed(self, valves):
        """'a..b' is a legitimate filename; only '..' SEGMENTS traverse."""
        result = validate_path("a..b/file.txt", valves)
        assert result == "owuinc/a..b/file.txt"

    def test_dotted_names_are_valid(self, valves):
        """A file literally named '...' or '....' is legal."""
        assert validate_path("...", valves) == "owuinc/..."
        assert validate_path("....", valves) == "owuinc/...."
        assert validate_path("..hidden", valves) == "owuinc/..hidden"

    def test_dotted_directory_allowed(self, valves):
        """'.../' is a legal (if odd) directory name, not traversal."""
        assert validate_path(".../file", valves) == "owuinc/.../file"

    def test_parent_segment_still_blocked(self, valves):
        with pytest.raises(Exception, match="traversal not allowed"):
            validate_path(".../file/../../etc", valves)

    def test_encoded_dot_dot_blocked(self, valves):
        """URL-encoded '..' should still be blocked."""
        with pytest.raises(Exception, match="traversal not allowed"):
            validate_path("%2e%2e/etc/passwd", valves)

    def test_double_encoded_dot_dot_blocked(self, valves):
        with pytest.raises(Exception, match="traversal not allowed"):
            validate_path("%252e%252e/etc/passwd", valves)

    def test_triple_encoded_dot_dot_blocked(self, valves):
        """Triple encoding still blocked by iterative decode."""
        with pytest.raises(Exception, match="traversal not allowed"):
            validate_path("%25252e%25252e/etc/passwd", valves)


# ---------------------------------------------------------------------------
# _check_blacklisted
# ---------------------------------------------------------------------------


class TestCheckBlacklisted:
    """Direct unit tests for _check_blacklisted (no WebDAV needed)."""

    def test_raises_when_blacklisted(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        with pytest.raises(ValueError, match="Access denied"):
            tool._check_blacklisted("secret")

    def test_raises_for_subpath_of_blacklisted(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        with pytest.raises(ValueError, match="Access denied"):
            tool._check_blacklisted("secret/nested/file.txt")

    def test_no_raise_when_not_blacklisted(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        tool._check_blacklisted("public/file.txt")

    def test_no_raise_on_empty_blacklist(self, tool, valves):
        valves.FILE_BLACKLIST = ""
        tool._check_blacklisted("any/path")

    def test_no_raise_on_empty_path(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        tool._check_blacklisted("")

    def test_slash_stripping(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        with pytest.raises(ValueError, match="Access denied"):
            tool._check_blacklisted("/secret/")

    def test_error_message_does_not_leak_path(self, tool, valves):
        """Security: error message must NOT contain the path."""
        valves.FILE_BLACKLIST = "secret"
        with pytest.raises(ValueError) as exc_info:
            tool._check_blacklisted("secret/very/private/file.txt")
        err = str(exc_info.value)
        assert "secret" not in err
        assert "private" not in err
        assert "file.txt" not in err

    def test_multiple_blacklist_entries(self, tool, valves):
        valves.FILE_BLACKLIST = "secret,backup,.cache"
        for path in ["secret", "backup/logs", ".cache/tmp"]:
            with pytest.raises(ValueError, match="Access denied"):
                tool._check_blacklisted(path)


# ---------------------------------------------------------------------------
# _is_result_blacklisted
# ---------------------------------------------------------------------------


class TestIsResultBlacklisted:
    """Direct unit tests for _is_result_blacklisted (no WebDAV needed)."""

    def test_returns_true_for_blacklisted(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        assert tool._is_result_blacklisted("secret") is True

    def test_returns_true_for_subpath(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        assert tool._is_result_blacklisted("secret/file.txt") is True

    def test_returns_false_when_not_blacklisted(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        assert tool._is_result_blacklisted("public/file.txt") is False

    def test_returns_false_on_empty_path(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        assert tool._is_result_blacklisted("") is False

    def test_slash_stripping(self, tool, valves):
        valves.FILE_BLACKLIST = "secret"
        assert tool._is_result_blacklisted("/secret/") is True


# ---------------------------------------------------------------------------
# _get_rel_path
# ---------------------------------------------------------------------------


class TestGetRelPath:
    """Direct unit tests for _get_rel_path."""

    def test_strips_sandbox_prefix(self, tool, valves):
        result = tool._get_rel_path("owuinc/subdir/file.txt")
        assert result == "subdir/file.txt"

    def test_strips_prefix_with_trailing_content(self, tool, valves):
        result = tool._get_rel_path("owuinc/file.txt")
        assert result == "file.txt"

    def test_empty_rel_path(self, tool, valves):
        result = tool._get_rel_path("owuinc/")
        assert result == ""

    def test_non_matching_prefix_returns_full(self, tool, valves):
        result = tool._get_rel_path("other/file.txt")
        assert result == "other/file.txt"


# ---------------------------------------------------------------------------
# _sandbox_prefix (internal helper — never model-facing)
# ---------------------------------------------------------------------------


class TestSandboxPrefix:
    def test_basic(self, valves):
        t = object.__new__(Tools)
        t.valves = valves
        assert t._sandbox_prefix == "owuinc/"

    def test_trailing_slash_stripped(self):
        from pydantic import BaseModel

        class MockValves(BaseModel):
            SANDBOX_DIR: str = "owuinc/"
            FILE_BLACKLIST: str = ""

        t = object.__new__(Tools)
        t.valves = MockValves()
        assert t._sandbox_prefix == "owuinc/"

    def test_whitespace_stripped(self):
        from pydantic import BaseModel

        class MockValves(BaseModel):
            SANDBOX_DIR: str = "  owuinc  "
            FILE_BLACKLIST: str = ""

        t = object.__new__(Tools)
        t.valves = MockValves()
        assert t._sandbox_prefix == "owuinc/"

    def test_empty_sandbox_prefix(self):
        from pydantic import BaseModel

        class MockValves(BaseModel):
            SANDBOX_DIR: str = ""
            FILE_BLACKLIST: str = ""

        t = object.__new__(Tools)
        t.valves = MockValves()
        assert t._sandbox_prefix == "/"

    def test_dot_sandbox_prefix_is_root(self):
        from pydantic import BaseModel

        class MockValves(BaseModel):
            SANDBOX_DIR: str = "."
            FILE_BLACKLIST: str = ""

        t = object.__new__(Tools)
        t.valves = MockValves()
        assert t._sandbox_prefix == "/"

    def test_slash_sandbox_prefix_is_root(self):
        from pydantic import BaseModel

        class MockValves(BaseModel):
            SANDBOX_DIR: str = "/"
            FILE_BLACKLIST: str = ""

        t = object.__new__(Tools)
        t.valves = MockValves()
        assert t._sandbox_prefix == "/"


# ---------------------------------------------------------------------------
# is_blacklisted — additional edge cases
# ---------------------------------------------------------------------------


class TestIsBlacklistedAdditional:
    """Additional is_blacklisted tests for edge cases."""

    def test_partial_match_not_blocked(self):
        """'secret' should NOT block 'secrets'."""
        assert is_blacklisted("secret", "secrets") is False

    def test_partial_match_with_slash_not_blocked(self):
        """'secret' should NOT block 'secrets/file'."""
        assert is_blacklisted("secret", "secrets/file") is False

    def test_substring_no_separator_not_blocked(self):
        """'a/b' should NOT block 'a/bc/file'."""
        assert is_blacklisted("a/b", "a/bc/file.txt") is False

    def test_exact_file_match_blocked(self):
        """Exact match on file name (not just dir)."""
        assert is_blacklisted("file.txt", "file.txt") is True

    def test_multiple_entries_comma(self):
        assert is_blacklisted("a,b,c", "a/file") is True
        assert is_blacklisted("a,b,c", "b/file") is True
        assert is_blacklisted("a,b,c", "c/file") is True
        assert is_blacklisted("a,b,c", "d/file") is False

    def test_spaces_around_entries(self):
        assert is_blacklisted(" secret , backup ", "secret/file") is True

    def test_empty_blacklist_never_matches(self):
        assert is_blacklisted("", "any/path") is False

    def test_none_blacklist(self):
        assert is_blacklisted(None, "any/path") is False


# ---------------------------------------------------------------------------
# _strip_leading_slash
# ---------------------------------------------------------------------------


class TestStripLeadingSlash:
    """Unit tests for _strip_leading_slash helper."""

    def test_strips_single(self):
        from owuinc.owuinc import _strip_leading_slash

        assert _strip_leading_slash("/foo") == "foo"

    def test_strips_multiple(self):
        from owuinc.owuinc import _strip_leading_slash

        assert _strip_leading_slash("///foo") == "foo"

    def test_no_leading_unchanged(self):
        from owuinc.owuinc import _strip_leading_slash

        assert _strip_leading_slash("foo") == "foo"

    def test_empty_string(self):
        from owuinc.owuinc import _strip_leading_slash

        assert _strip_leading_slash("") == ""


# ---------------------------------------------------------------------------
# _webdav_path
# ---------------------------------------------------------------------------


class TestWebdavPath:
    """Unit tests for _webdav_path helper."""

    def test_adds_leading_slash(self):
        from owuinc.owuinc import _webdav_path

        assert _webdav_path("foo") == "/foo"

    def test_preserves_leading_slash(self):
        from owuinc.owuinc import _webdav_path

        assert _webdav_path("/foo") == "/foo"

    def test_empty_string(self):
        from owuinc.owuinc import _webdav_path

        assert _webdav_path("") == "/"


# ---------------------------------------------------------------------------
# Timeout valve defaults
# ---------------------------------------------------------------------------


class TestTimeoutValveDefaults:
    """Verify timeout valves have correct defaults and constraints."""

    def test_webdav_timeout_default(self):
        t = Tools()
        assert t.valves.WEBDAV_TIMEOUT == 10

    def test_caldav_timeout_default(self):
        # CalDAV writes on a loaded Nextcloud take 10-20s+ while reads stay
        # fast, so the default is 30s (10s timed out client-side while the
        # mutation still committed server-side).
        t = Tools()
        assert t.valves.CALDAV_TIMEOUT == 30

    def test_webdav_timeout_in_range(self):
        t = Tools()
        for val in [1, 30, 120]:
            t.valves.WEBDAV_TIMEOUT = val
            assert t.valves.WEBDAV_TIMEOUT == val

    def test_caldav_timeout_in_range(self):
        t = Tools()
        for val in [1, 30, 120]:
            t.valves.CALDAV_TIMEOUT = val
            assert t.valves.CALDAV_TIMEOUT == val


# ---------------------------------------------------------------------------
# Empty NEXTCLOUD_BASE_URL guard
# ---------------------------------------------------------------------------


class TestEmptyBaseUrlGuard:
    """An unset base URL must fail with an actionable message, not a bare
    sanitized path: with base='' the client URL is a relative '/remote.php/...'
    path and aiohttp's InvalidUrlClientError sanitizes to a literal '<path>'.
    """

    def _tools(self):
        t = Tools()
        t.valves.NEXTCLOUD_BASE_URL = ""
        t.valves.WEBDAV_USERNAME = "wduser"
        t.valves.NEXTCLOUD_USERNAME = "ncuser"
        t.valves.NEXTCLOUD_APP_PASSWORD = "secretpass"
        t.valves.SANDBOX_DIR = "."
        return t

    async def test_webdav_write_fails_with_actionable_details(self):
        t = self._tools()
        res = await t.write(path="x.txt", content="hello")
        assert res["result"] == "False"
        assert "NEXTCLOUD_BASE_URL is empty" in res["details"]

    async def test_webdav_ls_fails_with_actionable_details(self):
        t = self._tools()
        res = await t.ls(path=".")
        assert res["result"] == "False"
        assert "NEXTCLOUD_BASE_URL is empty" in res["details"]

    async def test_details_survive_sanitize(self):
        from owuinc.owuinc import _sanitize

        t = self._tools()
        res = await t.write(path="x.txt", content="hello")
        assert _sanitize(res["details"], ("secretpass", "ncuser")) == res["details"]


# ---------------------------------------------------------------------------
# _check_blacklisted_recursive
# ---------------------------------------------------------------------------


class TestCheckBlacklistedRecursive:
    """Unit tests for _check_blacklisted_recursive with mocked client."""

    @pytest.fixture
    def mock_client(self):
        from unittest.mock import AsyncMock, MagicMock

        c = MagicMock()
        c.is_dir = AsyncMock()
        c.list_files = AsyncMock()
        c.list_with_infos = AsyncMock()
        c.close = AsyncMock()
        return c

    @pytest.mark.asyncio
    async def test_raises_for_blacklisted_child_dir(self, tool, valves, mock_client):
        valves.FILE_BLACKLIST = "secret"
        mock_client.list_with_infos.return_value = [
            {"path": "/owuinc"},
            {"path": "/owuinc/secret"},
            {"path": "/owuinc/public"},
        ]
        with pytest.raises(ValueError, match="Access denied"):
            await tool._check_blacklisted_recursive(mock_client, "owuinc")

    @pytest.mark.asyncio
    async def test_non_dir_child_does_not_stop_sibling_check(
        self, tool, valves, mock_client
    ):
        valves.FILE_BLACKLIST = "secret"
        mock_client.list_with_infos.return_value = [
            {"path": "/owuinc"},
            {"path": "/owuinc/readme.txt"},
            {"path": "/owuinc/secret"},
        ]
        with pytest.raises(ValueError, match="Access denied"):
            await tool._check_blacklisted_recursive(mock_client, "owuinc")

    @pytest.mark.asyncio
    async def test_listing_exception_denies(self, tool, valves, mock_client):
        """Fail closed: an unreadable tree is denied, reported as a
        verification failure rather than a policy denial."""
        valves.FILE_BLACKLIST = "secret"
        mock_client.list_with_infos.side_effect = Exception("network error")
        with pytest.raises(ValueError, match="unable to verify protection state"):
            await tool._check_blacklisted_recursive(mock_client, "owuinc")

    @pytest.mark.asyncio
    async def test_no_raise_when_no_blacklisted_descendants(
        self, tool, valves, mock_client
    ):
        valves.FILE_BLACKLIST = "secret"
        mock_client.list_with_infos.return_value = [
            {"path": "/owuinc"},
            {"path": "/owuinc/readme.txt"},
            {"path": "/owuinc/notes.md"},
        ]
        await tool._check_blacklisted_recursive(mock_client, "owuinc")

    @pytest.mark.asyncio
    async def test_empty_blacklist_skips_recursion(self, tool, valves, mock_client):
        valves.FILE_BLACKLIST = ""
        await tool._check_blacklisted_recursive(mock_client, "owuinc")
        mock_client.list_with_infos.assert_not_called()

    @pytest.mark.asyncio
    async def test_recursive_blacklisted_deeply_nested(self, tool, valves, mock_client):
        """A blacklisted path at any depth in the recursive listing is caught."""
        valves.FILE_BLACKLIST = "subdir/secret"
        mock_client.list_with_infos.return_value = [
            {"path": "/owuinc/subdir"},
            {"path": "/owuinc/subdir/secret"},
            {"path": "/owuinc/subdir/secret/token.txt"},
        ]
        with pytest.raises(ValueError, match="Access denied"):
            await tool._check_blacklisted_recursive(mock_client, "owuinc")


# ---------------------------------------------------------------------------
# Valve description checks
# ---------------------------------------------------------------------------


class TestValveDescriptions:
    """Verify access-control valve descriptions document security posture."""

    def test_file_blacklist_description(self):
        desc = Tools.Valves.model_fields["FILE_BLACKLIST"].description
        assert "default-allow" in desc.lower() or "no restrictions" in desc.lower()

    def test_calendar_whitelist_description(self):
        desc = Tools.Valves.model_fields["CALENDAR_WHITELIST"].description
        assert "default-deny" in desc.lower()

    def test_task_whitelist_description(self):
        desc = Tools.Valves.model_fields["TASK_LIST_WHITELIST"].description
        assert "default-deny" in desc.lower()


# ---------------------------------------------------------------------------
# edit_task: new_priority coercion
# ---------------------------------------------------------------------------


class _PriorityComp:
    def __init__(self, **props):
        self._d = {k.lower(): v for k, v in props.items()}

    def get(self, key, default=None):
        return self._d.get(key.lower(), default)

    def __getitem__(self, key):
        return self._d[key.lower()]

    def __setitem__(self, key, value):
        self._d[key.lower()] = value

    def __contains__(self, key):
        return key.lower() in self._d


class _PriorityTodo:
    def __init__(self):
        self.component = _PriorityComp(UID="u1", SUMMARY="Standup")
        self.save_called = False

    async def save(self):
        self.save_called = True


class TestEditTaskPriorityCoercion:
    """edit_task coerces new_priority like add_task does, so a model-supplied
    string is clamped instead of raising TypeError on the min/max comparison."""

    def _tools(self, todo):
        t = Tools()
        t.valves.TASK_LIST_WHITELIST = "Tasks"

        class FakeCal:
            async def todos(self, *a, **k):
                return [todo]

        class FakeClient:
            async def principal(self):
                return object()

            async def close(self):
                pass

        async def _caldav_client():
            return FakeClient()

        async def _get_calendar(principal, name):
            return FakeCal()

        t._caldav_client = _caldav_client
        t._get_calendar = _get_calendar
        return t

    @pytest.mark.asyncio
    async def test_string_priority_is_clamped_not_type_error(self):
        todo = _PriorityTodo()
        t = self._tools(todo)
        res = await t.edit_task(
            summary="Standup", new_priority="5", __user__={"timezone": "UTC"}
        )
        assert res["result"] == "True"
        assert todo.save_called
        assert todo.component["priority"] == 5

    @pytest.mark.asyncio
    async def test_out_of_range_string_priority_is_clamped(self):
        todo = _PriorityTodo()
        t = self._tools(todo)
        res = await t.edit_task(
            summary="Standup", new_priority="12", __user__={"timezone": "UTC"}
        )
        assert res["result"] == "True"
        assert todo.component["priority"] == 9

    @pytest.mark.asyncio
    async def test_non_numeric_priority_fails_loudly(self):
        todo = _PriorityTodo()
        t = self._tools(todo)
        res = await t.edit_task(
            summary="Standup", new_priority="urgent", __user__={"timezone": "UTC"}
        )
        assert res["result"] == "False"
        assert not todo.save_called

    @pytest.mark.asyncio
    async def test_integer_priority_is_clamped(self):
        todo = _PriorityTodo()
        t = self._tools(todo)
        res = await t.edit_task(
            summary="Standup", new_priority=-3, __user__={"timezone": "UTC"}
        )
        assert res["result"] == "True"
        assert todo.component["priority"] == 0
