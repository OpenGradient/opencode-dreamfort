#!/usr/bin/env python3
"""dfcode: opencode preconfigured for private inference on DreamFort.

Starts (or reuses) our local OHTTP bridge on 127.0.0.1, logs in to DreamFort if nobody is, writes an isolated
opencode config directory whose provider points at that bridge, and runs the pinned opencode binary. A normal
opencode installation on the same machine is never touched.
"""
import http.client
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

PRIV = Path(__file__).resolve().parent
HOME = Path(os.environ.get("DFCODE_HOME") or Path.home() / ".dfcode").resolve()
STATE = HOME / "privacy"
CONFIG_DIR = HOME / "config"
BIN_DIR = HOME / "bin"
PORT_FILE = STATE / "bridge.port"
LOCK_DIR = STATE / "bridge.lock"
DEFAULT_PORT = 8791
REPO_ARCHIVE = "https://codeload.github.com/OpenGradient/opencode-dreamfort/tar.gz/refs/heads/main"

os.environ["DFCODE_HOME"] = str(HOME)

import df_auth  # noqa: E402

HELP = """\
dfcode — opencode on DreamFort private inference (OHTTP-sealed to attested TEE enclaves)

  dfcode                      open the opencode TUI on a DreamFort model
  dfcode run "..."            run one prompt non-interactively (any opencode flag works)
  dfcode login                connect your DreamFort account or a df_sk_ API key
    dfcode login --account      your DreamFort account (plan credits; browser or code login)
    dfcode login --device       account login with a short code typed on the website
    dfcode login --api-key      a DreamFort API key (billed by usage)
    dfcode login --with-api-key read an API key from stdin (for scripts)
  dfcode logout               disconnect this machine
  dfcode status               show login, bridge and binary status (local only)
  dfcode bridge [--v1]        start the private bridge and print a stock OpenCode config path
  dfcode doctor               check binary, bridge, relay, enclaves and credits
  dfcode usage                estimated spend and credits left
  dfcode budget [DOLLARS|off] hourly spend limit (off by default)
  dfcode update               update the pinned opencode binary and the bridge
  dfcode uninstall [--yes]    remove dfcode (your regular opencode is untouched)

Everything else is handed straight to opencode: https://opencode.ai/docs
"""


def say(text):
    print(f"dfcode: {text}", file=sys.stderr, flush=True)


def engine_binary():
    override = os.environ.get("DFCODE_OPENCODE_BIN")
    if override:
        return Path(override)
    return BIN_DIR / ("opencode.exe" if os.name == "nt" else "opencode")


# ── the bridge ────────────────────────────────────────────────────────────────
def saved_port():
    if os.environ.get("DFCODE_BRIDGE_PORT"):
        try:
            return int(os.environ["DFCODE_BRIDGE_PORT"])
        except ValueError:
            pass
    try:
        port = int(PORT_FILE.read_text(encoding="utf-8").strip())
        if 1024 <= port <= 65535:
            return port
    except (OSError, ValueError):
        pass
    return DEFAULT_PORT


def remember_port(port):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        PORT_FILE.write_text(str(port) + "\n", encoding="utf-8")
    except OSError:
        pass


def bridge_up(port):
    nonce = secrets.token_hex(8)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", f"/healthz?{nonce}")
        resp = conn.getresponse()
        return resp.status == 200 and secrets.compare_digest(resp.getheader("X-Dfcode-Proof") or "", df_auth.bridge_proof(nonce))
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def port_taken(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_bridge_process(port):
    python = Path(sys.executable)
    extra = {"start_new_session": True}
    if os.name == "nt":
        candidate = python.with_name("pythonw.exe")
        python = candidate if candidate.exists() else python
        extra = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    env = {**os.environ, "DFCODE_HOME": str(HOME), "DFCODE_BRIDGE_PORT": str(port)}
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "bridge.log", "ab") as out:
        subprocess.Popen([str(python), "-Es", str(PRIV / "bridge.py")], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, cwd=str(HOME), env=env, **extra)


class _Lock:
    def __enter__(self):
        STATE.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 15
        while True:
            try:
                self.dir = LOCK_DIR
                os.mkdir(LOCK_DIR)
                (LOCK_DIR / "pid").write_text(str(os.getpid()))
                return self
            except FileExistsError:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"timed out waiting for {LOCK_DIR}")
                time.sleep(0.15)

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)


