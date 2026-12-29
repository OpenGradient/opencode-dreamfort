# DreamFort for OpenCode

## Use your existing OpenCode

### Hosted API

1. Run `opencode --version` and open the matching config snippet for [OpenCode V1](config/hosted-v1.json) or [OpenCode V2](config/hosted-v2.json).
2. Merge the `dreamfort` entry into your existing `provider` (V1) or `providers` (V2) in your OpenCode config. If you have no config yet, you can save the snippet as your global `opencode.json`.
3. Create a developer key at [api.dreamfort.ai/api-keys](https://api.dreamfort.ai/api-keys), add developer credits, and set `DREAMFORT_API_KEY` in the environment that launches OpenCode. Keep the key in your shell or secret manager.
4. Restart OpenCode and choose **DreamFort (Hosted)** in `/models`, or use `opencode run -m dreamfort/deepseek-v4.1-flash-abliterated "Explain this repository"`.

Inference runs in a TEE. The HTTPS API server can read your prompts, code context, tool results and replies. The hosted endpoint uses developer API keys and credits.

### Private local bridge

Install only the bridge on macOS, Linux or WSL2:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.sh | bash -s -- --bridge-only
```

On Windows PowerShell:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.ps1))) -BridgeOnly
```

Run `dfcode login` with your DreamFort account or API key, then run `dfcode bridge` (`dfcode bridge --v1` for OpenCode V1). It starts the bridge and prints a config path. Merge the generated `dreamfort-private` entry into your OpenCode config and restart OpenCode. Select **DreamFort (Private TEE)**, or run `opencode run -m dreamfort-private/deepseek-v4.1-flash-abliterated "Explain this repository"`.

After a reboot, run `dfcode bridge` again before launching OpenCode. The generated entry reads the local endpoint and bridge credential from files under `~/.dfcode`. Run the bridge on the machine where OpenCode's server runs. The bridge encrypts requests locally and releases replies only after signature verification.

## Install the bundled dfcode edition

Use the bundled edition for a separate, preconfigured OpenCode profile.

**macOS, Linux, WSL2** (needs `curl` and `tar`):

```bash
curl -fsSL https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.sh | bash
```

**Windows** (PowerShell, no administrator needed):

```powershell
irm https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.ps1 | iex
```

Then open a terminal (or use the full path the installer prints) and run:

```bash
dfcode
```

On the first run it asks how you want to log in:

| Method | How it works |
| --- | --- |
| **DreamFort account** | Uses your DreamFort plan and credits. Sign in on [dreamfort.ai](https://www.dreamfort.ai) in the browser, or type a short code on a machine without a browser (over SSH). |
| **DreamFort API key** | Paste a `df_sk_…` key from [api.dreamfort.ai/api-keys](https://api.dreamfort.ai/api-keys), billed by usage. In a script: `echo df_sk_... | dfcode login --with-api-key`. |

Already using Ghost or `opencode`? Nothing changes for them — `dfcode` keeps its binary, config, sessions, cache and login under `~/.dfcode`.

## Everyday commands

| Command | What it does |
| --- | --- |
| `dfcode` | Open the opencode TUI on the default DreamFort model. |
| `dfcode run "explain this repo"` | Run one prompt non-interactively (any opencode flag or subcommand passes straight through). |
| `dfcode --model dreamfort/deepseek-v4.1-flash-abliterated` | Pick one of the bundled models (or `/models` inside the TUI). |
| `dfcode login` / `dfcode logout` | Switch or clear how you're connected. |
| `dfcode login --account` / `dfcode login --api-key` / `dfcode login --device` | Go straight to one login method. |
| `dfcode status` | Show login, bridge and binary paths (local only, contacts nothing). |
| `dfcode doctor` | Check binary, bridge, DreamFort relay, TEE registry and credits. |
| `dfcode usage` / `dfcode budget 20` | Spend so far, and an optional hourly spending limit (`dfcode budget off` clears it). |
| `dfcode update` | Update to the latest pinned opencode and bridge from this repo's `main`. |
| `dfcode uninstall` | Remove `dfcode`, its binary, config and bridge (leaves your regular `opencode` alone). |

## Bundled models

All requests go to open-weight models served inside DreamFort's attested TEE gateway, sealed end-to-end over Oblivious HTTP (OHTTP/HPKE). Neither chat-api nor anyone on the network can read your prompts; the enclave's signature is verified on every reply.

- `deepseek-v4-pro` (**default**) — DeepSeek V4 Pro, 1M context, strong open reasoning + coding.
- `deepseek-v4.1-flash-abliterated` — DeepSeek V4.1 Flash Abliterated, fast and low-cost, 1M context.
- `abliterated-model-large-v2` — Abliterated Large v2, 1M context.

## How it works

```
opencode  --OpenAI HTTP on 127.0.0.1-->  dfcode bridge  --OHTTP ciphertext-->  chat-api relay  -->  TEE enclave
```

- **Pinned opencode binary** (`engine.pin`): downloaded from official `anomalyco/opencode` GitHub releases and verified against the release's `SHA256SUMS`. Self-updating is disabled so your version only changes when you run `dfcode update`.
- **Default config** (`opencode.json`): sets `model` to `dreamfort/deepseek-v4-pro`, declares the `dreamfort` provider with `baseURL` pointing at the local bridge, and sets context/output limits and generous timeouts (the bridge returns a verified reply once its signature has been checked).
- **Local bridge** (`privacy/bridge.py`, adapted from [Ghost](https://github.com/OpenGradient/ghost)): listens only on `127.0.0.1` (default port `8791`, picks a free port automatically if that's busy — so it runs happily alongside Ghost). Requires a per-install random HMAC token, refuses browser-origin requests, seals every request with `opengradient-ohttp`, verifies enclave keys from the on-chain TEE registry (falling back to pinned known enclaves if the chain RPC is unreachable), and never pays twice for a dropped reply.
- **Own Python runtime**: `uv` installs an isolated Python 3.11 virtualenv inside `~/.dfcode`. Your system Python is untouched.
- **Isolation**: the `dfcode` launcher sets `OPENCODE_CONFIG_DIR` to `~/.dfcode/config` and points XDG data/state/cache dirs into `~/.dfcode/xdg`. Session history and credentials for your regular `opencode` stay separate.

## Repo layout & development

- `engine.pin` — pinned upstream `anomalyco/opencode` version/tag. Bump both values, run tests, commit.
- `opencode.json` — config template (`__BRIDGE_PORT__` and `__BRIDGE_TOKEN__` are filled by `launch.py` into `~/.dfcode/config/opencode.json`, preserving user edits).
- `privacy/` — bridge, login, TEE registry resolver, spend ledger, launcher, doctor.
- `install.sh`, `install.ps1` — one-line installers (also re-run to update). Safe to re-run.
- `tests/` — unit tests plus a real end-to-end test that runs the real pinned opencode binary against our bridge backed by a fake TEE enclave (real OHTTP encryption and real RSA signatures, zero cost):

```bash
uv sync --python 3.11
uv run pytest -q
# Real opencode end-to-end (pass a path to an opencode binary, or let it use ~/.dfcode/bin/opencode):
DFCODE_TEST_OPENCODE_BIN=/path/to/opencode uv run python tests/e2e_opencode.py
```

## License

MIT — same as opencode and Ghost. Bridge, login and enclave modules are adapted from [OpenGradient/ghost](https://github.com/OpenGradient/ghost). OpenCode is © Anomaly and contributors (MIT).
