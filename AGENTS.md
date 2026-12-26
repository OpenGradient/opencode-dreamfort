# dfcode repo notes

- `engine.pin` pins the upstream `anomalyco/opencode` release (`OPENCODE_VERSION`, `OPENCODE_TAG`). Installer default config lives in `opencode.json` (plain JSON template, placeholders `__BRIDGE_PORT__` and `__BRIDGE_TOKEN__`).
- Privacy stack in `privacy/` is adapted from `OpenGradient/ghost`. Keep model module names `df_auth`, `df_login`, `outbound`, `enclaves`, `spend`, `localhttp` consistent across imports.
- `launch.py` owns port selection (`DFCODE_HOME/privacy/bridge.port`, default 8791, falls back to a free port so Ghost on 8788 never collides), config generation (merges into existing user config rather than overwriting), and the isolated env (`OPENCODE_CONFIG_DIR` + XDG dirs under `DFCODE_HOME`).
- Bridge must never stream unverified bytes to the client: it buffers and verifies the OHTTP reply signature via `opengradient-ohttp` (`verify_before_release=True`) before replaying SSE.
- Run `uv run pytest -q` after changes. Also run `tests/e2e_opencode.py` with a real opencode binary before releasing or bumping `engine.pin` or config schema fields.
- Never commit real API keys, sessions, or anything under a real `~/.dfcode`.
