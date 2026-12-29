#!/usr/bin/env bash
# dfcode -- opencode preconfigured for private inference on DreamFort (macOS, Linux, WSL2).
#
#   curl -fsSL https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.sh | bash
#
# Installs the pinned upstream opencode binary (checked against the release's SHA256SUMS), an isolated
# opencode config that routes models to a local OHTTP bridge sealing prompts to DreamFort's TEE enclaves,
# and its own Python runtime. Never touches a normal opencode install. No login needed to install.
#
# Options / env:
#   --version X.Y.Z          install a specific upstream opencode version (default: engine.pin)
#   --bridge-only            install dfcode login and bridge without downloading OpenCode
#   --binary PATH            use a local opencode binary instead of downloading (offline/testing)
#   --no-modify-path         don't add ~/.local/bin to shell startup files
#   DFCODE_HOME              install dir (default ~/.dfcode)
#   DFCODE_BIN_DIR           command dir (default ~/.local/bin)
#   DFCODE_REF               git branch or tag of this repo to install from (default main)
set -euo pipefail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_NAMESPACE

REPO_ARCHIVE="https://codeload.github.com/OpenGradient/opencode-dreamfort/tar.gz/refs/heads"
ORIG_ARGS=("$@")
VERSION_OVERRIDE="${DFCODE_VERSION:-}"
BINARY_OVERRIDE=""
BRIDGE_ONLY=0
NO_MODIFY_PATH="${DFCODE_NO_MODIFY_PATH:-0}"

while [ $# -gt 0 ]; do
  case "$1" in
    --version) [ $# -ge 2 ] || { echo "--version needs a value" >&2; exit 2; }; VERSION_OVERRIDE="$2"; shift 2 ;;
    --binary) [ $# -ge 2 ] || { echo "--binary needs a path" >&2; exit 2; }; BINARY_OVERRIDE="$2"; shift 2 ;;
    --bridge-only) BRIDGE_ONLY=1; shift ;;
    --no-modify-path) NO_MODIFY_PATH=1; shift ;;
    -h|--help) sed -n '2,19p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [ -z "$SCRIPT_DIR" ] || [ ! -f "$SCRIPT_DIR/engine.pin" ] || [ ! -f "$SCRIPT_DIR/privacy/bridge.py" ]; then
  command -v curl >/dev/null 2>&1 || { echo "dfcode needs curl: install it with your package manager, then run this again." >&2; exit 1; }
  command -v tar >/dev/null 2>&1 || { echo "dfcode needs tar: install it with your package manager, then run this again." >&2; exit 1; }
  REF="${DFCODE_REF:-main}"
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  printf '==> Downloading dfcode (%s)\n' "$REF"
  curl -fsSL "$REPO_ARCHIVE/$REF" -o "$TMP/repo.tar.gz"
  tar -xzf "$TMP/repo.tar.gz" -C "$TMP"
  ENGINE_PIN="$(find "$TMP" -maxdepth 2 -name engine.pin | head -n 1)"
  [ -n "$ENGINE_PIN" ] || { echo "couldn't unpack the dfcode source archive." >&2; exit 1; }
  DFCODE_VERSION="$VERSION_OVERRIDE" bash "$(dirname "$ENGINE_PIN")/install.sh" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
  exit $?
fi

REPO_DIR="$SCRIPT_DIR"
if [ -n "$VERSION_OVERRIDE" ]; then
  OPENCODE_VERSION="${VERSION_OVERRIDE#v}"
  OPENCODE_TAG="v$OPENCODE_VERSION"
else
  . "$REPO_DIR/engine.pin"
fi

DFCODE_HOME="${DFCODE_HOME:-$HOME/.dfcode}"
PRIV="$DFCODE_HOME/privacy"
VENV="$DFCODE_HOME/venv"
PYTHON="$VENV/bin/python"
APP_BIN="$DFCODE_HOME/bin"
USER_BIN="${DFCODE_BIN_DIR:-$HOME/.local/bin}"
LOG="$DFCODE_HOME/install.log"
LOCK="$DFCODE_HOME/.installing"
UV_VERSION="0.13.10"
UV="$DFCODE_HOME/uv/uv"
ARCH_TARGET=""

OS=""
case "$(uname -s)" in
  Darwin*) OS=darwin ;;
  Linux*) OS=linux ;;
  MINGW*|MSYS*|CYGWIN*) echo "on Windows use: irm https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.ps1 | iex" >&2; exit 1 ;;
  *) echo "unsupported OS: $(uname -s)" >&2; exit 1 ;;
esac

if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
  echo "run this without sudo — dfcode installs for you alone." >&2
  exit 1
fi

mkdir -p "$DFCODE_HOME"
chmod 700 "$DFCODE_HOME" 2>/dev/null || true

if ! mkdir "$LOCK" 2>/dev/null; then
  pid="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    echo "dfcode is already being installed or updated (pid $pid). Wait for it to finish." >&2
    exit 1
  fi
  rm -rf "$LOCK"; mkdir "$LOCK"
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

: > "$LOG"