def ensure_bridge():
    """Start our bridge if it isn't already answering, and return the port it listens on."""
    preferred = saved_port()
    if bridge_up(preferred):
        return preferred
    with _Lock():
        if bridge_up(preferred):
            return preferred
        port = preferred
        if port_taken(port):
            if os.environ.get("DFCODE_BRIDGE_PORT"):
                return None
            port = free_port()
        remember_port(port)
        _start_bridge_process(port)
        for _ in range(50):
            time.sleep(0.2)
            if bridge_up(port):
                return port
        return None


def bridge_problem(port):
    if port and port_taken(port) and not bridge_up(port):
        return f"port {port} is in use by another program and our bridge couldn't start on it. Set DFCODE_BRIDGE_PORT to a free port."
    return f"the bridge didn't start; its log is {STATE / 'bridge.log'}"


def _own_bridge_pid(port):
    if not bridge_up(port):
        return None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/healthz")
        resp = conn.getresponse()
        pid = resp.getheader("X-Dfcode-Pid")
        return int(pid) if resp.status == 200 and pid and pid.isdigit() else None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def stop_bridge():
    """Stop a running bridge, and only one that proves it holds our bridge key."""
    ports = {saved_port(), DEFAULT_PORT}
    for port in sorted(ports):
        pid = _own_bridge_pid(port)
        if pid is None:
            continue
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15)
            else:
                os.kill(pid, signal.SIGTERM)
        except (OSError, subprocess.SubprocessError):
            pass
    for _ in range(20):
        if not any(bridge_up(p) for p in ports):
            break
        time.sleep(0.2)


# ── configuration and environment ─────────────────────────────────────────────
def write_config(port):
    """Generate ~/.dfcode/config/opencode.json from our template, preserving user edits to an existing one."""
    template_path = PRIV / "opencode.template.json"
    if not template_path.exists():
        template_path = PRIV.parent / "opencode.json"
    text = template_path.read_text(encoding="utf-8")
    text = text.replace("__BRIDGE_PORT__", str(port)).replace("__BRIDGE_TOKEN__", df_auth.bridge_token())
    base = json.loads(text)
    path = CONFIG_DIR / "opencode.json"
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    merged = base
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            merged = {**base, **existing, "providers": {**base["providers"], **existing.get("providers", {})}}
            providers = merged["providers"]
            providers["dreamfort"] = {**base["providers"]["dreamfort"], **providers.get("dreamfort", {})}
            settings = {**base["providers"]["dreamfort"]["settings"],
                        **providers["dreamfort"].get("settings", {})}
            providers["dreamfort"]["settings"] = settings
            providers["dreamfort"]["models"] = {
                **base["providers"]["dreamfort"]["models"], **providers["dreamfort"].get("models", {})}
            providers["dreamfort"]["package"] = base["providers"]["dreamfort"]["package"]
    except (OSError, ValueError):
        pass
    merged["providers"]["dreamfort"]["settings"]["baseURL"] = f"http://127.0.0.1:{port}/v1"
    merged["providers"]["dreamfort"]["settings"]["apiKey"] = df_auth.bridge_token()
    out = json.dumps(merged, indent=2) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != out:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(out, encoding="utf-8")
        os.replace(tmp, path)
    return path


def bridge_config(port, v1=False):
    template = PRIV / "opencode.template.json"
    if not template.exists():
        template = PRIV.parent / "opencode.json"
    provider = json.loads(template.read_text(encoding="utf-8"))["providers"]["dreamfort"]
    settings = provider["settings"]
    settings["baseURL"] = "{file:" + (CONFIG_DIR / "bridge-url").as_posix() + "}"
    settings["apiKey"] = "{file:" + (CONFIG_DIR / "bridge-token").as_posix() + "}"
    if v1:
        provider["npm"] = "@ai-sdk/openai-compatible"
        provider.pop("package")
        provider["options"] = {
            "baseURL": settings["baseURL"],
            "apiKey": settings["apiKey"],
            "timeout": settings["headerTimeout"],
        }
        provider.pop("settings")
        for model in provider["models"].values():
            model["tool_call"] = model.pop("capabilities")["tools"]
    key = "provider" if v1 else "providers"
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = CONFIG_DIR / ("bridge-v1.json" if v1 else "bridge-v2.json")
    with _Lock():
        df_auth._write_private(CONFIG_DIR / "bridge-token", df_auth.bridge_token())
        df_auth._write_private(CONFIG_DIR / "bridge-url", f"http://127.0.0.1:{port}/v1")
        df_auth._write_private(path, json.dumps({key: {"dreamfort-private": provider}}, indent=2) + "\n")
    return path


