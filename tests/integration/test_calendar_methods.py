"""Integration tests for CalDAV methods using local Radicale server.

All tests are async to match the async tool methods in owuinc.py.
Note: caldav.aio only has principal() as async; other methods are sync
wrappers that delegate to the async client internally.
"""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from owuinc.owuinc import is_whitelisted

logger = logging.getLogger(__name__)


async def _get_calendar(caldav_tools, calendar_name: str):
    """Get a calendar by name, using the Tools._get_calendar helper."""
    client = await caldav_tools._caldav_client()
    principal = await client.principal()
    return await caldav_tools._get_calendar(principal, calendar_name)


async def _make_calendar(principal, name: str, cal_id: str, supported=None):
    """Idempotently create a calendar, deleting any leftover first."""
    for cal in await principal.get_calendars():
        try:
            dn = await cal.get_display_name()
        except Exception:
            dn = None
        if dn == name or cal.url.path.rstrip("/").endswith("/" + cal_id):
            await cal.delete()
    return await principal.make_calendar(
        name=name, cal_id=cal_id, supported_calendar_component_set=supported
    )


class TestServerHealth:
    """Tests for Radicale server health and connectivity."""

    def test_radicale_server_starts_and_responds(self, radicale_server):
        """Verify Radicale server starts successfully and is accessible."""
        import socket

        url = radicale_server["url"]
        host, port = url.replace("http://", "").split(":")

        logger.info(f">>> [TEST] Verifying TCP connectivity to {host}:{port}")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        result = sock.connect_ex((host, int(port)))
        sock.close()

        logger.info(f">>> [TEST] socket.connect_ex returned {result} (0 = open)")
        assert result == 0, f"Radicale server not accessible at {url}"

        # Also do an HTTP request to verify the server is actually serving
        import urllib.request

        logger.info(f">>> [TEST] Sending HTTP OPTIONS to {url}")
        req = urllib.request.Request(url, method="OPTIONS")
        with urllib.request.urlopen(req, timeout=3) as resp:
            status = resp.status
            headers = dict(resp.headers)
            logger.info(f">>> [TEST] HTTP OPTIONS -> {status}")
            logger.info(
                ">>> [TEST] Response headers: %s",
                dict((k, headers[k]) for k in sorted(headers)),
            )
        assert status in (200, 207), f"Unexpected status: {status}"

    def test_basic_auth_works(self, radicale_server):
        """Verify htpasswd basic auth round-trip: 401 without creds, 207 with creds."""
        import urllib.request

        url = radicale_server["url"]

        # Without credentials should get 401
        logger.info(">>> [TEST] PROPFIND without credentials (expect 401)")
        req = urllib.request.Request(url, method="PROPFIND")
        req.add_header("Depth", "1")
        try:
            urllib.request.urlopen(req, timeout=3)
            assert False, "Expected 401 without credentials"
        except urllib.error.HTTPError as exc:
            logger.info(f">>> [TEST] No-auth PROPFIND -> {exc.code}")
            assert exc.code == 401, f"Expected 401, got {exc.code}"

        # With credentials should get 207
        logger.info(">>> [TEST] PROPFIND with credentials (expect 207)")
        req = urllib.request.Request(url, method="PROPFIND")
        req.add_header("Depth", "1")
        credentials = f"{radicale_server['username']}:{radicale_server['password']}"
        import base64

        req.add_header(
            "Authorization", f"Basic {base64.b64encode(credentials.encode()).decode()}"
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            status = resp.status
            logger.info(f">>> [TEST] Auth PROPFIND -> {status}")
        assert status == 207, f"Expected 207, got {status}"

    def test_wrong_password_rejected(self, radicale_server):
        """Verify that wrong credentials are rejected."""
        import base64
        import urllib.request

        url = radicale_server["url"]
        credentials = f"{radicale_server['username']}:wrongpassword"
        req = urllib.request.Request(url, method="PROPFIND")
        req.add_header("Depth", "1")
        req.add_header(
            "Authorization", f"Basic {base64.b64encode(credentials.encode()).decode()}"
        )
        try:
            urllib.request.urlopen(req, timeout=3)
            assert False, "Expected 401 with wrong password"
        except urllib.error.HTTPError as exc:
            logger.info(f">>> [TEST] Wrong password PROPFIND -> {exc.code}")
            assert exc.code == 401, f"Expected 401, got {exc.code}"


class TestCaldavClient:
    """Tests for the caldav_client fixture override and client connectivity."""

    @pytest.mark.asyncio
    async def test_caldav_client_is_correct_type(self, caldav_tools):
        """Verify the overridden caldav_client returns an AsyncDAVClient instance."""
        client = await caldav_tools._caldav_client()
        from caldav.aio import AsyncDAVClient

        logger.info(f">>> [TEST] caldav_client type: {type(client).__name__}")
        assert isinstance(
            client, AsyncDAVClient
        ), f"Expected AsyncDAVClient, got {type(client).__name__}"

    @pytest.mark.asyncio
    async def test_caldav_client_url_is_radicale_root(self, caldav_tools):
        """Verify the client points at Radicale root, NOT /remote.php/dav."""
        client = await caldav_tools._caldav_client()
        url_str = str(client.url)
        logger.info(f">>> [TEST] caldav_client.url: {url_str}")
        assert (
            url_str == "http://127.0.0.1:5232"
        ), f"Expected Radicale root URL, got {url_str}"
        assert (
            "remote.php" not in url_str
        ), f"Client URL should not contain remote.php/dav: {url_str}"

    @pytest.mark.asyncio
    async def test_principal_discovery_works(self, caldav_tools):
        """Verify the caldav library can discover the principal against Radicale."""
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        logger.info(
            f">>> [TEST] Principal: {principal}, type: {type(principal).__name__}"
        )
        assert principal is not None, "Principal discovery failed"

    @pytest.mark.asyncio
    async def test_caldav_client_property_restored_after_test(self, caldav_tools):
        """Verify the override is active during test.

        Restoration happens in the fixture's finally block.
        """
        client = await caldav_tools._caldav_client()
        url_str = str(client.url)
        logger.info(f">>> [TEST] During test, client.url: {url_str}")
        assert (
            "5232" in url_str
        ), f"Override should be active during test, got {url_str}"
        logger.info(
            ">>> [TEST] Override is active; restoration verified in conftest teardown log"
        )


class TestCalendars:
    """Tests for calendars() tool method."""

    @pytest.mark.asyncio
    async def test_calendars_returns_empty_when_no_calendars(self, caldav_tools):
        """Verify calendars returns empty list when no calendars exist.

        Fresh Radicale server starts with no calendars, so this tests that case.
        This is a REAL integration test against the actual Radicale server.
        """
        logger.info(">>> [TEST] === calendars test START ===")
        logger.info(
            ">>> [TEST] Tools instance: base_url=%s, username=%s, sandbox=%s",
            caldav_tools.valves.NEXTCLOUD_BASE_URL,
            caldav_tools.valves.NEXTCLOUD_USERNAME,
            caldav_tools.valves.SANDBOX_DIR,
        )

        # Verify the caldav_client property is wired correctly
        client = await caldav_tools._caldav_client()
        logger.info(f">>> [TEST] caldav_client type: {type(client).__name__}")
        logger.info(f">>> [TEST] caldav_client.url: {client.url}")

        # Call the method under test
        logger.info(">>> [TEST] Calling caldav_tools.calendars() ...")
        result = await caldav_tools.calendars()
        logger.info(f">>> [TEST] Raw result: {result!r}")

        # Assert structure
        logger.info(f">>> [TEST] result['result'] = {result.get('result')!r}")
        assert (
            result["result"] == "True"
        ), f"Expected result='True', got {result.get('result')!r}. Details: {result.get('details', 'N/A')!r}"

        logger.info(f">>> [TEST] 'data' key present: {'data' in result}")
        assert "data" in result, "Result missing 'data' key"

        logger.info(f">>> [TEST] result['data'] = {result['data']!r}")
        logger.info(
            f">>> [TEST] type(result['data']) = {type(result['data']).__name__}"
        )
        # Empty calendar list is expected on fresh server
        assert (
            result["data"] == []
        ), f"Expected empty calendar list, got {result['data']!r}"

        logger.info(">>> [TEST] === calendars test PASS ===")

    @pytest.mark.asyncio
    async def test_calendars_result_has_correct_structure(self, caldav_tools):
        """Verify the caldav_safe wrapper produces the expected dict structure."""
        result = await caldav_tools.calendars()

        # Must be a dict
        assert isinstance(result, dict), f"Expected dict, got {type(result).__name__}"

        # Must have 'result' key with string value
        assert "result" in result, "Missing 'result' key"
        assert isinstance(
            result["result"], str
        ), f"'result' must be str, got {type(result['result'])}"
        assert result["result"] in (
            "True",
            "False",
        ), f"'result' must be 'True' or 'False', got {result['result']!r}"

        # When result is True, must have 'data' key with list value
        if result["result"] == "True":
            assert "data" in result, "Missing 'data' key when result is True"
            assert isinstance(
                result["data"], list
            ), f"'data' must be list, got {type(result['data'])}"


class TestTaskLists:
    """Tests for task_lists() tool method."""

    @pytest.mark.asyncio
    async def test_task_lists_returns_only_whitelisted(self, caldav_tools):
        """Verify task_lists returns only whitelisted calendars.

        'Tasks' is a Nextcloud default and may exist from prior runs, so we
        only assert structural correctness and that the whitelist filters
        correctly.
        """
        result = await caldav_tools.task_lists()
        assert result["result"] == "True"
        assert "data" in result
        assert isinstance(result["data"], list)
        for item in result["data"]:
            assert is_whitelisted(caldav_tools.valves.TASK_LIST_WHITELIST, item)


class TestTaskOperations:
    """Tests for task CRUD operations.

    Covers: add_task, tasks, edit_task, complete_task, delete_task.
    """

    @pytest_asyncio.fixture
    async def tasks_calendar(self, caldav_tools):
        """Create a Tasks calendar on the Radicale server."""
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Tasks", cal_id="tasks")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest_asyncio.fixture
    async def personal_calendar(self, caldav_tools):
        """Create a Personal calendar on the Radicale server."""
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Personal", cal_id="personal")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest.mark.asyncio
    async def test_task_lists_with_tasks_calendar(self, caldav_tools, tasks_calendar):
        """Verify task_lists returns the Tasks calendar when it exists."""
        result = await caldav_tools.task_lists()
        assert result["result"] == "True"
        assert "data" in result
        assert "Tasks" in result["data"]

    @pytest.mark.asyncio
    async def test_add_task(self, caldav_tools, tasks_calendar):
        """Verify add_task creates a task and returns {uid, summary}."""
        result = await caldav_tools.add_task(summary="Test task", list_name="Tasks")
        assert result["result"] == "True"
        assert "data" in result
        assert result["data"]["summary"] == "Test task"
        assert result["data"]["uid"]

    @pytest.mark.asyncio
    async def test_tasks(self, caldav_tools, tasks_calendar):
        """Verify tasks returns tasks from the Tasks calendar."""
        await caldav_tools.add_task(summary="Get tasks test", list_name="Tasks")
        result = await caldav_tools.tasks(list_name="Tasks")
        assert result["result"] == "True"
        assert "data" in result
        assert isinstance(result["data"], list)
        assert len(result["data"]) >= 1
        summaries = [t.get("summary") for t in result["data"]]
        assert "Get tasks test" in summaries

    @pytest.mark.asyncio
    async def test_edit_task(self, caldav_tools, tasks_calendar):
        """Verify edit_task modifies a task's summary."""
        add_result = await caldav_tools.add_task(
            summary="Original summary", list_name="Tasks"
        )
        summary = add_result["data"]["summary"]
        edit_result = await caldav_tools.edit_task(
            summary=summary, new_summary="Edited summary", list_name="Tasks"
        )
        assert edit_result["result"] == "True"
        tasks = await caldav_tools.tasks(list_name="Tasks")
        summaries = [t.get("summary") for t in tasks["data"]]
        assert "Edited summary" in summaries

    @pytest.mark.asyncio
    async def test_add_subtask(self, caldav_tools, tasks_calendar):
        """Verify add_task with parent and edit_task nest subtasks correctly."""
        parent_result = await caldav_tools.add_task(
            summary="Parent Task", list_name="Tasks"
        )
        assert parent_result["result"] == "True"

        # Child via add_task parent parameter
        child_add_result = await caldav_tools.add_task(
            summary="Child Task by add", parent="Parent Task", list_name="Tasks"
        )
        assert (
            child_add_result["result"] == "True"
        ), f"add child by parent: {child_add_result}"

        # Child via edit_task new_related_to
        child_result = await caldav_tools.add_task(
            summary="Child Task by edit", list_name="Tasks"
        )
        assert child_result["result"] == "True"
        child_summary = child_result["data"]["summary"]

        edit_result = await caldav_tools.edit_task(
            summary=child_summary, new_related_to="Parent Task", list_name="Tasks"
        )
        assert edit_result["result"] == "True", f"edit_task for nesting: {edit_result}"

        tasks = await caldav_tools.tasks(list_name="Tasks")
        assert tasks["result"] == "True", f"tasks failed: {tasks}"
        assert len(tasks["data"]) >= 1, f"tasks missing: {tasks}"

        parent_node = None
        all_summaries = []

        def collect_summaries(nodes):
            for node in nodes:
                s = node.get("summary")
                all_summaries.append(s)
                if s == "Parent Task":
                    nonlocal parent_node
                    parent_node = node
                if "subtasks" in node:
                    collect_summaries(node["subtasks"])

        collect_summaries(tasks["data"])

        assert (
            parent_node is not None
        ), f"Parent Task should exist in results. All summaries: {all_summaries}, full data: {tasks['data']}"
        assert "subtasks" in parent_node, "Parent Task should have subtasks"
        child_summaries = [s.get("summary") for s in parent_node["subtasks"]]
        assert (
            "Child Task by add" in child_summaries
        ), f"Child Task by add should be nested under Parent Task, got {child_summaries}"
        assert (
            "Child Task by edit" in child_summaries
        ), f"Child Task by edit should be nested under Parent Task, got {child_summaries}"

    @pytest.mark.asyncio
    async def test_complete_task(self, caldav_tools, tasks_calendar):
        """Verify complete_task marks a task as COMPLETED.

        Note: tasks filters out completed tasks (expected CalDAV behavior),
        so we can't verify via round-trip through tasks. We verify the
        method returns success and the task is no longer in tasks results.
        """
        add_result = await caldav_tools.add_task(
            summary="To complete", list_name="Tasks"
        )
        summary = add_result["data"]["summary"]
        # Confirm task exists before completing
        before = await caldav_tools.tasks(list_name="Tasks")
        summaries_before = [t.get("summary") for t in before["data"]]
        assert "To complete" in summaries_before, "Task should exist before completing"

        comp_result = await caldav_tools.complete_task(
            summary=summary, list_name="Tasks", __user__={"timezone": "UTC"}
        )
        assert comp_result["result"] == "True"

        # Verify task is gone from tasks (completed tasks are filtered out)
        after = await caldav_tools.tasks(list_name="Tasks")
        summaries_after = [t.get("summary") for t in after["data"]]
        assert (
            summary not in summaries_after
        ), "Completed task should not appear in tasks"

    @staticmethod
    async def _seed_recurring_task(cal, summary: str, count: int = 5) -> str:
        """Create a recurring VTODO (FREQ=DAILY;COUNT=count) directly; return uid."""
        import uuid as uuid_mod

        zi = ZoneInfo("UTC")
        now = datetime.now(zi)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        dtstart = (now - timedelta(days=1)).strftime("%Y%m%dT%H%M%SZ")
        due = (now + timedelta(days=1)).strftime("%Y%m%dT%H%M%SZ")
        uid = str(uuid_mod.uuid4())
        ical = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//owuinc-test//EN\r\n"
            "BEGIN:VTODO\r\n"
            f"UID:{uid}\r\nSUMMARY:{summary}\r\nDTSTAMP:{stamp}\r\n"
            f"DTSTART:{dtstart}\r\nDUE:{due}\r\n"
            f"RRULE:FREQ=DAILY;COUNT={count}\r\n"
            "END:VTODO\r\nEND:VCALENDAR\r\n"
        )
        await cal.save_todo(ical=ical)
        return uid

    @pytest.mark.asyncio
    async def test_complete_recurring_task_continues_series(
        self, caldav_tools, tasks_calendar
    ):
        """Completing a recurring task files the done occurrence as a
        completed copy and keeps the master series alive (does NOT end it)."""
        uid = await self._seed_recurring_task(tasks_calendar, "Standup", count=5)

        result = await caldav_tools.complete_task(
            summary="Standup", list_name="Tasks", __user__={"timezone": "UTC"}
        )
        assert result["result"] == "True"
        assert "series continues" in result["data"]

        master = await tasks_calendar.todo_by_uid(uid)
        comp = master.component
        assert str(comp.get("status") or "").upper() != "COMPLETED"
        assert "COMPLETED" not in comp
        assert "RRULE" in comp
        assert int(comp["RRULE"]["COUNT"][0]) == 4, "COUNT should decrement"

        all_todos = await tasks_calendar.todos(include_completed=True)
        done_copies = [
            t
            for t in all_todos
            if str(t.component.get("summary")) == "Standup"
            and str(t.component.get("status") or "").upper() == "COMPLETED"
        ]
        assert len(done_copies) == 1, "one completed copy should be filed off"
        assert "RRULE" not in done_copies[0].component
        # The filed copy must carry its own UID, not the master's: with a
        # shared UID, default cal.todos() views and todo_by_uid lookups
        # would be ambiguous between the live series and the done copy.
        assert str(done_copies[0].component.get("uid")) != uid
        # And it must be linked back to the master, so delete_task can
        # sweep it (caldav's own safe mode loses this link).
        assert str(done_copies[0].component.get("x-owuinc-completion-of")) == uid

        # The tool's own view must keep showing the live series, not the
        # filed done copy.
        tree = (await caldav_tools.tasks(list_name="Tasks", include_uid=True))["data"]
        nodes = [n for n in tree if n.get("uid") == uid]
        assert len(nodes) == 1, "live master must remain visible in tasks()"
        assert str(nodes[0].get("status") or "").upper() != "COMPLETED"

    @pytest.mark.asyncio
    async def test_add_task_with_rrule_round_trips(self, caldav_tools, tasks_calendar):
        """add_task(rrule=...) must store the rule server-side: completing
        the task then behaves as a series (new-UID copy filed, master kept,
        COUNT decremented), not as a one-off."""
        zi = ZoneInfo("UTC")
        due = (datetime.now(zi) + timedelta(days=1)).strftime("%Y-%m-%d")
        added = await caldav_tools.add_task(
            summary="Probe series",
            list_name="Tasks",
            due=due,
            rrule="FREQ=DAILY;COUNT=3",
            __user__={"timezone": "UTC"},
        )
        assert added["result"] == "True"
        uid = added["data"]["uid"]

        result = await caldav_tools.complete_task(
            uid=uid, list_name="Tasks", __user__={"timezone": "UTC"}
        )
        assert result["result"] == "True"
        assert "series continues" in result["data"]

        comp = (await tasks_calendar.todo_by_uid(uid)).component
        assert "RRULE" in comp, "rrule must have been stored on the server"
        assert int(comp["RRULE"]["COUNT"][0]) == 2, "COUNT should decrement"

        all_todos = await tasks_calendar.todos(include_completed=True)
        done_copies = [
            t
            for t in all_todos
            if str(t.component.get("summary")) == "Probe series"
            and str(t.component.get("status") or "").upper() == "COMPLETED"
        ]
        assert len(done_copies) == 1
        assert "RRULE" not in done_copies[0].component
        assert str(done_copies[0].component.get("uid")) != uid
        assert str(done_copies[0].component.get("x-owuinc-completion-of")) == uid

    @pytest.mark.asyncio
    async def test_delete_recurring_task_removes_filed_copies(
        self, caldav_tools, tasks_calendar
    ):
        """delete_task on a recurring master must also remove the completed
        occurrences that complete_task filed under it, so deleting a series
        leaves nothing behind (not even hidden completed copies)."""
        uid = await self._seed_recurring_task(tasks_calendar, "Sweep", count=3)

        completed = await caldav_tools.complete_task(
            summary="Sweep", list_name="Tasks", __user__={"timezone": "UTC"}
        )
        assert completed["result"] == "True"
        assert "series continues" in completed["data"]

        deleted = await caldav_tools.delete_task(uid=uid, list_name="Tasks")
        assert deleted["result"] == "True", f"delete_task failed: {deleted}"

        all_todos = await tasks_calendar.todos(include_completed=True)
        sweeps = [t for t in all_todos if str(t.component.get("summary")) == "Sweep"]
        assert sweeps == [], "no master or filed copy may survive the delete"

    @pytest.mark.asyncio
    async def test_tasks_include_completed_shows_completed(
        self, caldav_tools, tasks_calendar
    ):
        """tasks() hides completed tasks by default; include_completed=True
        surfaces them (including filed occurrences of recurring tasks)."""
        added = await caldav_tools.add_task(
            summary="Done once", list_name="Tasks", __user__={"timezone": "UTC"}
        )
        uid = added["data"]["uid"]
        completed = await caldav_tools.complete_task(
            uid=uid, list_name="Tasks", __user__={"timezone": "UTC"}
        )
        assert completed["result"] == "True"

        hidden = await caldav_tools.tasks(list_name="Tasks", include_uid=True)
        assert all(
            node.get("summary") != "Done once" for node in hidden["data"]
        ), "completed task must be hidden by default"

        shown = await caldav_tools.tasks(
            list_name="Tasks", include_uid=True, include_completed=True
        )
        found = [node for node in shown["data"] if node.get("summary") == "Done once"]
        assert len(found) == 1
        assert found[0]["uid"] == uid
        assert str(found[0]["status"]).upper() == "COMPLETED"

    @pytest.mark.asyncio
    async def test_complete_recurring_task_entire_series(
        self, caldav_tools, tasks_calendar
    ):
        """entire_series=True completes the master and drops its RRULE."""
        uid = await self._seed_recurring_task(tasks_calendar, "Audit", count=3)

        result = await caldav_tools.complete_task(
            summary="Audit",
            list_name="Tasks",
            entire_series=True,
            __user__={"timezone": "UTC"},
        )
        assert result["result"] == "True"
        assert "series ended" in result["data"]

        master = await tasks_calendar.todo_by_uid(uid)
        comp = master.component
        assert str(comp.get("status") or "").upper() == "COMPLETED"
        assert "RRULE" not in comp

        all_todos = await tasks_calendar.todos(include_completed=True)
        audits = [t for t in all_todos if str(t.component.get("summary")) == "Audit"]
        assert len(audits) == 1, "no extra completed copy should be filed"

    @staticmethod
    async def _seed_todo(cal, uid: str, summary: str, related_to: str | None = None):
        """PUT a raw VTODO with RELATED-TO that has no RELTYPE parameter."""
        zi = ZoneInfo("UTC")
        stamp = datetime.now(zi).strftime("%Y%m%dT%H%M%SZ")
        rel = f"RELATED-TO:{related_to}\r\n" if related_to else ""
        ical = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//owuinc-test//EN\r\n"
            "BEGIN:VTODO\r\n"
            f"UID:{uid}\r\nSUMMARY:{summary}\r\nDTSTAMP:{stamp}\r\n{rel}"
            "END:VTODO\r\nEND:VCALENDAR\r\n"
        )
        await cal.save_todo(ical=ical)

    @pytest.mark.asyncio
    async def test_tasks_nests_link_without_reltype(self, caldav_tools, tasks_calendar):
        """RELATED-TO without a RELTYPE parameter means PARENT (RFC 5545)."""
        await self._seed_todo(tasks_calendar, "pt-parent", "Plan trip")
        await self._seed_todo(
            tasks_calendar, "pt-child", "Book hotel", related_to="pt-parent"
        )
        tree = await caldav_tools.tasks(list_name="Tasks")
        assert tree["result"] == "True"
        roots = {t["summary"]: t for t in tree["data"]}
        assert "Book hotel" not in roots, "child must not appear as a root"
        kids = [s["summary"] for s in roots["Plan trip"].get("subtasks", [])]
        assert "Book hotel" in kids

    @pytest.mark.asyncio
    async def test_edit_task_cycle_detected_through_reltype_less_link(
        self, caldav_tools, tasks_calendar
    ):
        """A->B (no RELTYPE): reparenting B under A is a cycle; the old
        ancestor walk only counted RELTYPE=PARENT links and missed it."""
        await self._seed_todo(tasks_calendar, "cyc-a", "Cyc A", related_to="cyc-b")
        await self._seed_todo(tasks_calendar, "cyc-b", "Cyc B")
        result = await caldav_tools.edit_task(
            summary="Cyc B", new_related_to="Cyc A", list_name="Tasks"
        )
        assert result["result"] == "False"
        assert "circular" in result["details"]

    @pytest.mark.asyncio
    async def test_delete_task(self, caldav_tools, tasks_calendar):
        """Verify delete_task removes a task from the list."""
        add_result = await caldav_tools.add_task(summary="To delete", list_name="Tasks")
        summary = add_result["data"]["summary"]
        del_result = await caldav_tools.delete_task(summary=summary, list_name="Tasks")
        assert del_result["result"] == "True"
        tasks = await caldav_tools.tasks(list_name="Tasks")
        summaries = [t.get("summary") for t in tasks["data"]]
        assert summary not in summaries


