import json

def sse_text(body):
    out = []
    for line in body.splitlines():
        if line.startswith("data:") and line[5:].strip() != "[DONE]":
            for c in json.loads(line[5:]).get("choices") or []:
                delta = c.get("delta") or {}
                if delta.get("content"):
                    out.append(delta["content"])
    return "".join(out)

import threading
import time
import urllib.error
from pathlib import Path
import urllib.request

import httpx
import pytest
from http.server import ThreadingHTTPServer

import bridge as sp
import df_auth
import enclaves
import fake_dreamfort as fd
import spend


MODEL = "deepseek-v4-pro"
TOOLS = [
    {"type": "function", "function": {"name": "bash", "description": "run shell", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "read", "description": "read file", "parameters": {
        "type": "object", "properties": {"filePath": {"type": "string"}}}}},
]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    service = fd.DreamFort()
    server = fd.serve(service)
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(df_auth, "CHAT_API_URL", url)
    monkeypatch.setattr(enclaves, "REGISTRY", url)
    for name in ("KEY_FILE", "BRIDGE_KEY_FILE", "SESSION_FILE"):
        monkeypatch.setattr(df_auth, name, tmp_path / Path(name).name)
    df_auth._cached.clear()
    for name in ("DIR", "LEDGER", "BUDGET_FILE"):
        monkeypatch.setattr(spend, name, tmp_path / Path(name).name)
    spend._entries = None
    monkeypatch.setattr(sp, "_clients", {})
    monkeypatch.setattr(sp, "_broke", {})
    monkeypatch.setattr(sp, "_backoff", lambda a: None)
    monkeypatch.setattr(sp, "_wait", lambda s: None)
    monkeypatch.setattr(sp, "LOG", str(tmp_path / "bridge.log"))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    bserver = ThreadingHTTPServer(("127.0.0.1", 0), sp.Handler)
    threading.Thread(target=bserver.serve_forever, daemon=True).start()

    def ask(body=None, headers=None, token=None, origin=None):
        h = {"Content-Type": "application/json",
             "Authorization": f"Bearer {token if token is not None else df_auth.bridge_token()}"}
        if origin:
            h["Origin"] = origin
        h.update(headers or {})
        payload = json.dumps(body or {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{bserver.server_port}/v1/chat/completions",
                                     payload, h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                msg = json.loads(raw)["error"]["message"]
            except Exception:
                msg = raw
            return e.code, dict(e.headers), msg

    ask.service, ask.url, ask.port = service, f"http://127.0.0.1:{server.server_port}", bserver.server_port
    yield ask
    bserver.shutdown()
    bserver.server_close()
    server.shutdown()
    server.server_close()


def test_healthz_proves_bridge_identity(fake):
    with urllib.request.urlopen(f"http://127.0.0.1:{fake.port}/healthz?abc123", timeout=5) as r:
        assert r.status == 200
        assert r.headers["X-Dfcode-Proof"] == df_auth.bridge_proof("abc123")
        int(r.headers["X-Dfcode-Pid"])


def test_refuses_missing_or_wrong_bridge_token(fake):
    assert fake(token="wrong")[0] == 403
    assert fake(token="")[0] == 403
    assert len(fake.service.accepted) == 0


def test_refuses_browser_origin(fake):
    status, _, msg = fake(origin="https://evil.example")
    assert status == 403 and "web pages" in msg


def test_requires_login_before_touching_enclave(fake):
    status, _, msg = fake()
    assert status == 401 and "dfcode login" in msg
    assert fake.service.accepted == []


def test_api_key_chat_streamed_and_unstreamed(fake):
    df_auth.save_api_key(fd.API_KEY)
    body = {"model": MODEL, "stream": True, "messages": [{"role": "user", "content": "[[say Hello from TEE]]"}]}
    status, headers, text = fake(body)
    assert status == 200 and headers.get("X-OpenGradient-Verified") == "true"
    assert text.rstrip().endswith("data: [DONE]") and sse_text(text) == "Hello from TEE"

    status, _, body_text = fake({"model": MODEL, "stream": False,
                                 "messages": [{"role": "user", "content": "[[say Non stream]]"}]})
    data = json.loads(body_text)
    assert status == 200 and data["choices"][0]["message"]["content"] == "Non stream"
    assert data["opengradient_verification"]["verified"] is True
    # The bridge always streams from the enclave (buffered upstream form can cut tool calls).
    assert all(inner["stream"] is True for inner in fake.service.accepted)
    assert all(p == "/api/v1/developer/ohttp" for p in fake.service.relays_used)


def test_models_endpoint_and_catalog(fake):
    with urllib.request.urlopen(f"http://127.0.0.1:{fake.port}/v1/models", timeout=5) as r:
        ids = [m["id"] for m in json.loads(r.read())["data"]]
    assert ids == ["deepseek-v4-pro", "deepseek-v4.1-flash-abliterated", "abliterated-model-large-v2"]


def test_model_mapping_and_allowlist(fake):
    df_auth.save_api_key(fd.API_KEY)
    ok = fake({"model": "nearai/deepseek-v4.1-flash-abliterated", "stream": False,
               "messages": [{"role": "user", "content": "hi"}]})
    assert ok[0] == 200 and fake.service.accepted[-1]["model"] == "deepseek-v4.1-flash-abliterated"

    bad = fake({"model": "claude-sonnet-5", "stream": False,
                "messages": [{"role": "user", "content": "hi"}]})
    assert bad[0] == 400 and "coding models" in bad[2]


def test_limits_defaults_and_reasoning_passthrough(fake):
    df_auth.save_api_key(fd.API_KEY)
    fake({"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": 900})
    sent = fake.service.accepted[-1]
    assert sent["max_tokens"] == 900 and "max_completion_tokens" not in sent
    assert "reasoning_effort" not in sent

    fake({"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "hi"}]})
    assert fake.service.accepted[-1]["max_tokens"] == 32768

    fake({"model": MODEL, "stream": False, "reasoning_effort": "minimal", "messages": [{"role": "user", "content": "hi"}]})
    assert fake.service.accepted[-1]["reasoning_effort"] == "low"

    fake({"model": MODEL, "stream": False, "reasoning_effort": "not-real", "messages": [{"role": "user", "content": "hi"}]})
    assert "reasoning_effort" not in fake.service.accepted[-1]


def test_home_paths_kept_for_coding_tools(fake):
    df_auth.save_api_key(fd.API_KEY)
    home = str(Path.home())
    msg = f"Working in {home}/project/src/app.ts"
    fake({"model": MODEL, "stream": False, "messages": [
        {"role": "system", "content": f"You are in {home}/project"}, {"role": "user", "content": msg}]})
    sys_msg = fake.service.accepted[-1]["messages"][0]["content"]
    assert home in sys_msg


def test_tool_call_roundtrip_stream_and_nonstream(fake):
    df_auth.save_api_key(fd.API_KEY)
    msg = '[[tool bash {"command": "echo hi"}]]'
    status, _, body = fake({"model": MODEL, "stream": False, "tools": TOOLS,
                            "messages": [{"role": "user", "content": msg}]})
    choice = json.loads(body)["choices"][0]
    assert status == 200 and choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["function"]["name"] == "bash" and json.loads(call["function"]["arguments"]) == {"command": "echo hi"}

    # Tool result fed back: enclave answers with text over streamed SSE.
    convo = [
        {"role": "user", "content": msg},
        choice["message"],
        {"role": "tool", "tool_call_id": call["id"], "content": "hi"},
    ]
    status, _, streamed = fake({"model": MODEL, "stream": True, "tools": TOOLS, "messages": convo})
    assert status == 200 and sse_text(streamed) == "tool-finished: hi" and streamed.rstrip().endswith("data: [DONE]")


def test_account_login_uses_account_relay_and_refreshes_expired_token(fake):
    bundle = {"type": "opengradient-cli-auth", "access_token": "expired-old", "refresh_token": "refresh-1",
              "expires_at": int(time.time()) - 10,
              "config": {"supabase_url": fake.url, "supabase_anon_key": "anon"},
              "user": {"email": "dev@example.com"}}
    df_auth.save_account(bundle)
    status, _, _ = fake({"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "hi"}]})
    assert status == 200
    assert fake.service.relays_used[-1] == "/api/v1/chat/ohttp"
    assert fake.service.tokens_seen[-1] == "account-token-2"
    assert "expired-old" not in df_auth.account()["access_token"]


def test_401_renews_account_token_once(fake, monkeypatch):
    # Unexpired on our clock, but the server rejects it once; bridge retries after refreshing.
    bundle = {"type": "opengradient-cli-auth", "access_token": "account-token-2", "refresh_token": "refresh-2",
              "expires_at": int(time.time()) + 3600, "config": {"supabase_url": fake.url, "supabase_anon_key": "anon"}}
    # Give a token that server rejects, and a refresh token that yields "account-token-2".
    bundle["access_token"] = "stale-token"
    df_auth.save_account(bundle)
    calls = []

    def creds(refused=None):
        calls.append(refused)
        if refused is None:
            return fake.url + df_auth.ACCOUNT_RELAY, "stale-token"
        return real_creds(refused)

    real_creds = df_auth.credentials
    monkeypatch.setattr(df_auth, "credentials", creds)
    status, _, _ = fake()
    assert status == 200 and calls == [None, "stale-token"]


def test_billing_and_key_errors_surface_clearly(fake):
    df_auth.save_api_key(fd.NO_CREDITS_KEY)
    status, _, msg = fake()
    assert status == 402 and "out of credits" in msg and df_auth.CONSOLE_URL in msg

    df_auth.save_api_key("df_sk_revoked0000")
    status, _, msg = fake()
    assert status == 401 and "dfcode login" in msg


@pytest.mark.parametrize("kind", ["forged", "unsigned"])
def test_unverified_or_forged_reply_never_reaches_client(fake, kind):
    df_auth.save_api_key(fd.API_KEY)
    status, _, msg = fake({"model": MODEL, "stream": True,
                           "messages": [{"role": "user", "content": f"secret plan [[fail {kind}]]"}]})
    assert status in (502, 422)
    assert "a fake reply" not in msg and "secret plan" not in msg


def test_schema_of_default_template_is_valid_against_official_schema():
    import jsonschema
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    schema = json.loads((root / "tests/fixtures/opencode-config-schema.json").read_text())
    template = json.loads((root / "opencode.json").read_text().replace("__BRIDGE_PORT__", "8791").replace("__BRIDGE_TOKEN__", "t" * 40))
    jsonschema.validate(instance=template, schema=schema)
