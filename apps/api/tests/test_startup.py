"""The backend must explain a missing vidgrab submodule instead of a bare ImportError."""

import subprocess
import sys
from pathlib import Path

API_ROOT = Path(__file__).resolve().parent.parent


def test_missing_vidgrab_exits_with_instructions():
    code = "import sys; sys.modules['vidgrab'] = None; import app.main"
    proc = subprocess.run([sys.executable, "-c", code], cwd=API_ROOT, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "git submodule update --init" in proc.stderr
    assert "pip install ./vidgrab" in proc.stderr
