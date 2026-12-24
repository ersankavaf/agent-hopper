#!/bin/sh
# Install or update agent-hopper: no Python, uv or sudo needed.
#
#   curl -fsSL https://raw.githubusercontent.com/ersankavaf/agent-hopper/main/install.sh | sh
#
# Downloads the prebuilt agent-hopper for this machine from the GitHub release,
# checks it against the release's SHA256SUMS, and installs it for this user only:
#   ~/.local/share/agent-hopper/   the program (it brings its own Python)
#   ~/.local/bin/agent-hopper      the command
# Run it again to update. To remove agent-hopper, delete those two paths.
#
# Settings (environment variables):
#   AGENT_HOPPER_VERSION   a release such as 0.1.0 (default: the latest)
#   AGENT_HOPPER_HOME      where the program goes (default: ~/.local/share/agent-hopper)
#   AGENT_HOPPER_BIN_DIR   where the command goes (default: ~/.local/bin)
#   AGENT_HOPPER_BASE_URL  download from here instead of GitHub (mirrors, testing)

set -eu

REPO="ersankavaf/agent-hopper"
VERSION="${AGENT_HOPPER_VERSION:-latest}"
HOME_DIR="${AGENT_HOPPER_HOME:-$HOME/.local/share/agent-hopper}"
BIN_DIR="${AGENT_HOPPER_BIN_DIR:-$HOME/.local/bin}"

say() { printf '%s\n' "agent-hopper: $*"; }
fail() { printf '%s\n' "agent-hopper: error: $*" >&2; exit 1; }

case "$(uname -s)" in
  Linux) os=linux ;;
  Darwin) os=macos ;;
  *) fail "this installer supports Linux and macOS; on other systems install with pip: pip install git+https://github.com/$REPO" ;;
esac
case "$(uname -m)" in
  x86_64 | amd64) arch=x86_64 ;;
  arm64 | aarch64) arch=arm64 ;;
  *) fail "no prebuilt agent-hopper for $(uname -m); install with pip: pip install git+https://github.com/$REPO" ;;
esac
asset="agent-hopper-$os-$arch.tar.gz"

if [ -n "${AGENT_HOPPER_BASE_URL:-}" ]; then
  base="$AGENT_HOPPER_BASE_URL"
elif [ "$VERSION" = latest ]; then
  base="https://github.com/$REPO/releases/latest/download"
else
  base="https://github.com/$REPO/releases/download/v${VERSION#v}"
fi

download() {  # url file
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$2" "$1"
  else
    fail "needs curl or wget"
  fi
}

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d' ' -f1
  else
    fail "needs sha256sum or shasum to check the download"
  fi
}

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT INT TERM

say "downloading $asset ($VERSION)"
download "$base/$asset" "$tmp/$asset" || fail "could not download $base/$asset"
download "$base/SHA256SUMS" "$tmp/SHA256SUMS" || fail "could not download $base/SHA256SUMS"
expected="$(grep " $asset\$" "$tmp/SHA256SUMS" | cut -d' ' -f1)"
[ -n "$expected" ] || fail "SHA256SUMS has no entry for $asset"
[ "$(sha256 "$tmp/$asset")" = "$expected" ] || fail "checksum mismatch for $asset; nothing was installed"

mkdir -p "$tmp/unpacked" "$HOME_DIR" "$BIN_DIR"
tar -xzf "$tmp/$asset" -C "$tmp/unpacked"
[ -x "$tmp/unpacked/agent-hopper/agent-hopper" ] || fail "the download does not contain agent-hopper"

# Swap the new program in. Sessions that are running keep working: their files
# stay open, and the next hook or tool call starts the new version.
rm -rf "$HOME_DIR/agent-hopper.old"
[ -d "$HOME_DIR/agent-hopper" ] && mv "$HOME_DIR/agent-hopper" "$HOME_DIR/agent-hopper.old"
mv "$tmp/unpacked/agent-hopper" "$HOME_DIR/agent-hopper"
rm -rf "$HOME_DIR/agent-hopper.old"
ln -sf "$HOME_DIR/agent-hopper/agent-hopper" "$BIN_DIR/agent-hopper"

say "installed $("$BIN_DIR/agent-hopper" --version) in $HOME_DIR"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) say "$BIN_DIR is not on your PATH yet. Add this line to ~/.bashrc or ~/.zshrc, then open a new terminal:"
     # shellcheck disable=SC2016  # $PATH is meant literally here
     printf '    export PATH="%s:$PATH"\n' "$BIN_DIR" ;;
esac

found=""
for cli in claude codex qwen agy muse; do
  command -v "$cli" >/dev/null 2>&1 && found="$found $cli"
done
if [ -z "$found" ]; then
  say "no AI CLI found yet: install and sign in to at least one, such as Claude Code or Codex CLI"
else
  say "AI CLIs found:$found"
fi
say "next: cd into your project and run: agent-hopper configure"
