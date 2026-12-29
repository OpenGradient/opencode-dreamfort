import json
import os
import socket
from pathlib import Path

import jsonschema
import pytest

import df_auth
import launch


@pytest.fixture
def home(monkeypatch, tmp_path):
    fake_user_home = tmp_path / "user-home"
    fake_user_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_user_home))
    h = tmp_path / "dfhome"
    (h / "privacy").mkdir(parents=True)
    root = Path(launch.__file__).resolve().parent.parent
    (h / "privacy" / "opencode.template.json").write_text((root / "opencode.json").read_text())
    monkeypatch.setattr(launch, "HOME", h)
    monkeypatch.setattr(launch, "STATE", h / "privacy")
    monkeypatch.setattr(launch, "CONFIG_DIR", h / "config")
    monkeypatch.setattr(launch, "BIN_DIR", h / "bin")
    monkeypatch.setattr(launch, "PORT_FILE", h / "privacy" / "bridge.port")
    monkeypatch.setattr(launch, "LOCK_DIR", h / "privacy" / "bridge.lock")
    monkeypatch.setattr(df_auth, "BRIDGE_KEY_FILE", h / "privacy" / "bridge.key")
    df_auth._cached.clear()
    return h


def test_write_config_sets_bridge_route_and_keeps_user_edits(home):
    path = launch.write_config(8791)
    cfg = json.loads(path.read_text())
    assert cfg["model"] == "dreamfort/deepseek-v4-pro"
    assert cfg["providers"]["dreamfort"]["settings"]["baseURL"] == "http://127.0.0.1:8791/v1"
    assert cfg["providers"]["dreamfort"]["settings"]["apiKey"] == df_auth.bridge_token()

    # Simulate a user editing model choice, theme and model display name.
    cfg["model"] = "dreamfort/abliterated-model-large-v2"
    cfg["providers"]["dreamfort"]["models"]["deepseek-v4-pro"]["name"] = "My Custom Name"
    path.write_text(json.dumps(cfg, indent=2))

    path2 = launch.write_config(8900)
    merged = json.loads(path2.read_text())
    assert merged["model"] == "dreamfort/abliterated-model-large-v2"
    assert merged["providers"]["dreamfort"]["models"]["deepseek-v4-pro"]["name"] == "My Custom Name"
    assert merged["providers"]["dreamfort"]["settings"]["baseURL"] == "http://127.0.0.1:8900/v1"
    assert merged["providers"]["dreamfort"]["settings"]["apiKey"] == df_auth.bridge_token()

    schema = json.loads((Path(__file__).parent / "fixtures/opencode-config-schema.json").read_text())
    jsonschema.validate(instance=merged, schema=schema)


def test_saved_port_prefers_env_and_file(home, monkeypatch):
    monkeypatch.delenv("DFCODE_BRIDGE_PORT", raising=False)
    assert launch.saved_port() == 8791
    launch.remember_port(9101)
    assert launch.saved_port() == 9101
    monkeypatch.setenv("DFCODE_BRIDGE_PORT", "9202")
    assert launch.saved_port() == 9202


def test_bridge_up_false_for_other_bridge_or_missing(home, monkeypatch):
    df_auth.bridge_token()  # ensure bridge.key exists
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        assert launch.port_taken(port) is True
        assert launch.bridge_up(port) is False
    finally:
        s.close()


def test_engine_env_isolated_from_stock_opencode(home, monkeypatch):
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    env = launch.engine_env()
    assert env["OPENCODE_CONFIG_DIR"] == str(home / "config")
    assert env["XDG_DATA_HOME"].startswith(str(home))
    assert "127.0.0.1" in env["NO_PROXY"] and "localhost" in env["NO_PROXY"]


def test_engine_args_uses_standalone_only_for_tui():
    assert launch.engine_args([]) == ["--standalone"]
    assert launch.engine_args(["-c"]) == ["--standalone", "-c"]
    assert launch.engine_args(["--standalone"]) == ["--standalone"]
    assert launch.engine_args(["run", "hi"]) == ["run", "hi"]
    assert launch.engine_args(["serve", "--service"]) == ["serve", "--service"]


def test_uninstall_yes_removes_home_but_not_regular_opencode(home, monkeypatch):
    fake_regular = home.parent / "regular-opencode"
    fake_regular.mkdir()
    (fake_regular / "opencode.json").write_text("{}")
    monkeypatch.setattr(launch, "stop_bridge", lambda: None)
    if os.name == "nt":
        spawned = []
        monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: spawned.append(a))
        assert launch.main(["uninstall", "--yes"]) == 0
        assert spawned and fake_regular.exists() and home.exists()
    else:
        assert launch.main(["uninstall", "--yes"]) == 0
        assert not home.exists() and fake_regular.exists()