def engine_env():
    """Environment for opencode: isolated config, sessions, cache and state; proxies set so localhost bypasses them."""
    env = dict(os.environ)
    env["OPENCODE_CONFIG_DIR"] = str(CONFIG_DIR)
    env["DFCODE_HOME"] = str(HOME)
    for name, sub in (("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state"), ("XDG_CACHE_HOME", "cache")):
        path = HOME / "xdg" / sub
        path.mkdir(parents=True, exist_ok=True)
        env[name] = str(path)
    try:
        import outbound
        found = urllib.request.getproxies()
        for scheme in ("http", "https", "all"):
            if found.get(scheme):
                env[f"{scheme.upper()}_PROXY"] = env[f"{scheme.lower()}_proxy"] = found[scheme]
        no = [h.strip() for h in (found.get("no") or "").split(",") if h.strip()]
        for host in ("127.0.0.1", "localhost"):
            if host not in no:
                no.append(host)
        env["NO_PROXY"] = env["no_proxy"] = ",".join(no)
    except Exception:
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    return env


NON_TUI_SUBCOMMANDS = {
    "upgrade", "update", "uninstall", "acp", "api", "auth", "mcp", "models", "stats",
    "mini", "run", "service", "reload", "machine", "pair", "serve", "session", "debug", "plugin",
}


def engine_args(args):
    """Run the TUI with a private server so it never hangs on the shared background service port."""
    if "--standalone" in args or (args and args[0] in NON_TUI_SUBCOMMANDS):
        return list(args)
    return ["--standalone", *args]


def run_engine(args):
    binary = engine_binary()
    if not binary.exists():
        say(f"the opencode binary isn't installed at {binary}. Put it back with: dfcode update")
        return 1
    env = engine_env()
    command = [str(binary), *args]
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name != "nt":
        os.execve(command[0], command, env)
    return subprocess.call(command, env=env)


# ── update and uninstall ──────────────────────────────────────────────────────
def update(args):
    if args and args[0] in ("-h", "--help"):
        print("usage: dfcode update   (re-runs the official installer from OpenGradient/opencode-dreamfort main)")
        return 0
    bridge_only = (HOME / "bridge-only").is_file()
    if os.name == "nt":
        # Windows locks the running python.exe, so install from a detached PowerShell after we exit.
        script = f"""
$ErrorActionPreference = 'Stop'
Start-Sleep -Seconds 2
$tmp = Join-Path $env:TEMP ('dfcode-update-' + [guid]::NewGuid().ToString('N'))
Invoke-WebRequest -UseBasicParsing '{REPO_ARCHIVE}' -OutFile "$tmp.tar.gz"
tar -xzf "$tmp.tar.gz" -C $env:TEMP
& powershell -ExecutionPolicy Bypass -NoProfile -File "$env:TEMP\\opencode-dreamfort-main\\install.ps1"{' -BridgeOnly' if bridge_only else ''}
Remove-Item -Recurse -Force "$tmp*", "$env:TEMP\\opencode-dreamfort-main" -ErrorAction SilentlyContinue
"""
        with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8") as fh:
            fh.write(script)
            ps1 = fh.name
        subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", ps1], creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        say("updating dfcode in the background — open a new terminal in a minute and run dfcode.")
        return 0
    tmp = tempfile.mkdtemp(prefix="dfcode-update-")
    archive = os.path.join(tmp, "repo.tar.gz")
    say("downloading the latest dfcode…")
    try:
        urllib.request.urlretrieve(REPO_ARCHIVE, archive)
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(tmp, filter="data")
        script = os.path.join(tmp, "opencode-dreamfort-main", "install.sh")
        os.environ["DFCODE_HOME"] = str(HOME)
        os.execvp("bash", ["bash", script, *(["--bridge-only"] if bridge_only else []), *args])
    except Exception as e:
        say(f"couldn't download the update ({type(e).__name__}: {e}); check your connection and try again")
        return 1


