"""Pin the current environment's packages into requirements.txt."""

import subprocess
import sys
from pathlib import Path

requirements = Path(__file__).resolve().parent / "requirements.txt"

with requirements.open("w", encoding="utf-8") as out:
    subprocess.run(
        [sys.executable, "-m", "pip", "freeze"],
        stdout=out,
        check=True,
    )
