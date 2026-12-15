"""Compile every tracked Python file without writing bytecode."""

import os
import subprocess
from pathlib import Path

for name in subprocess.check_output(["git", "ls-files", "-z", "--", "*.py"]).split(b"\0"):
    if name:
        path = Path(os.fsdecode(name))
        compile(path.read_bytes(), str(path), "exec")
