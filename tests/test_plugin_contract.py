from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "_dispatcharr_plugin_gluetun_rotate"

ALLOWED_FIELD_TYPES = {"boolean", "number", "string", "text", "select", "info"}
OPT_IN_FLAGS = {
    "count_resets": "--count-resets",
    "count_403": "--count-403",
    "every_account": "--every-account",
}
PLUGIN_HOOK_EVENTS = {
    "channel_start",
    "channel_stop",
    "channel_reconnect",
    "channel_error",
    "channel_buffering",
    "channel_failover",
    "stream_switch",
    "recording_start",
    "recording_end",
    "epg_refresh",
    "epg_error",
    "m3u_refresh",
    "m3u_error",
    "client_connect",
    "client_disconnect",
    "login_failed",
    "epg_blocked",
    "m3u_blocked",
    "vod_start",
    "vod_stop",
}


@pytest.fixture(scope="module")
def manifest() -> dict:
    with (ROOT / "plugin.json").open(encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="module")
def loaded_module():
    namespace = types.ModuleType(PACKAGE_NAME)
    namespace.__path__ = [str(ROOT)]  # type: ignore[attr-defined]
    namespace.__package__ = PACKAGE_NAME
    sys.modules[PACKAGE_NAME] = namespace

    module_name = f"{PACKAGE_NAME}.plugin"
    spec = importlib.util.spec_from_file_location(module_name, ROOT / "plugin.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    REAL_PATHS.update(runtime=module.RUNTIME_DIR, legacy=module.LEGACY_RUNTIME_DIR)
    yield module

    for name in list(sys.modules):
        if name == PACKAGE_NAME or name.startswith(f"{PACKAGE_NAME}."):
            del sys.modules[name]


REAL_PATHS: dict[str, Path] = {}


@pytest.fixture(autouse=True)
def runtime_paths(request, tmp_path, monkeypatch):
    if "loaded_module" not in request.fixturenames:
        return None
    module = request.getfixturevalue("loaded_module")
    runtime = tmp_path / "_data" / "gluetun-rotate"
    monkeypatch.setattr(module, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(module, "LEGACY_RUNTIME_DIR", tmp_path / "gluetun_rotate" / ".runtime")
    return runtime


@pytest.fixture
def isolated_runtime(loaded_module, runtime_paths, monkeypatch):
    runtime = runtime_paths
    monkeypatch.setattr(loaded_module.process, "terminate_strays", lambda *_a, **_k: [])
    if hasattr(loaded_module.process, "find_servers"):
        monkeypatch.setattr(loaded_module.process, "find_servers", lambda *_a, **_k: [])
    return runtime


def test_the_loader_import_path_finds_a_plugin_class(loaded_module):
    assert hasattr(loaded_module, "Plugin")


def test_importing_the_plugin_does_not_need_django(loaded_module):
    assert "django" not in sys.modules
    assert not any(name.startswith("apps.") for name in sys.modules)


def test_the_instance_reports_the_manifest_metadata(loaded_module, manifest):
    plugin = loaded_module.Plugin()
    assert plugin.name == manifest["name"]
    assert plugin.version == manifest["version"]
    assert plugin.description == manifest["description"]
    assert plugin.author == manifest["author"]
    assert plugin.fields == manifest["fields"]
    assert plugin.actions == manifest["actions"]


def test_every_manifest_action_has_a_handler(loaded_module, manifest, isolated_runtime):
    plugin = loaded_module.Plugin()
    for action in manifest["actions"]:
        result = plugin.run(action["id"], {}, {"settings": {}})
        assert not str(result.get("message", "")).startswith("Unknown action")


def test_an_unknown_action_is_refused(loaded_module, isolated_runtime):
    result = loaded_module.Plugin().run("nope", {}, {"settings": {}})
    assert result["status"] == "error"
    assert "Unknown action" in result["message"]


def test_manifest_fields_use_only_types_dispatcharr_can_render(manifest):
    for field in manifest["fields"]:
        assert field["type"] in ALLOWED_FIELD_TYPES, field["id"]


def test_manifest_field_ids_are_unique(manifest):
    ids = [field["id"] for field in manifest["fields"]]
    assert len(ids) == len(set(ids))


def test_the_action_buttons_look_like_one_set(manifest):
    actions = manifest["actions"]
    variants = [action.get("button_variant") for action in actions]
    assert variants.count("filled") == 1
    assert set(variants) <= {"filled", "default"}
    assert all(action.get("button_label") for action in actions)
    assert max(len(a["button_label"]) for a in actions) <= 8


def test_the_destructive_action_is_last_coloured_and_confirmed(manifest):
    last = manifest["actions"][-1]
    assert last["id"] == "remove"
    assert last["button_color"] == "red"
    assert last["confirm"]["required"] is True
    assert [a for a in manifest["actions"] if a.get("button_color")] == [last]


def test_action_labels_and_descriptions_stay_short_and_parallel(manifest):
    for action in manifest["actions"]:
        assert len(action["label"].split()) <= 3, action["id"]
        description = action["description"]
        assert description.endswith("."), action["id"]
        assert description.count(".") == 1, action["id"]
        assert len(description.split()) <= 13, action["id"]


def test_manifest_binds_only_events_that_reach_plugin_hooks(manifest):
    for action in manifest["actions"]:
        for event in action.get("events", []):
            assert event in PLUGIN_HOOK_EVENTS, event


def test_no_action_waits_for_a_channel_to_start(manifest):
    assert all("events" not in action for action in manifest["actions"])


def test_the_manifest_declares_version_one_and_what_the_plugin_does(manifest):
    assert manifest["manifest_version"] == 1
    assert manifest["capabilities"] == ["outbound_network", "persistent_service", "subprocess"]


def test_manifest_carries_what_the_registry_requires(manifest):
    for key in ("name", "version", "description", "author", "license"):
        assert manifest.get(key), key
    assert manifest["license"] == "MIT"
    assert manifest["source_type"] == "external"
    assert "{version}" in manifest["source_url"]


def test_manifest_version_matches_the_package_constant(manifest):
    from gluetun_rotate.constants import PLUGIN_VERSION

    assert manifest["version"] == PLUGIN_VERSION


def test_runtime_state_is_not_kept_in_the_plugin_settings():
    source = (ROOT / "plugin.py").read_text(encoding="utf-8")
    assert "PluginConfig" not in source
    assert "STATE_FILE" in source


def test_the_state_lives_in_a_data_folder_beside_the_plugin_folder(loaded_module):
    assert REAL_PATHS["runtime"] == ROOT.parent / "_data" / "gluetun-rotate"
    assert REAL_PATHS["legacy"] == ROOT / ".runtime"


def test_the_data_folder_given_by_dispatcharr_holds_the_state(
    loaded_module, isolated_runtime, tmp_path
):
    given = tmp_path / "given"
    loaded_module.Plugin().stop({"settings": {}, "reason": "reload", "data_dir": str(given)})
    assert (given / "state.json").is_file()
    assert not isolated_runtime.exists()


def test_a_runtime_folder_left_inside_the_plugin_folder_moves_to_the_data_folder(
    loaded_module, isolated_runtime
):
    legacy = loaded_module.LEGACY_RUNTIME_DIR
    loaded_module.state_module.save(legacy / "state.json", {"applied": True})
    for name in ("gluetun-rotate.jsonl", "rotations.json"):
        (legacy / name).write_text(name, encoding="utf-8")
    loaded_module.Plugin().stop({"settings": {}, "reason": "reload"})
    assert loaded_module.state_module.load(isolated_runtime / "state.json") == {"applied": True}
    for name in ("gluetun-rotate.jsonl", "rotations.json"):
        assert (isolated_runtime / name).read_text(encoding="utf-8") == name
    assert not legacy.exists()


@pytest.mark.parametrize("reason", ["reload", "disable", "delete"])
def test_stopping_never_removes_the_data_folder(loaded_module, isolated_runtime, reason):
    loaded_module.state_module.save(isolated_runtime / "state.json", {"applied": True})
    (isolated_runtime / "rotations.json").write_text("[1]", encoding="utf-8")
    loaded_module.Plugin().stop({"settings": {}, "reason": reason})
    assert (isolated_runtime / "rotations.json").read_text(encoding="utf-8") == "[1]"
    assert (isolated_runtime / "state.json").is_file()


def test_applying_without_the_dispatcharr_key_says_so(loaded_module, isolated_runtime):
    result = loaded_module.Plugin().run("apply", {}, {"settings": {"gluetun_api_key": "g"}})
    assert result["status"] == "error"
    assert "Dispatcharr API key" in result["message"]


def test_applying_without_the_gluetun_key_says_so(loaded_module, isolated_runtime):
    result = loaded_module.Plugin().run("apply", {}, {"settings": {"api_key": "k"}})
    assert result["status"] == "error"
    assert "Gluetun" in result["message"]


def test_settings_read_by_the_code_are_declared_in_the_manifest(manifest):
    declared = {field["id"] for field in manifest["fields"]}
    assert {"api_key", "gluetun_api_key", "api_url", "gluetun_url", *OPT_IN_FLAGS} <= declared


def test_the_keys_reach_the_watcher_through_its_environment_not_its_command_line(
    loaded_module,
):
    settings = {"api_key": "dispatcharr-secret", "gluetun_api_key": "gluetun-secret"}
    arguments = loaded_module.Plugin()._arguments(settings)
    assert "dispatcharr-secret" not in arguments
    assert "gluetun-secret" not in arguments
    assert arguments[arguments.index("--gluetun-url") + 1] == "http://127.0.0.1:8000"


def test_the_dispatcharr_url_setting_starts_at_the_standard_port(loaded_module, manifest):
    field = next(field for field in manifest["fields"] if field["id"] == "api_url")
    assert field["type"] == "string"
    assert field["default"] == loaded_module.DEFAULT_API_URL == "http://127.0.0.1:9191"


@pytest.mark.parametrize(
    ("settings", "url"),
    [
        ({}, "http://127.0.0.1:9191"),
        ({"api_url": None}, "http://127.0.0.1:9191"),
        ({"api_url": "  "}, "http://127.0.0.1:9191"),
        ({"api_url": " http://127.0.0.1:9292 "}, "http://127.0.0.1:9292"),
    ],
)
def test_the_watcher_gets_the_dispatcharr_url_of_the_settings(loaded_module, settings, url):
    arguments = loaded_module.Plugin()._arguments(settings)
    assert arguments[arguments.index("--api-url") + 1] == url


@pytest.mark.parametrize("setting", OPT_IN_FLAGS)
def test_an_opt_in_setting_is_a_boolean_that_starts_off(manifest, setting):
    field = next(field for field in manifest["fields"] if field["id"] == setting)
    assert field["type"] == "boolean"
    assert field["default"] is False


@pytest.mark.parametrize("setting", OPT_IN_FLAGS)
@pytest.mark.parametrize("value", [None, False, "", "false", "0", "off"])
def test_the_watcher_gets_no_opt_in_flag_unless_asked(loaded_module, setting, value):
    arguments = loaded_module.Plugin()._arguments({setting: value})
    assert OPT_IN_FLAGS[setting] not in arguments


@pytest.mark.parametrize("setting", OPT_IN_FLAGS)
@pytest.mark.parametrize("value", [True, "true", "True", "1", "on"])
def test_the_watcher_gets_an_opt_in_flag_when_asked(loaded_module, setting, value):
    arguments = loaded_module.Plugin()._arguments({setting: value})
    assert arguments.count(OPT_IN_FLAGS[setting]) == 1


def _ask(loaded_module, monkeypatch, statuses: dict[str, int], every_account: bool) -> dict:
    accounts = [types.SimpleNamespace(name=name) for name in statuses]
    provider = sys.modules[f"{PACKAGE_NAME}.gluetun_rotate.provider"]

    class Accounts:
        def __init__(self, *_a: object) -> None:
            pass

        def accounts(self) -> list:
            return accounts

    def answer(account, **_k):
        return provider.Probe(account=account.name, status=statuses[account.name])

    monkeypatch.setattr(loaded_module, "Dispatcharr", Accounts)
    monkeypatch.setattr(loaded_module, "probe", answer)
    settings = {"api_key": "k", "every_account": every_account}
    return loaded_module.Plugin().run("test", {}, {"settings": settings})


@pytest.mark.parametrize(
    ("statuses", "every_account", "refused", "verdict"),
    [
        ({"A": 520, "B": 200}, False, True, "The provider refuses this address."),
        ({"A": 520, "B": 200}, True, False, "Only some accounts refuse this address"),
        ({"A": 520, "B": 521}, True, True, "The provider refuses this address."),
        ({"A": 520}, True, True, "The provider refuses this address."),
        ({"A": 200, "B": 200}, True, False, "The provider accepts this address."),
    ],
)
def test_ask_gives_the_verdict_the_watcher_would(
    loaded_module, isolated_runtime, monkeypatch, statuses, every_account, refused, verdict
):
    result = _ask(loaded_module, monkeypatch, statuses, every_account)
    assert result["status"] == "ok"
    assert result["refused"] is refused
    assert result["message"].startswith(verdict)


def test_ask_reads_the_accounts_from_the_dispatcharr_url_of_the_settings(
    loaded_module, isolated_runtime, monkeypatch
):
    asked: list[str] = []

    class Accounts:
        def __init__(self, url: str, _key: str) -> None:
            asked.append(url)

        def accounts(self) -> list:
            return []

    monkeypatch.setattr(loaded_module, "Dispatcharr", Accounts)
    settings = {"api_key": "k", "api_url": "http://127.0.0.1:9292"}
    loaded_module.Plugin().run("test", {}, {"settings": settings})
    assert asked == ["http://127.0.0.1:9292"]


VALID_SETTINGS = {"api_key": "k", "gluetun_api_key": "g"}


@pytest.fixture
def replacing(loaded_module, isolated_runtime, monkeypatch):
    started: list[bool] = []
    monkeypatch.setattr(loaded_module.process, "is_running", lambda *_a: True)
    monkeypatch.setattr(loaded_module.Plugin, "_start", lambda self, *_a: started.append(True))

    def remember(values: dict) -> None:
        loaded_module.state_module.save(isolated_runtime / "state.json", values)

    return remember, started


def _supervise(plugin, settings: dict, stopped: bool = False) -> str:
    event = threading.Event()
    if stopped:
        event.set()
    return plugin._keep_running(event, lambda: settings)


@pytest.mark.parametrize(
    ("recorded", "replaced"),
    [
        ({}, True),
        ({"version": "0.1.0", "version_token": "t"}, True),
        ({"version": "current", "version_token": "another"}, True),
        ({"version": "current", "version_token": "t"}, False),
        ({"version": "99.0.0", "version_token": "t"}, False),
    ],
)
def test_the_supervisor_replaces_a_watcher_started_by_an_older_version(
    loaded_module, replacing, recorded, replaced
):
    remember, started = replacing
    if recorded.get("version") == "current":
        recorded = {**recorded, "version": loaded_module.PLUGIN_VERSION}
    remember({"applied": True, "pid": 7, "token": "t", **recorded})
    _supervise(loaded_module.Plugin(), VALID_SETTINGS)
    assert started == ([True] if replaced else [])


def test_an_older_watcher_stays_when_a_key_is_missing(loaded_module, replacing):
    remember, started = replacing
    remember({"applied": True, "pid": 7, "token": "t"})
    assert "Gluetun" in _supervise(loaded_module.Plugin(), {"api_key": "k"})
    assert started == []


@pytest.fixture
def starting(loaded_module, isolated_runtime, monkeypatch):
    started: list[dict] = []
    monkeypatch.setattr(loaded_module.process, "is_running", lambda *_a: False)
    monkeypatch.setattr(
        loaded_module.Plugin, "_start", lambda self, settings: started.append(settings)
    )

    def applied() -> None:
        loaded_module.state_module.save(isolated_runtime / "state.json", {"applied": True})

    return applied, started


def test_the_supervisor_starts_the_watcher_with_the_current_settings(loaded_module, starting):
    applied, started = starting
    applied()
    assert _supervise(loaded_module.Plugin(), VALID_SETTINGS) == ""
    assert started == [VALID_SETTINGS]


def test_the_supervisor_leaves_a_watcher_that_was_never_applied(loaded_module, starting):
    _applied, started = starting
    _supervise(loaded_module.Plugin(), VALID_SETTINGS)
    assert started == []


def test_the_supervisor_does_not_bring_back_a_removed_watcher(loaded_module, starting):
    applied, started = starting
    applied()
    plugin = loaded_module.Plugin()
    plugin.run("remove", {}, {"settings": {}})
    _supervise(plugin, VALID_SETTINGS)
    assert started == []


def test_the_supervisor_starts_nothing_once_it_is_told_to_stop(loaded_module, starting):
    applied, started = starting
    applied()
    _supervise(loaded_module.Plugin(), VALID_SETTINGS, stopped=True)
    assert started == []


def test_the_supervisor_of_an_older_version_leaves_the_start_to_the_newer_one(
    loaded_module, starting, monkeypatch
):
    applied, started = starting
    applied()
    monkeypatch.setattr(loaded_module, "_read_manifest", lambda: {"version": "99.0.0"})
    _supervise(loaded_module.Plugin(), VALID_SETTINGS)
    assert started == []


class _OneRound:
    def __init__(self) -> None:
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return bool(self.waits)

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        return True


def test_a_failing_start_is_written_to_the_journal_and_retried_later(
    loaded_module, isolated_runtime, starting, monkeypatch
):
    applied, _started = starting
    applied()

    def fail(self, settings):
        raise RuntimeError("The watcher exited on startup.")

    monkeypatch.setattr(loaded_module.Plugin, "_start", fail)
    event = _OneRound()
    loaded_module.Plugin()._supervise(event, lambda: VALID_SETTINGS)
    records = loaded_module.Journal(isolated_runtime / "gluetun-rotate.jsonl", 50).read()
    assert records[-1]["event"] == "error"
    assert "exited on startup" in records[-1]["detail"]
    assert event.waits == [loaded_module.SUPERVISE_RETRY_SECONDS]


def test_leadership_starts_one_supervisor_that_reads_the_current_settings(
    loaded_module, starting
):
    applied, started = starting
    applied()
    services: list[tuple] = []
    context = {
        "settings": {},
        "get_settings": lambda: VALID_SETTINGS,
        "start_service": lambda target, name=None: services.append((target, name)),
    }
    loaded_module.Plugin().on_leader_acquired(context)
    assert [name for _target, name in services] == ["watcher"]
    event = _OneRound()
    services[0][0](event)
    assert started == [VALID_SETTINGS]
    assert event.waits == [loaded_module.SUPERVISE_INTERVAL_SECONDS]


def test_a_watcher_another_worker_already_replaced_is_left_alone(
    loaded_module, replacing, monkeypatch
):
    _remember, started = replacing
    older = {"applied": True, "pid": 7, "token": "t"}
    current = {**older, "pid": 8, "token": "u", "version_token": "u"}
    current["version"] = loaded_module.PLUGIN_VERSION
    states = iter([older, current, current])
    monkeypatch.setattr(loaded_module.Plugin, "_state", lambda self: next(states))
    _supervise(loaded_module.Plugin(), VALID_SETTINGS)
    assert started == []


def test_starting_a_watcher_records_the_version_that_started_it(
    loaded_module, isolated_runtime, monkeypatch
):
    monkeypatch.setattr(loaded_module.process, "spawn", lambda *_a, **_k: 4242)
    monkeypatch.setattr(loaded_module.Plugin, "_settled", lambda self, *_a, **_k: True)
    loaded_module.Plugin()._start(VALID_SETTINGS)
    state = loaded_module.state_module.load(isolated_runtime / "state.json")
    assert state["version"] == loaded_module.PLUGIN_VERSION
    assert state["version_token"] == state["token"]


def test_the_supervisor_reaps_on_every_round_and_on_its_way_out(
    loaded_module, isolated_runtime, monkeypatch
):
    reaped: list[bool] = []
    monkeypatch.setattr(loaded_module.process, "reap_spawned", lambda: reaped.append(True))
    monkeypatch.setattr(loaded_module.Plugin, "_keep_running", lambda self, *_a: "")
    rounds = _OneRound()
    loaded_module.Plugin()._supervise(rounds, lambda: {})
    assert reaped == [True, True]