class TestEventOperations:
    """Tests for calendar event CRUD: create, get, edit, delete."""

    @pytest_asyncio.fixture
    async def personal_calendar(self, caldav_tools):
        """Create a Personal calendar on the Radicale server."""
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Personal", cal_id="personal")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest_asyncio.fixture
    async def future_event(self, caldav_tools, personal_calendar):
        """Create an event in the near future for testing."""
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        start = (now + timedelta(hours=1)).isoformat()
        end = (now + timedelta(hours=2)).isoformat()
        result = await caldav_tools.create_calendar_event(
            summary="Test event",
            calendar_name="Personal",
            start=start,
            end=end,
            __user__={"timezone": "America/New_York"},
        )
        summary = result["data"]["summary"]
        yield summary
        try:
            await caldav_tools.delete_calendar_event(
                summary=summary, calendar_name="Personal"
            )
        except Exception:
            pass

    @pytest.mark.asyncio
    async def test_create_calendar_event(self, caldav_tools, personal_calendar):
        """Verify create_calendar_event creates an event and returns {uid, summary}."""
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        start = (now + timedelta(hours=1)).isoformat()
        end = (now + timedelta(hours=2)).isoformat()
        result = await caldav_tools.create_calendar_event(
            summary="Integration test event",
            calendar_name="Personal",
            start=start,
            end=end,
            __user__={"timezone": "America/New_York"},
        )
        assert result["result"] == "True"
        assert "data" in result
        assert result["data"]["summary"] == "Integration test event"
        assert result["data"]["uid"]

    @pytest.mark.asyncio
    async def test_calendar_events(self, caldav_tools, future_event):
        """Verify calendar_events surfaces the future event.

        Radicale ignores server-side time-range filters, so this also
        covers the client-side window fallback (refetch + local filter).
        """
        result = await caldav_tools.calendar_events(
            calendar_name="Personal", __user__={"timezone": "America/New_York"}
        )
        assert result["result"] == "True"
        summaries = [e.get("summary") for e in result["data"]]
        assert "Test event" in summaries

    @staticmethod
    async def _seed_event(
        cal,
        uid: str,
        summary: str,
        dtstart=None,
        dtend=None,
        rrule: str | None = None,
        exdates=(),
    ):
        """PUT a raw VEVENT so uid/RRULE/EXDATE are fully controlled."""
        zi = ZoneInfo("UTC")

        def f(dt):
            return dt.strftime("%Y%m%dT%H%M%SZ")

        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//owuinc-test//EN",
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"SUMMARY:{summary}",
            f"DTSTAMP:{f(datetime.now(zi))}",
        ]
        if dtstart:
            lines.append(f"DTSTART:{f(dtstart)}")
        if dtend:
            lines.append(f"DTEND:{f(dtend)}")
        if rrule:
            lines.append(f"RRULE:{rrule}")
        for ex in exdates:
            lines.append(f"EXDATE:{f(ex)}")
        lines += ["END:VEVENT", "END:VCALENDAR", ""]
        await cal.save_event(ical="\r\n".join(lines))

    @pytest.mark.asyncio
    async def test_calendar_events_expands_recurring_with_exdate(
        self, caldav_tools, personal_calendar
    ):
        """Recurring series expands to one entry per occurrence inside the
        window, and the EXDATE instance is dropped.

        (RECURRENCE-ID overrides share the master's UID; Radicale rejects
        duplicate UIDs with 409, so override handling is unit-tested
        against the pure expander instead.)
        """
        zi = ZoneInfo("UTC")
        base = datetime.now(zi).replace(second=0, microsecond=0) + timedelta(hours=1)
        uid = "recurring-series-test"
        await self._seed_event(
            personal_calendar,
            uid,
            "Standup",
            base,
            base + timedelta(hours=1),
            rrule="FREQ=DAILY;COUNT=3",
            exdates=(base + timedelta(days=1),),
        )

        result = await caldav_tools.calendar_events(
            calendar_name="Personal", __user__={"timezone": "UTC"}
        )
        assert result["result"] == "True"
        occurrences = [e for e in result["data"] if e.get("rrule")]
        assert len(occurrences) == 2, "COUNT=3 minus one EXDATE instance"
        day2 = (base + timedelta(days=1)).strftime("%Y-%m-%d")
        assert not any(
            e["dtstart"].startswith(day2) for e in occurrences
        ), "EXDATE instance must not be returned"
        starts = sorted(e["dtstart"] for e in occurrences)
        assert starts[0] == base.isoformat()
        assert starts[1] == (base + timedelta(days=2)).isoformat()

    @pytest.mark.asyncio
    async def test_edit_calendar_event(self, caldav_tools, future_event):
        """Verify edit_calendar_event modifies an event's summary."""
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        new_start = (now + timedelta(hours=3)).isoformat()
        edit_result = await caldav_tools.edit_calendar_event(
            summary=future_event,
            calendar_name="Personal",
            new_summary="Edited event",
            new_start=new_start,
            __user__={"timezone": "America/New_York"},
        )
        assert edit_result["result"] == "True"
        # Verify via raw cal.events() — calendar_events can't be used
        # because Radicale ignores time-range filters in search()
        cal = await _get_calendar(caldav_tools, "Personal")
        events = await cal.events()
        for e in events:
            if e.component["summary"] == "Edited event":
                break
        else:
            assert False, "Event not found after edit"

    @pytest.mark.asyncio
    async def test_delete_calendar_event(self, caldav_tools, personal_calendar):
        """Verify delete_calendar_event removes an event."""
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        start = (now + timedelta(hours=1)).isoformat()
        end = (now + timedelta(hours=2)).isoformat()
        add_result = await caldav_tools.create_calendar_event(
            summary="To delete",
            calendar_name="Personal",
            start=start,
            end=end,
            __user__={"timezone": "America/New_York"},
        )
        summary = add_result["data"]["summary"]
        del_result = await caldav_tools.delete_calendar_event(
            summary=summary, calendar_name="Personal"
        )
        assert del_result["result"] == "True"
        # Verify via raw cal.events() — calendar_events can't be used
        # because Radicale ignores time-range filters in search()
        cal = await _get_calendar(caldav_tools, "Personal")
        event_summaries = [e.component["summary"] for e in await cal.events()]
        assert summary not in event_summaries