step() {
  local title="$1"; shift
  printf '==> %s\n' "$title"
  printf '\n==> %s\n' "$title" >> "$LOG"
  if "$@" </dev/null >> "$LOG" 2>&1; then
    printf '    done\n'
  else
    printf '    failed — last lines of %s:\n' "$LOG" >&2
    tail -n 20 "$LOG" | sed 's/^/      /' >&2
    exit 1
  fi
}

have() { command -v "$1" >/dev/null 2>&1; }

detect_target() {
  local arch raw needs_baseline=false is_musl=false combo
  raw="$(uname -m)"
  case "$raw" in
    arm64|aarch64) arch=arm64 ;;
    x86_64|amd64) arch=x64 ;;
    *) echo "unsupported CPU architecture: $raw" >&2; return 1 ;;
  esac
  if [ "$OS" = darwin ] && [ "$arch" = x64 ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)" = 1 ]; then
    arch=arm64
  fi
  if [ "$arch" = x64 ]; then
    if [ "$OS" = linux ] && ! grep -qwi avx2 /proc/cpuinfo 2>/dev/null; then needs_baseline=true; fi
    if [ "$OS" = darwin ] && [ "$(sysctl -n hw.optional.avx2_0 2>/dev/null || echo 0)" != 1 ]; then needs_baseline=true; fi
  fi
  if [ "$OS" = linux ]; then
    [ ! -f /etc/alpine-release ] || is_musl=true
    case "$(ldd --version 2>&1 || true)" in *musl*|*Musl*) is_musl=true ;; esac
  fi
  combo="$OS-$arch"
  [ "$needs_baseline" != true ] || combo="$combo-baseline"
  [ "$is_musl" != true ] || combo="$combo-musl"
  ARCH_TARGET="$combo"
}

install_uv() {
  case "$("$UV" --version 2>/dev/null || true)" in
    "uv $UV_VERSION"*) return 0 ;;
  esac
  curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" | UV_UNMANAGED_INSTALL="$DFCODE_HOME/uv" sh >> "$LOG" 2>&1 || true
  if [ ! -x "$UV" ] && have uv; then UV=uv; fi
  "$UV" --version >/dev/null 2>&1
}

stop_bridge() {
  if [ -f "$PRIV/launch.py" ] && [ -x "$PYTHON" ]; then
    DFCODE_HOME="$DFCODE_HOME" "$PYTHON" -Es -c "import sys; sys.path.insert(0, sys.argv[1]); import launch; launch.stop_bridge()" "$PRIV" || true
  fi
}

