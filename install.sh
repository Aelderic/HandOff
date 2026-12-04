#!/bin/sh
# Install the CLI and browser dependencies for this user; projects are initialized separately.
set -eu

fail() {
    printf 'HandOff installer: %s\n' "$*" >&2
    exit 1
}

[ "$#" -eq 0 ] || fail 'Usage: sh install.sh'
case "$(uname -s)" in
    Darwin|Linux) ;;
    *) fail 'This installer supports macOS and Linux. On Windows, use the PowerShell instructions in the README.' ;;
esac

command -v git >/dev/null 2>&1 && git --version >/dev/null 2>&1 ||
    fail 'Install Git first: https://git-scm.com/downloads, then rerun this script.'

# Resolve from the script rather than the caller, including ZIP downloads and paths with spaces.
source_dir=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
cd "$source_dir"
[ -f pyproject.toml ] && [ -f src/handoff/cli.py ] ||
    fail 'Keep install.sh in the downloaded HandOff source folder.'

if command -v uv >/dev/null 2>&1; then
    uv_bin=$(command -v uv)
elif [ -x "$HOME/.local/bin/uv" ]; then
    uv_bin="$HOME/.local/bin/uv"
else
    # Match the uv version used in CI. Download fully before executing the installer.
    uv_url='https://astral.sh/uv/0.9.9/install.sh'
    installer_file=$(mktemp)
    trap 'rm -f "$installer_file"' 0
    trap 'exit 1' 1 2 15
    printf 'Downloading uv to manage Python and HandOff dependencies...\n'
    if command -v curl >/dev/null 2>&1; then
        curl -fLsS --connect-timeout 15 --max-time 120 -o "$installer_file" "$uv_url" ||
            fail 'Could not download uv. Check your connection and rerun this script.'
    elif command -v wget >/dev/null 2>&1; then
        wget --timeout=30 --tries=2 -O "$installer_file" "$uv_url" ||
            fail 'Could not download uv. Check your connection and rerun this script.'
    else
        fail 'Install curl or wget to download uv, or install uv from https://docs.astral.sh/uv/.'
    fi
    # Shell setup below is handled once through uv, rather than by two installers.
    UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 sh "$installer_file"
    uv_bin="$HOME/.local/bin/uv"
fi

printf 'Installing HandOff with Python 3.12 and browser dependencies...\n'
# Refresh this package on repeat runs, preserving the project's development environment.
# Do not use --force: an unrelated executable with the same name must be preserved.
"$uv_bin" tool install --quiet --python 3.12 --reinstall-package handoff-local '.[gui]'
tool_bin_dir=$("$uv_bin" tool dir --bin)
"$tool_bin_dir/handoff" --version

if [ "$(command -v handoff || true)" != "$tool_bin_dir/handoff" ]; then
    # A successful installation stays usable even if automatic shell setup fails
    # or its PATH entry exists but the current terminal has not loaded it yet.
    if ! "$uv_bin" tool update-shell; then
        printf 'Add this directory to your shell PATH: %s\n' "$tool_bin_dir"
    fi
    printf 'Open a new terminal; if another handoff takes precedence, put %s first on PATH.\n' "$tool_bin_dir"
    printf 'You can also use the installed command directly: %s/handoff\n' "$tool_bin_dir"
fi

printf '\nHandOff is installed. Inside your project Git repository, run:\n\n'
printf '  handoff init\n  handoff doctor\n  handoff ui  # optional browser interface\n'
