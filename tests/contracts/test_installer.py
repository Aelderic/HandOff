"""Exercise user-install boundaries without network or real user configuration."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="install.sh is the POSIX installer")

SOURCE = Path(__file__).resolve().parents[2] / "install.sh"


def executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\nset -eu\n" + body)
    path.chmod(0o700)


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    source = tmp_path / "HandOff source with spaces"
    (source / "src/handoff").mkdir(parents=True)
    (source / "pyproject.toml").touch()
    (source / "src/handoff/cli.py").touch()
    shutil.copyfile(SOURCE, source / "install.sh")
    home, commands, temporary = tmp_path / "home", tmp_path / "commands", tmp_path / "temp"
    tools = home / "custom tool directory"
    for path in (home, commands, temporary, tools):
        path.mkdir(parents=True, exist_ok=True)
    for name in ("sh", "dirname", "mktemp", "rm", "mkdir", "cp"):
        system_tool = shutil.which(name)
        assert system_tool is not None
        (commands / name).symlink_to(system_tool)
    environment = {
        "HOME": str(home),
        "PATH": str(commands),
        "TMPDIR": str(temporary),
        "TEST_OS": "Linux",
        "CALLS": str(tmp_path / "calls"),
        "INSTALL_CWD": str(tmp_path / "install-cwd"),
        "TOOL_BIN": str(tools),
        "UV_STUB": str(tmp_path / "uv-stub"),
        "INSTALL_STATUS": "0",
        "UPDATE_STATUS": "0",
    }
    executable(commands / "uname", 'printf "%s\\n" "$TEST_OS"\n')
    executable(commands / "git", '[ "$1" = "--version" ] || exit 128\n')
    executable(
        Path(environment["UV_STUB"]),
        """printf '%s\\n' "$*" >> "$CALLS"
case "$1 $2" in
    'tool install') printf '%s\\n' "$PWD" > "$INSTALL_CWD"; exit "$INSTALL_STATUS" ;;
    'tool dir') printf '%s\\n' "$TOOL_BIN" ;;
    'tool update-shell') exit "$UPDATE_STATUS" ;;
    *) exit 90 ;;
esac
""",
    )
    executable(
        tools / "handoff",
        "printf 'handoff %s\\n' \"$*\" >> \"$CALLS\"\nprintf 'HandOff 0.1.0\\n'\n",
    )
    executable(
        commands / "curl",
        """printf 'download\\n' >> "$CALLS"
while [ "$#" -gt 0 ]; do
    if [ "$1" = '-o' ]; then shift; destination=$1; fi
    shift
done
printf '%s\\n' "$INSTALLER_BODY" > "$destination"
exit "${DOWNLOAD_STATUS:-0}"
""",
    )
    return source / "install.sh", environment


def run_installer(script: Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", str(script)],
        cwd=script.parent.parent,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize("problem", ["unsupported-os", "missing-git"])
def test_prerequisites_fail_before_downloading(
    sandbox: tuple[Path, dict[str, str]], problem: str
) -> None:
    script, environment = sandbox
    if problem == "unsupported-os":
        environment["TEST_OS"] = "FreeBSD"
        expected = "supports macOS and Linux"
    else:
        (Path(environment["PATH"]) / "git").unlink()
        expected = "Install Git first"
    result = run_installer(script, environment)
    assert result.returncode != 0
    assert expected in result.stderr
    assert not Path(environment["CALLS"]).exists()
    assert "HandOff is installed" not in result.stdout


def test_failed_download_never_executes_partial_installer_or_reports_success(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    script, environment = sandbox
    marker = Path(environment["HOME"]) / "unexpected-execution"
    environment.update(
        INSTALLER_BODY='printf executed > "$HOME/unexpected-execution"', DOWNLOAD_STATUS="23"
    )
    result = run_installer(script, environment)
    assert result.returncode != 0
    assert "Could not download uv" in result.stderr
    assert not marker.exists()
    assert "HandOff is installed" not in result.stdout
    assert not list(Path(environment["TMPDIR"]).iterdir())


def test_zip_install_and_repeat_work_before_shell_path_is_refreshed(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    script, environment = sandbox
    uv = Path(environment["HOME"]) / ".local/bin/uv"
    uv.parent.mkdir(parents=True)
    shutil.copy2(environment["UV_STUB"], uv)
    environment["UPDATE_STATUS"] = "1"
    for _ in range(2):
        result = run_installer(script, environment)
        assert result.returncode == 0, result.stderr
        assert "HandOff is installed" in result.stdout
        assert "Open a new terminal" in result.stdout
        assert environment["TOOL_BIN"] in result.stdout
    assert Path(environment["INSTALL_CWD"]).read_text().strip() == str(script.parent)
    assert not (script.parent / ".git").exists()
    calls = Path(environment["CALLS"]).read_text().splitlines()
    assert "download" not in calls
    assert calls.count("tool update-shell") == 2
    assert calls.count("handoff --version") == 2
    assert not list(Path(environment["HOME"]).glob(".*rc"))


def test_downloaded_uv_uses_owned_location_without_its_own_shell_modifications(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    script, environment = sandbox
    environment["INSTALLER_BODY"] = """set -eu
[ "$UV_NO_MODIFY_PATH" = 1 ]
[ "$UV_INSTALL_DIR" = "$HOME/.local/bin" ]
mkdir -p "$UV_INSTALL_DIR"
cp "$UV_STUB" "$UV_INSTALL_DIR/uv"
"""
    result = run_installer(script, environment)
    assert result.returncode == 0, result.stderr
    assert "HandOff is installed" in result.stdout
    assert (Path(environment["HOME"]) / ".local/bin/uv").is_file()
    assert Path(environment["CALLS"]).read_text().splitlines().count("download") == 1
    assert not list(Path(environment["TMPDIR"]).iterdir())


def test_package_install_failure_preserves_exit_code_and_does_not_claim_success(
    sandbox: tuple[Path, dict[str, str]],
) -> None:
    script, environment = sandbox
    shutil.copy2(environment["UV_STUB"], Path(environment["PATH"]) / "uv")
    environment["INSTALL_STATUS"] = "17"
    result = run_installer(script, environment)
    assert result.returncode == 17
    assert "HandOff is installed" not in result.stdout
    calls = Path(environment["CALLS"]).read_text().splitlines()
    assert len(calls) == 1
    assert calls[0].startswith("tool install ")
