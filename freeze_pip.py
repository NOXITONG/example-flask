"""Pin the runtime environment's packages into requirements.txt.

Development/test tools (pytest and friends, see requirements-dev.txt) are
intentionally excluded: requirements.txt is what the runtime image installs.
"""

import subprocess
import sys
from pathlib import Path

RUNTIME = Path(__file__).resolve().parent / "requirements.txt"


def _frozen():
    result = subprocess.run(
        [sys.executable, "-m", "pip", "freeze"],
        capture_output=True, text=True, check=True,
    )
    return {line.split("==")[0].strip().lower()
            for line in result.stdout.splitlines() if "==" in line}


def main():
    installed = _frozen()
    kept = []
    for line in RUNTIME.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            kept.append(line)
            continue
        name = line.split("==")[0].strip().lower()
        if name in installed:
            kept.append(line)
        else:
            print(f"skipping {line!r}: not installed in this environment")
    RUNTIME.write_text("\n".join(kept) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
