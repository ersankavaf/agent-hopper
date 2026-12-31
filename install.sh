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

# Colors and icons only on a terminal (stdout stays one even with curl | sh), never
# with NO_COLOR; icons need a UTF-8 locale, else plain ASCII marks.
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-}" != dumb ]; then
  B="$(printf '\033[1m')" DIM="$(printf '\033[2m')" G="$(printf '\033[38;5;114m')" Y="$(printf '\033[38;5;221m')"
  R="$(printf '\033[38;5;203m')" C="$(printf '\033[38;5;117m')" M="$(printf '\033[38;5;213m')" N="$(printf '\033[0m')"
else
  B="" DIM="" G="" Y="" R="" C="" M="" N=""
fi
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
  *UTF-8* | *utf-8* | *UTF8* | *utf8*) I_TOP="🐇" I_GET="📦" I_OK="✅" I_LOCK="🔒" I_WARN="⚠️ " I_BOT="🤖" I_NEXT="👉" I_FAIL="❌" ;;
  *) I_TOP="*" I_GET=">" I_OK="ok" I_LOCK="ok" I_WARN="!" I_BOT="-" I_NEXT="->" I_FAIL="error:" ;;
esac
say() { printf '%s\n' "  $*"; }
fail() { printf '%s\n' "  $I_FAIL ${R}${B}$*${N}" >&2; exit 1; }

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

printf '\n%s\n\n' "$I_TOP ${M}${B}agent-hopper${N} ${DIM}installer${N}"
old_version=""
[ -x "$BIN_DIR/agent-hopper" ] && old_version="$("$BIN_DIR/agent-hopper" --version 2>/dev/null | awk '{print $NF}')" || true
if [ "$VERSION" = latest ]; then which_one="the latest agent-hopper"; else which_one="agent-hopper ${VERSION#v}"; fi
case "$os" in macos) os_name=macOS ;; *) os_name=Linux ;; esac
say "$I_GET Downloading $which_one for $os_name ($arch)"
download "$base/$asset" "$tmp/$asset" || fail "could not download $base/$asset"
download "$base/SHA256SUMS" "$tmp/SHA256SUMS" || fail "could not download $base/SHA256SUMS"
expected="$(grep " $asset\$" "$tmp/SHA256SUMS" | cut -d' ' -f1)"
[ -n "$expected" ] || fail "SHA256SUMS has no entry for $asset"
[ "$(sha256 "$tmp/$asset")" = "$expected" ] || fail "checksum mismatch for $asset; nothing was installed"
say "$I_LOCK Checksum verified ${DIM}(SHA256SUMS of the release)${N}"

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

new_version="$("$BIN_DIR/agent-hopper" --version | awk '{print $NF}')"
echo
if [ -n "$old_version" ] && [ "$old_version" != "$new_version" ]; then
  say "$I_OK ${G}${B}agent-hopper $new_version installed successfully${N} ${DIM}(updated from $old_version)${N}"
elif [ -n "$old_version" ]; then
  say "$I_OK ${G}${B}agent-hopper $new_version installed successfully${N} ${DIM}(it was already this version)${N}"
else
  say "$I_OK ${G}${B}agent-hopper $new_version installed successfully${N}"
fi
say "   ${DIM}command${N}  $BIN_DIR/agent-hopper"
say "   ${DIM}program${N}  $HOME_DIR"
if [ -n "$old_version" ]; then
  say "   ${DIM}your settings (agent-hopper.toml) and sessions are kept${N}"
fi

on_path=yes
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) on_path=no
     echo
     say "$I_WARN ${Y}${B}$BIN_DIR is not on your PATH yet.${N} Add this line to ~/.bashrc or ~/.zshrc, then open a new terminal:"
     # shellcheck disable=SC2016  # $PATH is meant literally here
     say "   ${C}export PATH=\"$BIN_DIR:\$PATH\"${N}" ;;
esac

found=""
for cli in "claude:Claude Code" "codex:Codex" "qwen:Qwen Code" "agy:Antigravity" "muse:Muse Code"; do
  if command -v "${cli%%:*}" >/dev/null 2>&1; then
    found="${found:+$found · }${cli#*:}"
  fi
done
echo
if [ -z "$found" ]; then
  say "$I_WARN ${Y}No AI CLI found yet.${N} agent-hopper configure offers to install Claude Code or Codex for you."
else
  say "$I_BOT AI CLIs found: ${B}$found${N}"
fi

echo
say "$I_NEXT ${B}Next${N}, in your project folder:"
say "   ${C}cd your-project${N}"
if [ "$on_path" = yes ]; then
  say "   ${C}agent-hopper configure${N}   ${DIM}# pick your team${N}"
  say "   ${C}agent-hopper${N}             ${DIM}# start talking to it${N}"
else
  say "   ${C}$BIN_DIR/agent-hopper configure${N}"
fi
echo