stage_privacy() {
  mkdir -p "$PRIV"
  rm -rf "$PRIV/__pycache__"
  cp "$REPO_DIR"/privacy/*.py "$PRIV/"
  cp "$REPO_DIR/pyproject.toml" "$REPO_DIR/uv.lock" "$PRIV/"
  cp "$REPO_DIR/opencode.json" "$PRIV/opencode.template.json"
}

sync_bridge() {
  export UV_CACHE_DIR="$DFCODE_HOME/cache/uv" UV_PYTHON_INSTALL_DIR="$DFCODE_HOME/python"
  export UV_SYSTEM_CERTS=1 UV_NATIVE_TLS=1
  unset PYTHONHOME PYTHONPATH VIRTUAL_ENV
  UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --project "$PRIV" --managed-python --python 3.11 --frozen --no-dev
}

check_privacy() {
  "$PYTHON" -Es -c "import sys; sys.path.insert(0, sys.argv[1]); import bridge, launch, df_login, doctor, spend" "$PRIV"
}

install_binary() {
  mkdir -p "$APP_BIN"
  local dest="$APP_BIN/opencode"
  if [ -n "$BINARY_OVERRIDE" ]; then
    [ -f "$BINARY_OVERRIDE" ] || { echo "binary not found: $BINARY_OVERRIDE" >&2; return 1; }
    cp "$BINARY_OVERRIDE" "$dest.tmp" && chmod 755 "$dest.tmp" && mv -f "$dest.tmp" "$dest"
    return 0
  fi
  local current=""
  [ ! -x "$dest" ] || current="$("$dest" --version 2>/dev/null || true)"
  case "$current" in
    *"$OPENCODE_VERSION"*) echo "opencode $OPENCODE_VERSION already in place" >> "$LOG"; return 0 ;;
  esac
  detect_target || return 1
  local archive url tmp expected actual
  if [ "$OS" = darwin ]; then archive="opencode-$ARCH_TARGET.zip"; else archive="opencode-$ARCH_TARGET.tar.gz"; fi
  url="https://github.com/anomalyco/opencode/releases/download/$OPENCODE_TAG"
  tmp="$(mktemp -d)"
  echo "Downloading opencode $OPENCODE_TAG ($ARCH_TARGET)" >> "$LOG"
  curl -fsSL "$url/$archive" -o "$tmp/$archive" >> "$LOG" 2>&1 || { echo "download failed: $url/$archive" >> "$LOG"; rm -rf "$tmp"; return 1; }
  curl -fsSL "$url/SHA256SUMS" -o "$tmp/SHA256SUMS" >> "$LOG" 2>&1 || { echo "checksum download failed" >> "$LOG"; rm -rf "$tmp"; return 1; }
  expected="$("$PYTHON" -c "import sys; lines=open(sys.argv[1]).read().splitlines(); f=sys.argv[2]; print(next(l.split()[0] for l in lines if len(l.split())>=2 and l.split()[1]==f))" "$tmp/SHA256SUMS" "$archive")"
  actual="$("$PYTHON" -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$tmp/$archive")"
  if [ -z "$expected" ] || [ "$expected" != "$actual" ]; then
    echo "checksum mismatch for $archive (expected $expected, got $actual)" >> "$LOG"
    rm -rf "$tmp"
    return 1
  fi
  mkdir -p "$tmp/out"
  if [ "${archive##*.}" = zip ]; then
    "$PYTHON" -m zipfile -e "$tmp/$archive" "$tmp/out"
  else
    tar -xzf "$tmp/$archive" -C "$tmp/out"
  fi
  [ -f "$tmp/out/opencode" ] || { echo "archive didn't contain opencode" >> "$LOG"; rm -rf "$tmp"; return 1; }
  cp "$tmp/out/opencode" "$dest.tmp" && chmod 755 "$dest.tmp" && mv -f "$dest.tmp" "$dest"
  rm -rf "$tmp"
  "$dest" --version >> "$LOG" 2>&1
}

write_command() {
  mkdir -p "$USER_BIN"
  "$PYTHON" - "$REPO_DIR/bin/dfcode" "$USER_BIN/dfcode.new" "$DFCODE_HOME" "$PYTHON" <<'PY'
import sys
src, dst, home, py = sys.argv[1:5]
text = open(src, encoding="utf-8").read().replace("__DFCODE_HOME__", home).replace("__PYTHON__", py)
with open(dst, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(text)
PY
  chmod +x "$USER_BIN/dfcode.new"
  mv -f "$USER_BIN/dfcode.new" "$USER_BIN/dfcode"
  if [ "$BRIDGE_ONLY" = 1 ]; then
    "$USER_BIN/dfcode" help >> "$LOG"
    touch "$DFCODE_HOME/bridge-only"
    return 0
  fi
  DFCODE_HOME="$DFCODE_HOME" "$PYTHON" -Es -c "import sys; sys.path.insert(0, sys.argv[1]); import launch; launch.write_config(launch.saved_port())" "$PRIV"
  "$USER_BIN/dfcode" --version >> "$LOG" 2>&1
  rm -f "$DFCODE_HOME/bridge-only"
}

add_to_path() {
  [ "$NO_MODIFY_PATH" != 1 ] || return 0
  case ":$PATH:" in *":$USER_BIN:"*) return 0 ;; esac
  local rc line
  if [ "$USER_BIN" = "$HOME/.local/bin" ]; then
    line='export PATH="$HOME/.local/bin:$PATH"  # dfcode'
  else
    line="export PATH=\"$USER_BIN:\$PATH\"  # dfcode"
  fi
  case "${SHELL:-}" in
    */zsh) rc="${ZDOTDIR:-$HOME}/.zshrc" ;;
    */fish)
      rc="${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d/dfcode.fish"
      mkdir -p "$(dirname "$rc")"
      printf 'fish_add_path -g "%s"\n' "$USER_BIN" >> "$rc"
      return 0 ;;
    */bash)
      rc="$HOME/.bashrc"
      if [ "$OS" = darwin ]; then
        for f in .bash_profile .bash_login .profile; do [ ! -f "$HOME/$f" ] || { rc="$HOME/$f"; break; }; done
      fi ;;
    *) rc="$HOME/.profile" ;;
  esac
  grep -qs '  # dfcode' "$rc" 2>/dev/null || printf '\n%s\n' "$line" >> "$rc"
}

printf '\n  dfcode — opencode on DreamFort private inference (opencode %s)\n' "$OPENCODE_VERSION"
have curl || { echo "dfcode needs curl: install it first." >&2; exit 1; }
step "Setting up uv and Python 3.11" install_uv
step "Stopping any previous dfcode bridge" stop_bridge
step "Copying bridge files" stage_privacy
step "Installing the privacy bridge (Python dependencies)" sync_bridge
step "Verifying the bridge" check_privacy
if [ "$BRIDGE_ONLY" != 1 ]; then
  step "Installing opencode $OPENCODE_VERSION (SHA-256 verified)" install_binary
fi
step "Installing the dfcode command" write_command
step "Updating PATH if needed" add_to_path

printf '\n'
if [ "$BRIDGE_ONLY" = 1 ]; then
  printf '  Run dfcode login, then dfcode bridge to prepare your OpenCode config.\n\n'
elif who="$("$USER_BIN/dfcode" login --status 2>/dev/null)"; then
  printf '  dfcode is ready. %s.\n\n' "$who"
else
  printf '  dfcode is ready. It asks you to log in the first time you run it.\n\n'
fi
printf '    %s/dfcode\n' "$USER_BIN"
case ":$PATH:" in
  *":$USER_BIN:"*) printf '  (or just run: dfcode)\n' ;;
  *) printf '  Open a new terminal (or run the command above), then run: dfcode\n' ;;
esac
printf '\n'
