#!/usr/bin/env python3
"""dfcode's local bridge to DreamFort's enclaves: the hosted-inference path.

opencode talks plain OpenAI HTTP to us over localhost. We settle limits and seal each request to an attested
enclave with opengradient-ohttp (TEE registry, OHTTP/HPKE encryption, relay, and enclave signature checks):

    opencode  --plaintext, localhost-->  bridge (127.0.0.1:8791)  --ciphertext-->  relay  -->  TEE enclave

The relay sees your login and IP but only ciphertext; the enclave sees the prompt but not who you are. Only a
verified reply is handed back to opencode. Login (`dfcode login`) is a DreamFort account or API key (df_auth.py).
"""

import hashlib
import hmac
import json
import os
import random
import re
import select
import socket
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler

import httpx
from opengradient_ohttp import OHTTPTransport, TeeVerificationError

import df_auth
import outbound
import spend
import enclaves
from enclaves import Enclaves, RegistryError
from df_auth import AuthError
from localhttp import LocalServer

# The enclave signs a fixed set of request fields; the client warns about each other one it leaves out.
warnings.filterwarnings("ignore", message="opengradient-ohttp: ")

PORT = int(os.environ.get("DFCODE_BRIDGE_PORT") or 8791)
LISTEN = ("127.0.0.1", PORT)
STATE = os.path.join(os.environ.get("DFCODE_HOME") or os.path.expanduser("~/.dfcode"), "privacy")
LOG = os.path.join(STATE, "bridge.log")

# Tool-capable open-weight models on DreamFort's gateway, verified for agentic tool use.
# Both the picker catalog and the bridge's allow-list come from this one list.
_CATALOG_MODELS = [
    ("deepseek-v4-pro", "DeepSeek V4 Pro: strongest open reasoning + coding, 1M context (default)"),
    ("deepseek-v4.1-flash-abliterated", "DeepSeek V4.1 Flash Abliterated: fast, low-cost, refusals removed, 1M context"),
    ("abliterated-model-large-v2", "Abliterated Large v2: unrestricted open model, 1M context"),
]
_CATALOG_IDS = {mid for mid, _ in _CATALOG_MODELS}
# Gateway model ids with their provider prefix stripped (what opencode may send).
def _gateway_model(model):
    if isinstance(model, str) and "/" in model:
        return model.split("/", 1)[1]
    return model


_ALLOWED_GATEWAY_MODELS = frozenset(_gateway_model(mid) for mid, _ in _CATALOG_MODELS)

MODELS_DEV_BYTES = b"{\"version\":1,\"providers\":{}}"

CATALOG_BYTES = json.dumps(
    {
        "version": 1,
        "providers": {
            "dreamfort": {
                "metadata": {"display_name": "DreamFort (TEE, OHTTP-private)"},
                "models": [{"id": mid, "description": desc} for mid, desc in _CATALOG_MODELS],
            }
        },
    }
).encode()


def log(m):
    try:
        with open(LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + m + "\n")
    except Exception:
        pass


# ── Limits ────────────────────────────────────────────────────────────────────
# The gateway caps a reply at 4096 tokens unless the request says otherwise, and that includes the
# model's hidden reasoning: left alone, a long answer comes back cut off or empty, marked "stop", and
# billed. So every request says how much room it has, and how hard to think.
MAX_TOKENS = 32768
_EFFORTS = {"none", "low", "medium", "high"}
_EFFORT_ALIASES = {"minimal": "low", "xhigh": "high", "max": "high"}


def _apply_limits(obj):
    asked = obj.get("max_tokens") or obj.get("max_completion_tokens")
    obj.pop("max_completion_tokens", None)
    obj["max_tokens"] = min(asked, MAX_TOKENS) if isinstance(asked, int) and asked > 0 else MAX_TOKENS
    raw_effort = obj.get("reasoning_effort")
    if raw_effort is not None:
        effort = _EFFORT_ALIASES.get(str(raw_effort).lower(), str(raw_effort).lower())
        if effort in _EFFORTS:
            obj["reasoning_effort"] = effort
        else:
            obj.pop("reasoning_effort", None)
    return obj


