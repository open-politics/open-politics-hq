"""
Write every generated secret a secrets file lacks.

    python -m app.cli.provision FILE

Which secrets, and how each is made, are the ``Generated`` fields of
AppSettings. A value already in the file or the environment is kept.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional

from dotenv import dotenv_values

from app.core.config import AppSettings


def provision(env_file: Path) -> List[str]:
    """Append what is missing, return the names written."""
    env_file.touch(mode=0o600, exist_ok=True)
    present = dotenv_values(env_file)
    missing = {
        name: marker.make()
        for name, marker in AppSettings.generated().items()
        if not (os.environ.get(name) or present.get(name))
    }
    text = env_file.read_text()
    with env_file.open("a") as out:
        if text and not text.endswith("\n"):
            out.write("\n")
        out.writelines(f"{name}={value}\n" for name, value in missing.items())
    return list(missing)


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m app.cli.provision FILE", file=sys.stderr)
        return 64
    written = provision(Path(args[0]))
    print("generated: " + ", ".join(written) if written else "nothing to generate")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
