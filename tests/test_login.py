import json
import threading

import pytest

import df_auth
import df_login
import fake_dreamfort as fd
import outbound


@pytest.fixture
def creds(monkeypatch, tmp_path):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    service = fd.DreamFort()
    server = fd.serve(service)
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(df_auth, "CHAT_API_URL", url)
    monkeypatch.setattr(df_auth, "KEY_FILE", tmp_path / "key")
    monkeypatch.setattr(df_auth, "SESSION_FILE", tmp_path / "session.json")
    monkeypatch.setattr(df_auth, "BRIDGE_KEY_FILE", tmp_path / "bridge.key")
    df_auth._cached.clear()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield service
    server.shutdown()
    server.server_close()


def test_api_key_login_validates_saves_and_logs_out(creds):
    assert df_login.main(["--status"]) == 1
    df_login.api_key_login(fd.API_KEY)
    assert df_auth.mode() == "api_key"
    assert df_auth.api_key() == fd.API_KEY
    if __import__("os").name != "nt":
        assert oct(df_auth.KEY_FILE.stat().st_mode & 0o777) == "0o600"
    assert df_login.main(["--status"]) == 0
    assert df_login.main(["--logout"]) == 0
    assert df_auth.mode() is None


def test_piped_key_cli_login_and_rejects_bad_prefix(creds, monkeypatch):
    import io, sys
    monkeypatch.setattr(sys, "stdin", type("FakeIn", (), {"buffer": io.BytesIO(b"df_sk_good0000\n")})())
    assert df_login.main(["--with-api-key"]) == 0
    assert df_auth.api_key() == fd.API_KEY
    with pytest.raises(df_auth.AuthError):
        df_login.api_key_login("sk-not-dreamfort")


def test_no_credits_key_still_saves_with_warning(creds):
    df_login.api_key_login(fd.NO_CREDITS_KEY)
    assert df_auth.api_key() == fd.NO_CREDITS_KEY


def test_save_account_validates_bundle(creds):
    with pytest.raises(df_auth.AuthError):
        df_auth.save_account({"type": "something-else", "access_token": "x"})
    with pytest.raises(df_auth.AuthError):
        df_auth.save_account({"type": df_auth.BUNDLE_TYPE, "access_token": "x"})
    assert df_auth.mode() is None


def test_browser_loopback_accepts_only_first_party_origin(creds):
    import http.client
    received = []
    server = df_login._loopback(received)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for origin, expected in (("https://evil.example", 403), (df_login.APP_URL, 200)):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            conn.request("POST", "/", body=json.dumps({"hello": 1}), headers={"Origin": origin, "Content-Type": "application/json"})
            resp = conn.getresponse()
            assert resp.status == expected
            resp.read()
            conn.close()
        assert len(received) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_doctor_passes_with_fake_login_bridge_and_enclaves(creds, tmp_path, monkeypatch):
    import enclaves, launch, doctor, spend
    h = tmp_path / "dhome"
    (h / "privacy").mkdir(parents=True)
    monkeypatch.setenv("DFCODE_HOME", str(h))
    monkeypatch.setenv("DFCODE_CHAT_API_URL", df_auth.CHAT_API_URL)
    monkeypatch.setenv("DFCODE_REGISTRY_RPC_URL", df_auth.CHAT_API_URL)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(enclaves, "REGISTRY", df_auth.CHAT_API_URL)
    monkeypatch.setattr(launch, "HOME", h)
    monkeypatch.setattr(launch, "STATE", h / "privacy")
    monkeypatch.setattr(launch, "PORT_FILE", h / "privacy" / "bridge.port")
    monkeypatch.setattr(launch, "LOCK_DIR", h / "privacy" / "bridge.lock")
    monkeypatch.setattr(df_auth, "KEY_FILE", h / "privacy" / "dreamfort_api_key")
    monkeypatch.setattr(df_auth, "BRIDGE_KEY_FILE", h / "privacy" / "bridge.key")
    monkeypatch.setattr(df_auth, "SESSION_FILE", h / "privacy" / "session.json")
    for mod in (spend,):
        monkeypatch.setattr(mod, "LEDGER", h / "privacy" / "spend.jsonl")
        monkeypatch.setattr(mod, "BUDGET_FILE", h / "privacy" / "budget")
        monkeypatch.setattr(mod, "DIR", h / "privacy")
        monkeypatch.setattr(mod, "_entries", None)
    df_auth._cached.clear()
    fake_bin = h / "bin" / "opencode"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\necho 'opencode v2.6.7'\n")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(launch, "BIN_DIR", h / "bin")
    monkeypatch.setenv("DFCODE_OPENCODE_BIN", str(fake_bin))
    monkeypatch.setattr(doctor, "engine", lambda: (True, "opencode v2.6.7", None))
    df_auth.save_api_key(fd.API_KEY)
    try:
        assert doctor.main() == 0
    finally:
        launch.stop_bridge()