# ── Upstream: the enclave, through DreamFort's relay ──────────────────────────
# The relay bills every request the enclave accepts, in full, even if we hang up on it. So a request is
# retried only while it has not been accepted, and a reply that comes back unusable is reported as that
# instead of being quietly paid for again.
UPSTREAM = "https://ohttp.invalid/v1/chat/completions"   # routed by the transport; never contacted
# Hidden reasoning is silent, sometimes for minutes: giving up on it only means paying twice. The relay itself gives
# up on an enclave after four, so five of silence is a connection that died (a laptop that slept, say).
TIMEOUT = httpx.Timeout(300.0, connect=15.0, pool=60.0)
_RETRY_STATUS = frozenset({500, 502, 503})
_NEVER_ARRIVED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.WriteError, httpx.WriteTimeout, httpx.ProxyError)
_MAX_TRIES = 3
_BUSY_WAITS = (5, 10, 20, 30)   # seconds: the relay takes 40 requests a minute, which a quick agent can reach
_BREAK_WINDOW = 300.0
# The relay drops a reply when the enclave sends nothing for 210 seconds, and the enclave sends nothing while the
# model thinks. A reply lost after this long was too big, not unlucky, and the same request would only lose it again.
_SLOW = 200.0
_SMALLER = ("Do the same work in smaller steps: split long content across several calls (one file, scene or section "
            "per call), each under about 8,000 tokens, and keep your reasoning short.]")

_lock = threading.Lock()
_clients = {}
_broke = {}   # request -> when it last came back unusable


class Unusable(Exception):
    """A reply that was generated, and billed, but can't be used."""


class TooBig(Exception):
    """A reply that was billed and cut off because it ran too long. The model is told, and asked once more."""

    def __init__(self, what, note, said=None):
        super().__init__(what)
        self.note, self.said = note, said


class HungUp(Exception):
    """Whoever asked has gone (Ctrl-C, say)."""


