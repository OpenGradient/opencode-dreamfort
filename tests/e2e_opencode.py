#!/usr/bin/env python3
"""Real end-to-end test: `dfcode` + real opencode binary + our real OHTTP bridge, backed by a fake DreamFort
TEE enclave (real OHTTP encryption and real RSA reply signatures, zero spend).

Modes:
  DFCODE_TEST_OPENCODE_BIN=/path/to/opencode uv run python tests/e2e_opencode.py
  DFCODE_TEST_INSTALLED_HOME=/path/to/.dfcode /path/to/.dfcode/venv/bin/python tests/e2e_opencode.py
"""
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import fake_dreamfort as fd  # noqa: E402


def main():
    exe_name = "opencode.exe" if os.name == "nt" else "opencode"
    installed = os.environ.get("DFCODE_TEST_INSTALLED_HOME")
    binary = os.environ.get("DFCODE_TEST_OPENCODE_BIN")

    service = fd.DreamFort()
    fake_server = fd.serve(service)
    fake_url = f"http://127.0.0.1:{fake_server.server_port}"
    threading.Thread(target=fake_server.serve_forever, daemon=True).start()

    tmp = Path(tempfile.mkdtemp(prefix="dfcode-e2e-"))
    dhome = None
    try:
        proj = tmp / "project"
        fake_home = tmp / "user-home"
        user_bin = tmp / "user-bin"
        for d in (proj, fake_home, user_bin):
            d.mkdir(parents=True, exist_ok=True)

        if installed:
            dhome = Path(installed)
            priv = dhome / "privacy"
            if binary is None:
                binary = str(dhome / "bin" / exe_name)
        else:
            if not binary:
                binary = str(Path.home() / ".dfcode/bin" / exe_name)
            if not Path(binary).exists():
                print(f"opencode binary not found at {binary}; set DFCODE_TEST_OPENCODE_BIN")
                return 2
            dhome = tmp / "dfcode-home"
            priv = dhome / "privacy"
            priv.mkdir(parents=True)
            for py in (ROOT / "privacy").glob("*.py"):
                shutil.copy2(py, priv / py.name)
            shutil.copy2(ROOT / "opencode.json", priv / "opencode.template.json")
            (dhome / "bin").mkdir(parents=True)
            shutil.copy2(binary, dhome / "bin" / exe_name)
            os.chmod(dhome / "bin" / exe_name, 0o755)

        if os.name == "nt":
            venv_py = str(dhome / "venv" / "Scripts" / "python.exe")
            run_prefix = [venv_py, "-Es", str(priv / "launch.py")]
            login_cmd = run_prefix + ["login", "--with-api-key"]
        else:
            shim_path = user_bin / "dfcode"
            shim_src = (ROOT / "bin/dfcode").read_text()
            shim_path.write_text(shim_src.replace("__DFCODE_HOME__", str(dhome)).replace("__PYTHON__", sys.executable))
            os.chmod(shim_path, 0o755)
            run_prefix = [str(shim_path)]
            login_cmd = [str(shim_path), "login", "--with-api-key"]

        base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "DFCODE_HOME": str(dhome),
            "DFCODE_BIN_DIR": str(user_bin),
            "DFCODE_CHAT_API_URL": fake_url,
            "DFCODE_REGISTRY_RPC_URL": fake_url,
            "DFCODE_NO_OPEN": "1",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "TERM": "dumb",
            "CI": "1",
        }
        for key in ("SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC"):
            if key in os.environ:
                base_env[key] = os.environ[key]

        # 1. Non-interactive piped login through the real launcher.
        r = subprocess.run(login_cmd, input=b"df_sk_good0000\n", capture_output=True, env=base_env, timeout=60)
        assert r.returncode == 0, f"login failed: {r.stdout.decode()}\n{r.stderr.decode()}"
        print("[e2e] piped API-key login ok", flush=True)

        # 2. Non-chat flags pass through without starting a bridge.
        r = subprocess.run(run_prefix + ["--version"], capture_output=True, env=base_env, timeout=30)
        assert r.returncode == 0 and b"2." in r.stdout, r.stdout
        print("[e2e] --version:", r.stdout.decode().strip(), flush=True)

        # 3. Real inference: opencode -> bridge -> real OHTTP -> fake enclave (default model).
        r = subprocess.run(run_prefix + ["run", "[[say DFCODE_E2E_OK]]", "--format", "json"],
                           capture_output=True, cwd=proj, env=base_env, timeout=180)
        out = r.stdout.decode(errors="replace")
        assert r.returncode == 0, f"run failed ({r.returncode}):\n{out}\n{r.stderr.decode(errors='replace')}"
        assert "DFCODE_E2E_OK" in out, f"expected model text in output:\n{out}"
        assert service.accepted and all(i["model"] == "deepseek-v4-pro" for i in service.accepted)
        print("[e2e] text inference on default model ok", flush=True)

        # 4. Real agentic bash tool round-trip.
        r = subprocess.run(run_prefix + ["run", "[[run echo dfcode-tool-executed-123]]", "--format", "json", "--auto"],
                           capture_output=True, cwd=proj, env=base_env, timeout=180)
        out = r.stdout.decode(errors="replace")
        assert r.returncode == 0, f"tool run failed ({r.returncode}):\n{out}\n{r.stderr.decode(errors='replace')}"
        assert "dfcode-tool-executed-123" in out and "ran:" in out, f"expected tool result echoed by model:\n{out}"
        print("[e2e] agentic bash tool round-trip ok", flush=True)

        # 5. Switch model with opencode's -m flag.
        r = subprocess.run(run_prefix + ["run", "[[say FLASH_OK]]", "-m", "dreamfort/deepseek-v4.1-flash-abliterated"],
                           capture_output=True, cwd=proj, env=base_env, timeout=180)
        out = r.stdout.decode(errors="replace")
        assert r.returncode == 0 and "FLASH_OK" in out, (out, r.stderr.decode(errors="replace"))
        assert service.accepted[-1]["model"] == "deepseek-v4.1-flash-abliterated"
        print("[e2e] model switching ok", flush=True)

        # 6. Isolation from a regular opencode setup.
        assert not (fake_home / ".config" / "opencode").exists()
        assert not (fake_home / ".local" / "share" / "opencode").exists()
        print("[e2e] isolation from stock opencode verified", flush=True)

        clients = [(binary, [])]
        if v1_binary := os.environ.get("DFCODE_TEST_OPENCODE_V1_BIN"):
            clients.append((v1_binary, ["--v1"]))
        for client, flags in clients:
            result = subprocess.run(
                run_prefix + ["bridge", *flags], capture_output=True, env=base_env,
                text=True, check=True, timeout=30,
            )
            config = json.loads(Path(result.stdout.strip()).read_text())
            client_home = tmp / ("stock-v1" if flags else "stock-v2")
            config_dir = client_home / ".config" / "opencode"
            config_dir.mkdir(parents=True, exist_ok=True)
            if flags:
                config["permission"] = {"bash": "allow"}
            (config_dir / "opencode.json").write_text(json.dumps(config))
            result = subprocess.run(
                [client, "run", "[[run echo dfcode-private-tool-abc]]",
                 "-m", "dreamfort-private/deepseek-v4.1-flash-abliterated",
                 *([] if flags else ["--auto"])],
                capture_output=True, text=True, cwd=proj,
                env={**base_env, "HOME": str(client_home), "USERPROFILE": str(client_home)},
                timeout=180,
            )
            assert result.returncode == 0 and "ran: dfcode-private-tool-abc" in result.stdout, (
                result.stdout, result.stderr
            )
            print(f"[e2e] stock OpenCode {'V1' if flags else 'V2'} private tool round-trip ok", flush=True)
        print("\nALL E2E CHECKS PASSED")
        return 0
    finally:
        port_file = dhome / "privacy" / "bridge.port" if dhome else None
        if port_file and port_file.exists():
            port = int(port_file.read_text().strip())
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                pid = resp.getheader("X-Dfcode-Pid")
                resp.read()
                conn.close()
                if pid and pid.isdigit():
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True)
                    else:
                        os.kill(int(pid), 15)
            except Exception:
                pass
        fake_server.shutdown()
        fake_server.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