def uninstall(args):
    yes = any(a in ("--yes", "-y") for a in args)
    if not yes and sys.stdin.isatty():
        answer = input("Remove dfcode, its opencode binary, settings and login? Your regular opencode is untouched. [y/N] ").strip().lower()
        yes = answer.startswith("y")
    if not yes:
        say("nothing removed. Re-run with: dfcode uninstall --yes")
        return 1
    stop_bridge()
    user_bin = Path.home() / ".local" / "bin"
    for name in ("dfcode", "dfcode.cmd", "dfcode.ps1"):
        target = user_bin / name
        try:
            target.unlink()
        except OSError:
            pass
    if os.name != "nt":
        for rc in (Path.home() / ".zshrc", Path.home() / ".bashrc", Path.home() / ".bash_profile",
                   Path.home() / ".profile"):
            try:
                lines = rc.read_text(encoding="utf-8").splitlines(keepends=True)
                kept = [l for l in lines if not l.rstrip().endswith("  # dfcode")]
                if len(kept) != len(lines):
                    rc.write_text("".join(kept), encoding="utf-8")
            except OSError:
                pass
        shutil.rmtree(HOME, ignore_errors=True)
        print("dfcode has been removed.")
        return 0
    # Windows: delete from a detached script once this python.exe has exited.
    script = f"""
Start-Sleep -Seconds 2
Remove-Item -Recurse -Force '{HOME}' -ErrorAction SilentlyContinue
Remove-Item -Force '{user_bin}\\dfcode*' -ErrorAction SilentlyContinue
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
$parts = $userPath -split ';' | Where-Object {{ $_ -and ($_ -ne '{user_bin}') }}
[Environment]::SetEnvironmentVariable('Path', ($parts -join ';'), 'User')
"""
    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8") as fh:
        fh.write(script)
        ps1 = fh.name
    subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                      "-File", ps1], creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("dfcode is removing itself and will be gone in a few seconds.")
    return 0


def leave_proxies():
    try:
        import outbound
        outbound.note()
    except Exception:
        pass


def main(argv):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = list(argv)
    command = args[0] if args else ""
    if command == "help":
        print(HELP)
        return 0
    if command == "login":
        import df_login
        return df_login.main(args[1:])
    if command == "logout":
        import df_login
        return df_login.main(["--logout"])
    if command == "status":
        who = df_auth.label() or "not logged in (run: dfcode login)"
        port = saved_port()
        bridge = f"running on 127.0.0.1:{port}" if bridge_up(port) else "not running (starts with dfcode)"
        print(f"Login:   {who}")
        print(f"Bridge:  {bridge}")
        print(f"Binary:  {engine_binary()}")
        print(f"Config:  {CONFIG_DIR / 'opencode.json'}")
        return 0
    if command == "doctor":
        import doctor
        return doctor.main()
    if command == "bridge":
        if args[1:] not in ([], ["--v1"]):
            say("usage: dfcode bridge [--v1]")
            return 2
        if df_auth.mode() is None:
            say("not logged in. Run: dfcode login")
            return 1
        leave_proxies()
        port = ensure_bridge()
        if port is None:
            say(bridge_problem(saved_port()))
            return 1
        print(bridge_config(port, v1="--v1" in args))
        return 0
    if command in ("usage", "budget"):
        import spend
        return spend.main(args)
    if command == "update":
        return update(args[1:])
    if command == "uninstall":
        return uninstall(args[1:])
    if command in ("--version", "-v", "version"):
        return run_engine(args)

    if df_auth.mode() is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            import df_login
            code = df_login.main(["--first-run"])
            if code:
                return code
        else:
            say("not logged in. Run: dfcode login   (or: echo df_sk_... | dfcode login --with-api-key)")
            return 1
    leave_proxies()
    port = ensure_bridge()
    if port is None:
        say(bridge_problem(saved_port()))
        return 1
    write_config(port)
    if sys.stderr.isatty() and not args:
        model = str(json.loads((CONFIG_DIR / "opencode.json").read_text(encoding="utf-8")).get("model", "dreamfort"))
        say(f"{model.split('/')[-1]} · sealed to a TEE · {df_auth.label()}")
    return run_engine(engine_args(args))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