class Refused(Exception):
    """The relay or the enclave said no before generating anything."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Relay(httpx.BaseTransport):
    """The way to the relay. What isn't sealed didn't come from it: some networks answer for everyone, with a login page."""

    def __init__(self, inner):
        self.inner = inner

    def handle_request(self, request):
        resp = self.inner.handle_request(request)
        kind = resp.headers.get("content-type", "")
        if resp.status_code < 400 and (resp.status_code != 200 or kind.startswith(("text/", "application/json"))):
            resp.close()
            return httpx.Response(502, json={"detail": "something on this network answers instead of DreamFort (a login page, perhaps)"})
        return resp

    def close(self):
        self.inner.close()


def _upstream(refused=None):
    """(client, headers) for the login in use. Raises AuthError when nobody is logged in."""
    relay, token = df_auth.credentials(refused)
    key = (relay, outbound.proxy(relay))   # a laptop changes networks
    with _lock:
        if key not in _clients:
            transport = OHTTPTransport(relay_url=relay, verify_before_release=True, timeout=TIMEOUT, transport=Relay(outbound.transport(relay)))
            transport._resolver = Enclaves(outbound.transport(enclaves.REGISTRY, public_only=True), log)
            _clients[key] = httpx.Client(transport=transport, timeout=TIMEOUT)
        return _clients[key], {"Authorization": f"Bearer {token}"}


def _backoff(attempt):
    time.sleep(min(4.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.3))


def _wait(seconds):
    time.sleep(seconds)


def _open(obj, gone):
    """Start one generation and return its open stream. Retries only what the enclave never accepted."""
    tries, waits, refused = 0, list(_BUSY_WAITS), None
    while True:
        client, headers = _upstream(refused)
        if gone():
            raise HungUp
        try:
            resp = client.send(client.build_request("POST", UPSTREAM, json=obj, headers=headers), stream=True)
        except _NEVER_ARRIVED as e:
            tries += 1
            if tries == _MAX_TRIES:
                why = f"your proxy said: {e}" if isinstance(e, httpx.ProxyError) else type(e).__name__
                raise Refused(502, f"couldn't reach DreamFort ({why}); check your connection and try again") from e
            log(f"relay unreachable (try {tries}): {e}; retrying")
            _backoff(tries - 1)
            continue
        if resp.status_code < 400:
            return resp
        try:
            raw = resp.read()
        finally:
            resp.close()
        message = _decode_error(raw, resp.status_code)
        if resp.status_code == 504 and b'"tee_' not in raw:   # a load balancer, giving up on a request that goes on running
            raise httpx.ReadTimeout(message)
        token = headers["Authorization"].removeprefix("Bearer ")
        if resp.status_code == 401 and refused is None and not df_auth.api_key():
            refused = token   # renew it, once
            continue
        if resp.status_code == 429 and waits:
            log(f"too many requests this minute; waiting {waits[0]}s")
            _wait(waits.pop(0))
            continue
        if resp.status_code in _RETRY_STATUS:
            tries += 1
            if tries < _MAX_TRIES:
                log(f"relay {resp.status_code} before accepting (try {tries}): {message}; retrying")
                _backoff(tries - 1)
                continue
        if resp.status_code == 401:
            message = "DreamFort didn't accept this login; run `dfcode login` to connect again"
        elif resp.status_code == 402:
            what, where = (("API balance", df_auth.CONSOLE_URL) if df_auth.api_key() else ("account", df_auth.CREDITS_URL))
            message = f"your DreamFort {what} is out of credits; add some at {where}"
        raise Refused(resp.status_code, message)


class Reply:
    """What one generation produced, read off its event stream."""

    def __init__(self, cap):
        self.cap, self.events, self.text, self.calls = cap, [], [], {}
        self.finish, self.usage, self.cost, self.meta = None, {}, None, {}

    def feed(self, event):
        self.events.append(event)
        self.usage = event.get("usage") or self.usage
        cost = (event.get("opengradient") or {}).get("cost_usd")
        if cost:
            self.cost = float(cost)
        for key in ("id", "model", "created", "tee_id", "tee_signature", "tee_request_hash", "tee_output_hash",
                    "tee_timestamp", "opengradient"):
            if event.get(key) is not None:
                self.meta[key] = event[key]
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                self.text.append(delta["content"])
            for part in delta.get("tool_calls") or []:
                call = self.calls.setdefault(part.get("index", 0), {"id": None, "name": "", "arguments": ""})
                call["id"] = part.get("id") or call["id"]
                fn = part.get("function") or {}
                call["name"] = fn.get("name") or call["name"]
                call["arguments"] += fn.get("arguments") or ""
            self.finish = choice.get("finish_reason") or self.finish

    @property
    def tokens_out(self):
        return int(self.usage.get("completion_tokens") or 0)

    @property
    def hit_cap(self):
        return self.tokens_out >= self.cap

    def check(self):
        """Raise Unusable for what must not reach the engine; mark a cut-off answer as cut off."""
        if not self.text and not self.calls:
            why = "spent its whole reply on hidden reasoning and returned nothing" if self.hit_cap else "returned an empty reply"
            raise Unusable(f"the model {why} ({self.tokens_out:,} tokens). It was not retried, so you pay for it once. "
                           "Try `/reasoning low`, a smaller request, or another model with /model.")
        if self.calls and self.hit_cap:
            names = ", ".join(sorted({c["name"] for c in self.calls.values() if c["name"]})) or "tool"
            raise TooBig(f"the reply hit its {self.cap:,}-token limit in the middle of an action, so nothing was run",
                         f"[System: Your last reply reached its {self.cap:,}-token output limit while it was still writing "
                         f"a {names} call, so the call was cut off and not run. Don't send it again as one call. " + _SMALLER,
                         "".join(self.text) or None)
        if self.hit_cap:   # the gateway says "stop" either way; "length" lets the engine ask for the rest
            self.finish = "length"
            for event in self.events:
                for choice in event.get("choices") or []:
                    if choice.get("finish_reason"):
                        choice["finish_reason"] = "length"

    def completion(self):
        message = {"role": "assistant", "content": "".join(self.text) or None}
        if self.calls:
            message["tool_calls"] = [
                {"id": c["id"] or f"call_{i}", "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                for i, c in sorted(self.calls.items())]
        body = {"id": "chatcmpl-dfcode", "created": int(time.time()), **self.meta, "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": self.finish or "stop"}], "usage": self.usage}
        body["opengradient_verification"] = {"verified": True, "tee_id": self.meta.get("tee_id")}
        return body


def _host_failed(error):
    """What the enclave says when the model's host failed it. Nothing is billed: it settles a finished reply."""
    message = str(error.get("message") or error) if isinstance(error, dict) else str(error)
    status = int(next(iter(re.findall(r"Error code: (\d{3})", message)), 502))
    if status not in (400, 404, 413, 422):   # those are about the request (too long, say), which the engine can act on
        status = 502
    return Refused(status, f"the model's host answered: {message[:600]}")


