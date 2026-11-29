"""Unit tests for per-user valve merging."""

from owuinc.owuinc import Tools, _merge_user_valves


def _admin():
    return Tools.Valves(
        NEXTCLOUD_BASE_URL="https://nc.example",
        NEXTCLOUD_USERNAME="adminuser",
        NEXTCLOUD_APP_PASSWORD="adminpass",
        SANDBOX_DIR="sandbox-a",
    )


def _merged(user=None):
    """Merge against a fresh admin valves instance."""
    return _merge_user_valves(_admin(), user, Tools.UserValves)


class TestMergeUserValves:
    def test_no_user_valves_returns_admin_unchanged(self):
        admin = _admin()
        result = _merge_user_valves(admin, None, Tools.UserValves)
        assert result is admin

    def test_untouched_fields_fall_through_to_admin(self):
        # A user who configured only their credentials keeps every
        # admin-set value for the fields they left at defaults.
        merged = _merged(
            Tools.UserValves(
                NEXTCLOUD_USERNAME="user-b",
                NEXTCLOUD_APP_PASSWORD="userpass",
            )
        )
        assert merged.NEXTCLOUD_USERNAME == "user-b"
        assert merged.NEXTCLOUD_APP_PASSWORD == "userpass"
        assert merged.SANDBOX_DIR == "sandbox-a"
        assert merged.NEXTCLOUD_BASE_URL == "https://nc.example"

    def test_user_set_values_equal_to_defaults_do_not_override(self):
        # SANDBOX_DIR default is ".": setting it to the default must
        # not override the admin's custom sandbox.
        merged = _merged(Tools.UserValves(SANDBOX_DIR="."))
        assert merged.SANDBOX_DIR == "sandbox-a"

    def test_admin_instance_is_never_mutated(self):
        admin = _admin()
        _merge_user_valves(
            admin,
            Tools.UserValves(SANDBOX_DIR="sandbox-c"),
            Tools.UserValves,
        )
        assert admin.SANDBOX_DIR == "sandbox-a"

    def test_merge_returns_independent_instance(self):
        merged = _merged(Tools.UserValves(SANDBOX_DIR="sandbox-c"))
        assert merged.SANDBOX_DIR == "sandbox-c"
        assert merged is not _admin()

    def test_non_pydantic_user_valves(self):
        merged = _merged({"SANDBOX_DIR": "sandbox-c"})
        assert merged.SANDBOX_DIR == "sandbox-c"

    def test_unknown_user_fields_are_ignored(self):
        merged = _merged({"NO_SUCH_FIELD": "x", "SANDBOX_DIR": "sandbox-c"})
        assert merged.SANDBOX_DIR == "sandbox-c"
        assert not hasattr(merged, "NO_SUCH_FIELD")

    def test_missing_user_valves_class_defers_to_admin(self):
        # Mock/legacy Tools classes without UserValves keep working.
        admin = _admin()
        result = _merge_user_valves(admin, {"SANDBOX_DIR": "sandbox-c"}, None)
        assert result is admin


class TestUserValvesSchemaSplit:
    """UserValves is a deliberate strict subset of Valves (admin lock).

    The shared connection layer exists only on Valves: OWUI never offers
    it to users, and a forged or stale __user__ payload carrying it must
    not reach the merged valves.
    """

    ADMIN_ONLY = [
        "NEXTCLOUD_BASE_URL",
        "WEBDAV_TIMEOUT",
        "CALDAV_TIMEOUT",
    ]

    def test_user_valves_schema_subset(self):
        # Every user field exists on Valves with a mirrored default and type:
        # the merge falls through to admin values, so drift breaks semantics.
        for name, field in Tools.UserValves.model_fields.items():
            assert name in Tools.Valves.model_fields
            vf = Tools.Valves.model_fields[name]
            assert vf.default == field.default
            assert vf.annotation == field.annotation

    def test_admin_only_fields_absent_from_user_schema(self):
        for name in self.ADMIN_ONLY:
            assert name in Tools.Valves.model_fields
            assert name not in Tools.UserValves.model_fields

    def test_forged_admin_only_keys_are_ignored(self):
        merged = _merged(
            {
                "NEXTCLOUD_BASE_URL": "https://evil.example",
                "WEBDAV_TIMEOUT": "999",
                "SANDBOX_DIR": "sandbox-c",
            }
        )
        assert merged.NEXTCLOUD_BASE_URL == "https://nc.example"
        assert merged.SANDBOX_DIR == "sandbox-c"

    def test_user_valves_instance_lacks_admin_only_fields(self):
        user = Tools.UserValves()
        for name in self.ADMIN_ONLY:
            assert not hasattr(user, name)
