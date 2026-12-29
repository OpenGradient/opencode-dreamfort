import json
import os
import pytest
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_engine_pin_and_bash_syntax():
    if os.name == "nt":
        return
    pin = dict(line.split("=", 1) for line in (ROOT / "engine.pin").read_text().splitlines()
               if line and not line.startswith("#"))
    assert pin["OPENCODE_TAG"] == "v" + pin["OPENCODE_VERSION"]
    subprocess.run(["bash", "-n", str(ROOT / "install.sh")], check=True)
    assert (ROOT / "install.ps1").is_file()


@pytest.mark.skipif(os.name == "nt", reason="install.sh targets macOS/Linux/WSL2")
def test_install_sh_with_local_binary_end_to_end(tmp_path):
    fake_bin = tmp_path / "opencode-local"
    fake_bin.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'opencode v2.6.7'; else echo \"$@\"; fi\n")
    fake_bin.chmod(0o755)
    home = tmp_path / "user-home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "DFCODE_HOME": str(tmp_path / "dhome"),
           "DFCODE_BIN_DIR": str(home / ".local" / "bin"), "SHELL": "/bin/zsh"}
    r = subprocess.run(["bash", str(ROOT / "install.sh"), "--binary", str(fake_bin), "--no-modify-path"],
                       capture_output=True, env=env, text=True, timeout=300)
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    shim = home / ".local" / "bin" / "dfcode"
    assert shim.is_file() and os.access(shim, os.X_OK)
    v = subprocess.run([str(shim), "--version"], capture_output=True, text=True, timeout=30)
    assert v.returncode == 0 and "2.6.7" in v.stdout

    # Re-run is idempotent (safe to run again as an update).
    r2 = subprocess.run(["bash", str(ROOT / "install.sh"), "--binary", str(fake_bin), "--no-modify-path"],
                        capture_output=True, env=env, text=True, timeout=300)
    assert r2.returncode == 0, f"{r2.stdout}\n{r2.stderr}"

    u = subprocess.run([str(shim), "uninstall", "--yes"], capture_output=True, env=env, text=True, timeout=60)
    assert u.returncode == 0 and not shim.exists()


@pytest.mark.skipif(os.name == "nt", reason="install.sh targets macOS/Linux/WSL2")
def test_bridge_only_installer_skips_engine(tmp_path):
    env = {**os.environ, "DFCODE_HOME": str(tmp_path / "dfcode"),
           "DFCODE_BIN_DIR": str(tmp_path / "bin")}
    subprocess.run(
        ["bash", str(ROOT / "install.sh"), "--bridge-only", "--no-modify-path",
         "--binary", str(tmp_path / "nonexistent")],
        env=env, check=True, timeout=300,
    )
    assert not (tmp_path / "dfcode" / "bin" / "opencode").exists()
    assert (tmp_path / "dfcode" / "bridge-only").is_file()
    subprocess.run([str(tmp_path / "bin" / "dfcode"), "help"], env=env, check=True)