def _generate(obj, gone=lambda: False):
    """One generation, verified and whole. A reply cut off for running too long would be cut off again: the model
    is told what happened and asked once more, for smaller steps. Both attempts are billed, and that's all."""
    try:
        return _generate_once(obj, gone)
    except TooBig as e:
        log(f"{e}; asking once more, for smaller steps")
        said = [{"role": "assistant", "content": e.said}] if e.said else []
        smaller = {**obj, "messages": [*obj["messages"], *said, {"role": "user", "content": e.note}]}
        try:
            return _generate_once(smaller, gone, last=True)
        except TooBig as again:
            raise Unusable(f"{again}, and again when asked for smaller steps; each attempt is billed, so dfcode stopped. "
                           "Ask for the work in smaller pieces (one scene or file at a time).") from again


def _generate_once(obj, gone, last=False):
    """Always streamed from the enclave: its buffered form cuts long replies off at the relay's timeout and quietly
    'repairs' a truncated tool call into valid JSON."""
    why = spend.paused()
    if why:
        raise Refused(422, why)
    asked = hashlib.sha256(json.dumps(obj.get("messages"), sort_keys=True).encode()).digest()   # the engine's retry is the same
    reply, resp, ended, started = Reply(obj["max_tokens"]), None, False, time.monotonic()
    try:
        resp = _open({**obj, "stream": True}, gone)
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                ended = True
                break
            event = json.loads(data)
            if event.get("error"):
                raise _host_failed(event["error"])
            reply.feed(event)
            ended = ended or reply.finish is not None
        if not ended:
            raise httpx.RemoteProtocolError("the reply stopped early")
    except (AuthError, Refused, HungUp):   # never accepted, or never billed
        raise
    except httpx.ProxyError as e:
        raise Refused(502, f"couldn't reach DreamFort: {e}") from e
    except Exception as e:
        # Accepted, so billed, but we never got it (cut off, unverifiable, unreadable). One engine retry is fair;
        # a second break in a row is not.
        tokens_in = len(json.dumps(obj)) // 4
        spend.record(obj.get("model"), tokens_in, 2000, spend.estimate(obj.get("model"), tokens_in, 2000))
        now = time.time()
        for old in [k for k, at in list(_broke.items()) if now - at > _BREAK_WINDOW]:
            _broke.pop(old, None)
        again, _broke[asked] = asked in _broke, now
        took = time.monotonic() - started
        log(f"reply lost after it was accepted ({took:.0f}s): {type(e).__name__}: {e}")
        slow = took >= _SLOW and not isinstance(e, TeeVerificationError)
        message = ("a reply came back without the enclave's signature on it, so it was thrown away" if isinstance(e, TeeVerificationError)
                   else f"the reply took {took / 60:.1f} minutes, and DreamFort's relay dropped it" if slow
                   else f"the connection to the enclave broke before the reply arrived ({type(e).__name__})")
        if slow and not (again or last):
            raise TooBig(message, "[System: Your last reply took more than three minutes to write and was lost on the way, "
                                  "so none of it was run. " + _SMALLER) from e
        if again or last:
            raise Unusable(message + (", twice in a row" if again else ", after the one before it ran too long") +
                           "; each attempt is billed, so dfcode stopped retrying. " +
                           ("Ask for the work in smaller pieces (one scene or file at a time)." if last else "Try again in a moment.")) from e
        raise Refused(502, message) from e
    finally:
        if resp is not None:
            resp.close()
    tokens_in = int(reply.usage.get("prompt_tokens") or 0)
    cost = reply.cost * spend.MARKUP if reply.cost is not None else spend.estimate(obj.get("model"), tokens_in, reply.tokens_out)
    spend.record(obj.get("model"), tokens_in, reply.tokens_out, cost)
    reply.check()
    return reply


