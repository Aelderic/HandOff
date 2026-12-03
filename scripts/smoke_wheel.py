#!/usr/bin/env python3
"""Install a built wheel into a fresh environment and inspect it away from source.

Usage: python scripts/smoke_wheel.py dist/handoff_local-0.1.0-py3-none-any.whl
Use --uv /path/to/uv to reuse uv's package cache. Add --gui to install the GUI
extra too. Installation may download dependencies from the configured index.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Run this probe inside the newly installed interpreter, not this script's process.
# Treat the string as a separate program: checkout imports must not satisfy it.
_CHECK_INSTALL = """
import importlib.resources
import json
import pathlib
import sys
import handoff
import handoff.cli
package = pathlib.Path(handoff.__file__).resolve()
assert package.is_relative_to(pathlib.Path(sys.prefix).resolve()), package
assert not package.is_relative_to(pathlib.Path(sys.argv[1]).resolve()), package
assert 'fastapi' not in sys.modules, 'Core CLI eagerly imported optional FastAPI'
resources = importlib.resources.files('handoff')
for name in ('migrations/001_initial.sql', 'templates/config.toml', 'web/static/index.html', 'web/static/style.css', 'web/static/app.js'):
    item = resources.joinpath(name)
    assert item.is_file() and item.read_bytes(), name
print(json.dumps({'installed_package': str(package), 'python': sys.version.split()[0], 'assets': 'verified'}))
"""


def main() -> None:
    """Install the requested wheel in a temporary venv and exercise its entry point.

    Resource assertions run in that environment's isolated interpreter; the
    development checkout cannot satisfy a missing packaged module or asset.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument(
        "--python", default=sys.executable, help="Python executable for the fresh venv"
    )
    parser.add_argument(
        "--uv", type=Path, help="Use this uv executable to create/install the environment"
    )
    parser.add_argument(
        "--gui", action="store_true", help="Also install the optional GUI dependencies"
    )
    args = parser.parse_args()
    wheel = args.wheel.resolve()
    if not wheel.is_file() or wheel.suffix != ".whl":
        parser.error("wheel must be an existing built .whl file")
    # Remove inherited Python import overrides so they cannot point into source.
    source_root = Path(__file__).resolve().parents[1]
    environment = {
        key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    environment.update(
        NO_COLOR="1", FORCE_COLOR="0", PIP_DISABLE_PIP_VERSION_CHECK="1", UV_NO_PROGRESS="1"
    )
    # Running outside the checkout prevents source files or an editable install
    # from hiding a missing module or asset in the distribution.
    with tempfile.TemporaryDirectory(prefix="handoff-wheel-smoke-") as temporary:
        external = Path(temporary)
        virtualenv = external / "environment"
        # Choose uv when requested; otherwise use Python's standard venv/pip path.
        if args.uv:
            uv = str(args.uv.resolve())
            subprocess.run(
                [uv, "venv", "--python", args.python, str(virtualenv)],
                check=True,
                cwd=external,
                env=environment,
            )
        else:
            subprocess.run(
                [args.python, "-I", "-m", "venv", str(virtualenv)],
                check=True,
                cwd=external,
                env=environment,
            )
        binary_dir = virtualenv / ("Scripts" if os.name == "nt" else "bin")
        python = binary_dir / ("python.exe" if os.name == "nt" else "python")
        executable = binary_dir / ("handoff.exe" if os.name == "nt" else "handoff")
        target = str(wheel) + ("[gui]" if args.gui else "")
        # Both installers target the new interpreter explicitly, never the
        # developer's active environment or its existing editable installation.
        install = (
            [uv, "pip", "install", "--python", str(python), target]
            if args.uv
            else [str(python), "-I", "-m", "pip", "install", target]
        )
        subprocess.run(install, check=True, cwd=external, env=environment)
        subprocess.run(
            [str(python), "-I", "-c", _CHECK_INSTALL, str(source_root)],
            check=True,
            cwd=external,
            env=environment,
        )
        # Check the console-script entry point as well as direct package imports.
        result = subprocess.run(
            [str(executable), "--help"],
            check=True,
            capture_output=True,
            text=True,
            cwd=external,
            env=environment,
        )
        if "Usage" not in result.stdout or "task" not in result.stdout:
            raise RuntimeError("Installed command did not return expected help")
        print(
            "Clean wheel smoke passed: external install, CLI, lazy GUI imports, bundled migration and browser assets."
        )


if __name__ == "__main__":
    main()