class TestTaskEventUsability:
    """Batch E: due/start on tasks, all-day events, range + component filters."""

    @pytest_asyncio.fixture
    async def tasks_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Tasks", cal_id="tasks")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest_asyncio.fixture
    async def personal_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Personal", cal_id="personal")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest.mark.asyncio
    async def test_add_task_due_and_status(self, caldav_tools, tasks_calendar):
        result = await caldav_tools.add_task(
            "Buy milk", list_name="Tasks", due="2026-10-01T09:00"
        )
        assert result["result"] == "True"
        tasks = await caldav_tools.tasks(list_name="Tasks")
        assert tasks["result"] == "True"
        mine = [t for t in tasks["data"] if t.get("summary") == "Buy milk"]
        assert mine, "task should appear in tasks()"
        assert mine[0]["due"].startswith("2026-10-01")
        assert "status" in mine[0]
        # null fields are omitted from tasks() output entirely
        assert "percent-complete" not in mine[0]

    @pytest.mark.asyncio
    async def test_add_task_start_and_priority_clamped(
        self, caldav_tools, tasks_calendar
    ):
        result = await caldav_tools.add_task(
            "Starts soon", list_name="Tasks", priority=99, start="2026-10-01"
        )
        assert result["result"] == "True"
        tasks = await caldav_tools.tasks(list_name="Tasks")
        mine = [t for t in tasks["data"] if t.get("summary") == "Starts soon"]
        assert mine and mine[0]["priority"] == "9"

    @pytest.mark.asyncio
    async def test_add_task_rejects_bad_due(self, caldav_tools, tasks_calendar):
        result = await caldav_tools.add_task(
            "Bad due", list_name="Tasks", due="tomorrow-ish"
        )
        assert result["result"] == "False"
        assert "ISO 8601" in result["details"]

    @pytest.mark.asyncio
    async def test_all_day_event(self, caldav_tools, personal_calendar):
        result = await caldav_tools.create_calendar_event(
            "Holiday", calendar_name="Personal", start="2026-10-05", end="2026-10-07"
        )
        assert result["result"] == "True"
        events = await caldav_tools.calendar_events(
            calendar_name="Personal", start="2026-10-01", days=10
        )
        assert events["result"] == "True"
        mine = [e for e in events["data"] if e.get("summary") == "Holiday"]
        assert mine, "all-day event should appear"
        assert mine[0]["dtstart"] == "2026-10-05"
        assert mine[0]["dtend"] == "2026-10-08"

    @pytest.mark.asyncio
    async def test_all_day_default_is_single_day(self, caldav_tools, personal_calendar):
        """No explicit end must yield a one-day event: DTEND = start + 1 (exclusive)."""
        result = await caldav_tools.create_calendar_event(
            "Solo", calendar_name="Personal", start="2026-10-05"
        )
        assert result["result"] == "True"
        events = await caldav_tools.calendar_events(
            calendar_name="Personal", start="2026-10-01", days=10
        )
        mine = [e for e in events["data"] if e.get("summary") == "Solo"]
        assert mine, "all-day event should appear"
        assert mine[0]["dtstart"] == "2026-10-05"
        assert mine[0]["dtend"] == "2026-10-06"

    @pytest.mark.asyncio
    async def test_all_day_default_duration_is_one_day(
        self, caldav_tools, personal_calendar
    ):
        """Serialized span for a no-end all-day event must be exactly one day."""
        from datetime import date as _date

        await caldav_tools.create_calendar_event(
            "OneNight", calendar_name="Personal", start="2026-10-15"
        )
        events = await caldav_tools.calendar_events(
            calendar_name="Personal", start="2026-10-01", days=30
        )
        mine = [e for e in events["data"] if e.get("summary") == "OneNight"]
        assert mine, "all-day event should appear"
        s = _date.fromisoformat(mine[0]["dtstart"])
        e = _date.fromisoformat(mine[0]["dtend"])
        assert (e - s).days == 1  # DTEND exclusive => one-day event

    @pytest.mark.asyncio
    async def test_event_end_before_start_rejected(
        self, caldav_tools, personal_calendar
    ):
        result = await caldav_tools.create_calendar_event(
            "Bad",
            calendar_name="Personal",
            start="2026-10-05T10:00",
            end="2026-10-05T09:00",
        )
        assert result["result"] == "False"
        assert "end must be after start" in result["details"]

    @pytest.mark.asyncio
    async def test_calendar_events_custom_range(self, caldav_tools, personal_calendar):
        from datetime import datetime, timedelta

        now = datetime.now()
        far = (now + timedelta(days=200)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        window_start = (far - timedelta(days=4)).replace(hour=0, minute=0)
        result = await caldav_tools.create_calendar_event(
            "Later",
            calendar_name="Personal",
            start=far.isoformat(),
            __user__={"timezone": "UTC"},
        )
        assert result["result"] == "True"
        default_window = await caldav_tools.calendar_events(calendar_name="Personal")
        assert not [e for e in default_window["data"] if e.get("summary") == "Later"]
        wide = await caldav_tools.calendar_events(
            calendar_name="Personal", start=window_start.isoformat(), days=10
        )
        assert [e for e in wide["data"] if e.get("summary") == "Later"]

    @pytest.mark.asyncio
    async def test_component_set_separates_calendars_and_task_lists(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        event_only = await _make_calendar(
            principal, name="EventOnly", cal_id="eventonly", supported=["VEVENT"]
        )
        todo_only = await _make_calendar(
            principal, name="TodoOnly", cal_id="todoonly", supported=["VTODO"]
        )
        try:
            caldav_tools.valves.CALENDAR_WHITELIST = "EventOnly,TodoOnly"
            caldav_tools.valves.TASK_LIST_WHITELIST = "EventOnly,TodoOnly"
            calendars = await caldav_tools.calendars()
            lists = await caldav_tools.task_lists()
            assert calendars["result"] == "True"
            assert "EventOnly" in calendars["data"]
            assert "TodoOnly" not in calendars["data"]
            assert lists["result"] == "True"
            assert "TodoOnly" in lists["data"]
            assert "EventOnly" not in lists["data"]
        finally:
            for cal in (event_only, todo_only):
                try:
                    await cal.delete()
                except Exception:
                    pass


class TestEditEventRangeValidation:
    """edit_calendar_event enforces the same range rules as create."""

    @pytest_asyncio.fixture
    async def personal_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Personal", cal_id="personal")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    async def _component(self, caldav_tools, summary):
        client = await caldav_tools._caldav_client()
        try:
            cal = await caldav_tools._get_calendar(await client.principal(), "Personal")
            ev = await caldav_tools._find_event_by_summary(cal, summary)
            return ev.component
        finally:
            await client.close()

    async def _create(self, caldav_tools, summary, start, end=None):
        res = await caldav_tools.create_calendar_event(
            summary=summary,
            calendar_name="Personal",
            start=start,
            end=end,
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"

    @pytest.mark.asyncio
    async def test_end_before_start_rejected_event_untouched(
        self, caldav_tools, personal_calendar
    ):
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        await self._create(
            caldav_tools,
            "Range Bad",
            (now + timedelta(hours=2)).isoformat(),
            (now + timedelta(hours=3)).isoformat(),
        )
        res = await caldav_tools.edit_calendar_event(
            summary="Range Bad",
            calendar_name="Personal",
            new_start=(now + timedelta(hours=5)).isoformat(),
            new_end=(now + timedelta(hours=1)).isoformat(),
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "False"
        comp = await self._component(caldav_tools, "Range Bad")
        # The server round-trips TZID as a plain offset with a naive dt.
        assert comp["dtstart"].dt == (now + timedelta(hours=2)).replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_date_only_start_needs_date_only_end(
        self, caldav_tools, personal_calendar
    ):
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        await self._create(
            caldav_tools,
            "Range Mixed",
            (now + timedelta(hours=2)).isoformat(),
            (now + timedelta(hours=3)).isoformat(),
        )
        res = await caldav_tools.edit_calendar_event(
            summary="Range Mixed",
            calendar_name="Personal",
            new_start="2026-12-01",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "False"
        assert "date-only" in res["details"]

    @pytest.mark.asyncio
    async def test_date_only_end_needs_date_only_start(
        self, caldav_tools, personal_calendar
    ):
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        await self._create(
            caldav_tools,
            "Range Mixed2",
            (now + timedelta(hours=2)).isoformat(),
            (now + timedelta(hours=3)).isoformat(),
        )
        res = await caldav_tools.edit_calendar_event(
            summary="Range Mixed2",
            calendar_name="Personal",
            new_end="2026-12-05",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "False"
        assert "date-only" in res["details"]

    @pytest.mark.asyncio
    async def test_timed_edit_to_all_day(self, caldav_tools, personal_calendar):
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        await self._create(
            caldav_tools,
            "Range AllDay",
            (now + timedelta(hours=2)).isoformat(),
            (now + timedelta(hours=3)).isoformat(),
        )
        res = await caldav_tools.edit_calendar_event(
            summary="Range AllDay",
            calendar_name="Personal",
            new_start="2026-12-01",
            new_end="2026-12-03",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"
        comp = await self._component(caldav_tools, "Range AllDay")
        from datetime import date

        assert comp["dtstart"].dt == date(2026, 12, 1)
        assert comp["dtend"].dt == date(2026, 12, 4)  # exclusive

    @pytest.mark.asyncio
    async def test_valid_timed_shift_succeeds(self, caldav_tools, personal_calendar):
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        await self._create(
            caldav_tools,
            "Range Shift",
            (now + timedelta(hours=1)).isoformat(),
            (now + timedelta(hours=2)).isoformat(),
        )
        res = await caldav_tools.edit_calendar_event(
            summary="Range Shift",
            calendar_name="Personal",
            new_start=(now + timedelta(hours=4)).isoformat(),
            new_end=(now + timedelta(hours=5)).isoformat(),
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"
        comp = await self._component(caldav_tools, "Range Shift")
        assert comp["dtstart"].dt == (now + timedelta(hours=4)).replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_all_day_start_only_move_shifts_end(
        self, caldav_tools, personal_calendar
    ):
        await self._create(caldav_tools, "AllDay Shift", "2026-12-10", "2026-12-12")
        res = await caldav_tools.edit_calendar_event(
            summary="AllDay Shift",
            calendar_name="Personal",
            new_start="2026-12-20",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"
        comp = await self._component(caldav_tools, "AllDay Shift")
        from datetime import date

        assert comp["dtstart"].dt == date(2026, 12, 20)
        # Same 3-day length, end shifted.
        assert comp["dtend"].dt == date(2026, 12, 23)

    @pytest.mark.asyncio
    async def test_all_day_start_only_move_earlier_shifts_end(
        self, caldav_tools, personal_calendar
    ):
        await self._create(caldav_tools, "AllDay Earlier", "2026-12-10", "2026-12-12")
        res = await caldav_tools.edit_calendar_event(
            summary="AllDay Earlier",
            calendar_name="Personal",
            new_start="2026-12-05",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"
        comp = await self._component(caldav_tools, "AllDay Earlier")
        from datetime import date

        assert comp["dtstart"].dt == date(2026, 12, 5)
        # Same 3-day length, end shifted earlier (exclusive).
        assert comp["dtend"].dt == date(2026, 12, 8)

    @pytest.mark.asyncio
    async def test_timed_start_only_move_earlier_preserves_length(
        self, caldav_tools, personal_calendar
    ):
        zi = ZoneInfo("America/New_York")
        now = datetime.now(zi).replace(second=0, microsecond=0)
        await self._create(
            caldav_tools,
            "Timed Earlier",
            (now + timedelta(hours=5)).isoformat(),
            (now + timedelta(hours=6)).isoformat(),
        )
        res = await caldav_tools.edit_calendar_event(
            summary="Timed Earlier",
            calendar_name="Personal",
            new_start=(now + timedelta(hours=2)).isoformat(),
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"
        comp = await self._component(caldav_tools, "Timed Earlier")
        assert comp["dtstart"].dt.replace(tzinfo=None) == (
            now + timedelta(hours=2)
        ).replace(tzinfo=None)
        # 1-hour length preserved, not extended back to the old end.
        assert comp["dtend"].dt.replace(tzinfo=None) == (
            now + timedelta(hours=3)
        ).replace(tzinfo=None)

    @pytest.mark.asyncio
    async def test_all_day_explicit_bad_range_rejected(
        self, caldav_tools, personal_calendar
    ):
        await self._create(caldav_tools, "AllDay Bad", "2026-12-10", "2026-12-12")
        res = await caldav_tools.edit_calendar_event(
            summary="AllDay Bad",
            calendar_name="Personal",
            new_start="2026-12-20",
            new_end="2026-12-15",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "False"
        assert "before start" in res["details"]


def _due_date(todo):
    """Date part of a todo's DUE property as an ISO string, or None."""
    d = todo.component.get("due")
    if d is None:
        return None
    dt = d.dt
    return (dt.date() if isinstance(dt, datetime) else dt).isoformat()


async def _raw_todos(caldav_tools, list_name):
    client = await caldav_tools._caldav_client()
    try:
        cal = await caldav_tools._get_calendar(await client.principal(), list_name)
        return await cal.todos(include_completed=True)
    finally:
        await client.close()


async def _raw_events(caldav_tools, calendar_name):
    client = await caldav_tools._caldav_client()
    try:
        cal = await caldav_tools._get_calendar(await client.principal(), calendar_name)
        return await cal.events()
    finally:
        await client.close()


class TestSummaryOnlyDisambiguation:
    """When an item is targeted by summary, same-summary collisions are
    resolved by due/start date and description. The disambiguation error
    describes candidates by those fields only — a uid is surfaced only when a
    getter is explicitly asked for it via include_uid, never here."""

    @pytest_asyncio.fixture
    async def tasks_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Tasks", cal_id="tasks")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest_asyncio.fixture
    async def personal_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Personal", cal_id="personal")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    async def _two_call_mom(self, caldav_tools):
        """Two 'Call mom' tasks: one due, one without. Returns the due date."""
        due = (datetime.now() + timedelta(days=30)).date().isoformat()
        assert (
            await caldav_tools.add_task(summary="Call mom", due=due, list_name="Tasks")
        )["result"] == "True"
        assert (await caldav_tools.add_task(summary="Call mom", list_name="Tasks"))[
            "result"
        ] == "True"
        return due

    # -- edit_task -------------------------------------------------------

    @pytest.mark.asyncio
    async def test_edit_task_ambiguity_lists_candidates_not_uid(
        self, caldav_tools, tasks_calendar
    ):
        due = await self._two_call_mom(caldav_tools)
        res = await caldav_tools.edit_task(
            summary="Call mom", new_priority=1, list_name="Tasks"
        )
        assert res["result"] == "False"
        details = res["details"]
        assert "2 tasks named 'Call mom'" in details
        assert "no due date" in details  # the no-due candidate is described
        assert due in details  # by its due date, ...
        assert "uid" not in details.lower()  # ... never by uid

    @pytest.mark.asyncio
    async def test_edit_task_due_narrows_to_the_right_one(
        self, caldav_tools, tasks_calendar
    ):
        due = await self._two_call_mom(caldav_tools)
        res = await caldav_tools.edit_task(
            summary="Call mom", due=due, new_priority=1, list_name="Tasks"
        )
        assert res["result"] == "True"
        todos = [
            t
            for t in await _raw_todos(caldav_tools, "Tasks")
            if str(t.component["summary"]) == "Call mom"
        ]
        edited = [t for t in todos if _due_date(t) == due]
        untouched = [t for t in todos if _due_date(t) is None]
        assert int(str(edited[0].component["priority"])) == 1
        assert int(str(untouched[0].component.get("priority") or 0)) == 0

    # -- complete_task ---------------------------------------------------

    @pytest.mark.asyncio
    async def test_complete_task_ambiguity_then_due(self, caldav_tools, tasks_calendar):
        due = await self._two_call_mom(caldav_tools)
        amb = await caldav_tools.complete_task(summary="Call mom", list_name="Tasks")
        assert amb["result"] == "False"
        assert "2 tasks named 'Call mom'" in amb["details"]
        res = await caldav_tools.complete_task(
            summary="Call mom", due=due, list_name="Tasks"
        )
        assert res["result"] == "True"
        todos = [
            t
            for t in await _raw_todos(caldav_tools, "Tasks")
            if str(t.component["summary"]) == "Call mom"
        ]
        done = [t for t in todos if _due_date(t) == due]
        open_ = [t for t in todos if _due_date(t) is None]
        assert str(done[0].component.get("status") or "").upper() == "COMPLETED"
        assert str(open_[0].component.get("status") or "").upper() != "COMPLETED"

    # -- delete_task -----------------------------------------------------

    @pytest.mark.asyncio
    async def test_delete_task_ambiguity_then_due(self, caldav_tools, tasks_calendar):
        due = await self._two_call_mom(caldav_tools)
        amb = await caldav_tools.delete_task(summary="Call mom", list_name="Tasks")
        assert amb["result"] == "False"
        assert "2 tasks named 'Call mom'" in amb["details"]
        res = await caldav_tools.delete_task(
            summary="Call mom", due=due, list_name="Tasks"
        )
        assert res["result"] == "True"
        remaining = [
            t
            for t in await _raw_todos(caldav_tools, "Tasks")
            if str(t.component["summary"]) == "Call mom"
        ]
        assert len(remaining) == 1
        assert _due_date(remaining[0]) is None  # the due one was deleted

    # -- unique name needs no disambiguation -----------------------------

    @pytest.mark.asyncio
    async def test_unique_summary_edits_with_summary_only(
        self, caldav_tools, tasks_calendar
    ):
        assert (await caldav_tools.add_task(summary="Only one", list_name="Tasks"))[
            "result"
        ] == "True"
        res = await caldav_tools.edit_task(
            summary="Only one", new_priority=2, list_name="Tasks"
        )
        assert res["result"] == "True"

    # -- events ----------------------------------------------------------

    async def _two_standups(self, caldav_tools):
        zi = ZoneInfo("America/New_York")
        base = datetime.now(zi).replace(hour=9, minute=0, second=0, microsecond=0)
        day1 = (base + timedelta(days=40)).replace(microsecond=0)
        day2 = (base + timedelta(days=41)).replace(microsecond=0)
        for day in (day1, day2):
            r = await caldav_tools.create_calendar_event(
                summary="Standup",
                calendar_name="Personal",
                start=day.isoformat(),
                end=(day + timedelta(hours=1)).isoformat(),
                __user__={"timezone": "America/New_York"},
            )
            assert r["result"] == "True"
        return day1.date().isoformat(), day2.date().isoformat()

    @pytest.mark.asyncio
    async def test_edit_event_ambiguity_lists_start_times_not_uid(
        self, caldav_tools, personal_calendar
    ):
        day1, day2 = await self._two_standups(caldav_tools)
        res = await caldav_tools.edit_calendar_event(
            summary="Standup",
            new_location="Room B",
            calendar_name="Personal",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "False"
        details = res["details"]
        assert "2 events named 'Standup'" in details
        assert day1 in details and day2 in details  # both start dates listed
        assert "uid" not in details.lower()

    @pytest.mark.asyncio
    async def test_edit_event_on_date_narrows_to_the_right_one(
        self, caldav_tools, personal_calendar
    ):
        day1, day2 = await self._two_standups(caldav_tools)
        res = await caldav_tools.edit_calendar_event(
            summary="Standup",
            on_date=day2,
            new_summary="Standup Edited",
            calendar_name="Personal",
            __user__={"timezone": "America/New_York"},
        )
        assert res["result"] == "True"
        events = await _raw_events(caldav_tools, "Personal")
        summaries = sorted(str(e.component["summary"]) for e in events)
        assert summaries == ["Standup", "Standup Edited"]
        # the one that kept the old name is the day-1 event
        kept = [e for e in events if str(e.component["summary"]) == "Standup"][0]
        assert kept.component["dtstart"].dt.date().isoformat() == day1


class TestUidTargeting:
    """Creators always return the new item's uid; getters surface it only when
    asked (include_uid=True); the CRUD tools then target an item by that uid
    exactly, skipping summary disambiguation."""

    @pytest_asyncio.fixture
    async def tasks_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Tasks", cal_id="tasks")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @pytest_asyncio.fixture
    async def personal_calendar(self, caldav_tools):
        client = await caldav_tools._caldav_client()
        principal = await client.principal()
        cal = await _make_calendar(principal, name="Personal", cal_id="personal")
        yield cal
        try:
            await cal.delete()
        except Exception:
            pass

    @staticmethod
    def _walk(nodes):
        for node in nodes:
            yield node
            yield from TestUidTargeting._walk(node.get("subtasks", []))

    @pytest.mark.asyncio
    async def test_add_task_returns_uid(self, caldav_tools, tasks_calendar):
        res = await caldav_tools.add_task(summary="Plain", list_name="Tasks")
        assert res["result"] == "True"
        assert isinstance(res["data"], dict)
        assert res["data"]["summary"] == "Plain"
        assert res["data"]["uid"]

    @pytest.mark.asyncio
    async def test_tasks_flag_toggles_uid(self, caldav_tools, tasks_calendar):
        created = await caldav_tools.add_task(summary="Flagged", list_name="Tasks")
        uid = created["data"]["uid"]
        hidden = await caldav_tools.tasks(list_name="Tasks")
        assert all("uid" not in n for n in self._walk(hidden["data"]))
        shown = await caldav_tools.tasks(list_name="Tasks", include_uid=True)
        uids = {n.get("uid") for n in self._walk(shown["data"])}
        assert uid in uids

    @pytest.mark.asyncio
    async def test_edit_complete_delete_by_uid(self, caldav_tools, tasks_calendar):
        a = await caldav_tools.add_task(summary="Ed", list_name="Tasks")
        b = await caldav_tools.add_task(summary="Co", list_name="Tasks")
        c = await caldav_tools.add_task(summary="Del", list_name="Tasks")
        ua, ub, uc = (x["data"]["uid"] for x in (a, b, c))

        assert (
            await caldav_tools.edit_task(
                uid=ua, new_summary="Ed Done", list_name="Tasks"
            )
        )["result"] == "True"
        assert (
            await caldav_tools.complete_task(
                uid=ub, list_name="Tasks", __user__={"timezone": "UTC"}
            )
        )["result"] == "True"
        assert (await caldav_tools.delete_task(uid=uc, list_name="Tasks"))[
            "result"
        ] == "True"

        shown = await caldav_tools.tasks(list_name="Tasks", include_uid=True)
        uids = {n.get("uid") for n in self._walk(shown["data"])}
        summaries = {n.get("summary") for n in self._walk(shown["data"])}
        assert ua in uids and "Ed Done" in summaries  # edited, still open
        assert ub not in uids  # completed -> filtered from tasks()
        assert uc not in uids  # deleted

    @pytest.mark.asyncio
    async def test_subtask_parent_by_uid(self, caldav_tools, tasks_calendar):
        parent = await caldav_tools.add_task(summary="P", list_name="Tasks")
        pid = parent["data"]["uid"]
        child = await caldav_tools.add_task(summary="C", parent=pid, list_name="Tasks")
        assert child["result"] == "True", child
        cid = child["data"]["uid"]
        shown = await caldav_tools.tasks(list_name="Tasks", include_uid=True)
        node = next(n for n in self._walk(shown["data"]) if n.get("uid") == pid)
        assert any(s.get("uid") == cid for s in node.get("subtasks", []))

    @pytest.mark.asyncio
    async def test_events_uid_roundtrip(self, caldav_tools, personal_calendar):
        zi = ZoneInfo("America/New_York")
        day = datetime.now(zi).replace(
            hour=9, minute=0, second=0, microsecond=0
        ) + timedelta(days=2)
        created = await caldav_tools.create_calendar_event(
            summary="Ritual",
            calendar_name="Personal",
            start=day.isoformat(),
            end=(day + timedelta(hours=1)).isoformat(),
            __user__={"timezone": "America/New_York"},
        )
        assert created["result"] == "True", created
        uid = created["data"]["uid"]

        user = {"timezone": "America/New_York"}
        hidden = await caldav_tools.calendar_events(
            calendar_name="Personal", __user__=user
        )
        assert all("uid" not in e for e in hidden["data"])
        shown = await caldav_tools.calendar_events(
            calendar_name="Personal", include_uid=True, __user__=user
        )
        assert uid in {e.get("uid") for e in shown["data"]}

        assert (
            await caldav_tools.edit_calendar_event(
                uid=uid, new_location="Room Z", calendar_name="Personal"
            )
        )["result"] == "True"
        assert (
            await caldav_tools.delete_calendar_event(uid=uid, calendar_name="Personal")
        )["result"] == "True"
        after = await caldav_tools.calendar_events(
            calendar_name="Personal", include_uid=True, __user__=user
        )
        assert uid not in {e.get("uid") for e in after["data"]}