def _decode_error(raw: bytes, status) -> str:
    """What an error reply says, in a line for people."""
    try:
        data = json.loads(raw)
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and error.get("code") == "tee_not_active":
            return "the enclave dfcode picked isn't active any more; if this keeps happening, run `dfcode update`"
        message = str((error.get("message") or error) if isinstance(error, dict) else error or data.get("detail") or "")
    except (ValueError, AttributeError):
        message = raw.decode("utf-8", errors="ignore")
    quoted = re.search(r"\(relay: (.*)\)\s*$", message, re.S)   # opengradient-ohttp's own words are about API keys
    message = (quoted.group(1) if quoted else message).strip()
    if not message or message.startswith("<"):   # some proxy's page
        return f"DreamFort isn't answering properly ({status}); try again in a moment"
    return message[:600]


def _check():
    """Can a request get from here to an enclave? Nothing is run or billed: the relay's config document and the registry."""
    found = {}
    try:
        relay, token = df_auth.credentials()
        with httpx.Client(transport=outbound.transport(relay), timeout=20) as client:
            resp = client.get(f"{relay}/config", headers={"Authorization": f"Bearer {token}"})
            found["relay"] = resp.status_code
    except df_auth.Unavailable as e:
        found["unreachable"] = str(e)
    except AuthError as e:
        found["login"] = str(e)
    except httpx.HTTPError as e:
        found["unreachable"] = str(e) if isinstance(e, httpx.ProxyError) else type(e).__name__
    try:
        found["enclaves"] = len(Enclaves(outbound.transport(enclaves.REGISTRY, public_only=True)).listed())
    except (RegistryError, httpx.HTTPError):
        found["enclaves"] = None
    return found


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _mine(self):
        return hmac.compare_digest(self.headers.get("Authorization") or "", f"Bearer {df_auth.bridge_token()}")

    def _gone(self):
        """Nobody is waiting for the answer any more, so nothing should be paid for it."""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True
        except ValueError:   # too many open files for select; carry on
            return False

    # ── tiny helpers ──
    def _send_json(self, status, obj):
        payload = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status, message):
        self._send_json(status, {"error": {"message": message}})

    def do_GET(self):
        path, _, nonce = self.path.partition("?")
        if path == "/healthz":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("X-Dfcode-Pid", str(os.getpid()))   # how the installer finds us to replace us
            if nonce:
                self.send_header("X-Dfcode-Proof", df_auth.bridge_proof(nonce[:64]))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/check":   # for `dfcode doctor`: the way out, as the bridge sees it
            self._send_json(200, _check()) if self._mine() else self._error(403, "not yours")
            return
        static = {"/model-catalog.json": CATALOG_BYTES, "/models-dev.json": MODELS_DEV_BYTES}.get(self.path)
        if static is not None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(static)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(static)
            return
        # Provider-detection probes -- answer LOCALLY so the engine doesn't try to reach a
        # remote provider just to detect the endpoint type (it fires these per turn). Serving
        # them instantly keeps per-turn latency down, and the model list stays consistent with
        # the hosted catalog. Real chat goes through do_POST -> the enclave.
        probe = self.path.rstrip("/")
        if probe in ("/v1/models", "/api/v1/models", "/models"):
            ml = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {"id": mid, "object": "model", "owned_by": mid.split("/", 1)[0]}
                        for mid, _ in _CATALOG_MODELS
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ml)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(ml)
            return
        if probe in ("/api/tags", "/v1/props", "/props", "/version", "/api/version", "/v1/version"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self._error(404, "not found")

    def do_POST(self):
        path = self.path
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n) if n else b""
        if self.headers.get("Origin"):   # a web page: it must not spend your credits behind your back
            self._error(403, "dfcode's bridge doesn't answer web pages")
            return
        if not self._mine():
            self._error(403, "dfcode's bridge only answers the dfcode it belongs to. If that's this one, its settings are out of date: run `dfcode update`")
            return
        if not ("chat/completions" in path or path.endswith("/completions")):
            self._error(404, "dfcode's bridge only serves /v1/chat/completions")
            return
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("not an object")
        except ValueError as e:
            self._error(400, f"invalid JSON body: {e}")
            return

        # The gateway knows models without their provider prefix.
        wants_stream = bool(obj.get("stream", False))
        obj["model"] = _gateway_model(obj.get("model"))

        # Unrestricted-only: refuse to route to a closed/safety-tuned model even if asked.
        if obj.get("model") not in _ALLOWED_GATEWAY_MODELS:
            why = f"'{obj.get('model')}' isn't one of dfcode's coding models"
            self._error(400, f"{why}; dfcode routes to {', '.join(sorted(_ALLOWED_GATEWAY_MODELS))} (pick one with /model)")
            return

        # Apply the per-model uncensor steer (e.g. DeepSeek) and the limits before forwarding.
        obj = _apply_limits(obj)

        log(f"chat/completions model={obj.get('model')} stream={wants_stream} effort={obj.get('reasoning_effort', 'default')} "
            f"max_tokens={obj['max_tokens']}")
        try:
            reply = _generate(obj, self._gone)
        except HungUp:
            log("whoever asked has gone; nothing was sent")
            self.close_connection = True
            return
        except df_auth.Unavailable as e:
            log(f"login not renewed: {e}")
            self._error(503, str(e))
            return
        except AuthError as e:
            log(f"not logged in: {e}")
            self._error(401, str(e))
            return
        except Refused as e:
            log(f"refused ({e.status}): {e}")
            self._error(e.status, str(e))
            return
        except Unusable as e:
            # 422: the engine doesn't retry it, so it's paid for once (it may try the fallback model).
            log(f"unusable reply: {e}")
            self._error(422, str(e))
            return
        except Exception as e:
            log(f"upstream-error {type(e).__name__}: {e}")
            self._error(502, str(e))
            return
        log(f"reply model={obj.get('model')} tokens={reply.usage.get('prompt_tokens')}+{reply.tokens_out} finish={reply.finish}")
        if wants_stream:
            self._send_stream(reply)
        else:
            self._send_json(200, reply.completion())

    def _send_stream(self, reply):
        """Replay the verified reply as SSE."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-OpenGradient-Verified", "true")
        self.end_headers()
        try:
            for event in reply.events:
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except OSError as e:
            log(f"the engine hung up: {e}")


if __name__ == "__main__":
    try:
        if os.path.getsize(LOG) > 5_000_000:
            os.replace(LOG, LOG + ".1")
    except OSError:
        pass
    spend.prune()
    try:
        server = LocalServer(LISTEN, Handler)
    except OSError as e:
        log(f"can't listen on {LISTEN[0]}:{LISTEN[1]}: {e}")
        raise SystemExit(1)
    log(f"bridge up on {LISTEN[0]}:{LISTEN[1]}")
    server.serve_forever()
