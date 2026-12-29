"""pytest entry point for the Node.js jwt service: the tests are in tests/node/jwt.test.js."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

NODE_DIR = Path(__file__).parent / "node"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_jwt_node_suite():
    if not (NODE_DIR / "node_modules" / "jose").exists():
        subprocess.run(["npm", "install", "--no-audit", "--no-fund"], cwd=NODE_DIR, check=True)
    env = dict(os.environ)
    env.pop("AWS_ENDPOINT_URL", None)
    env.setdefault("PYTHON", sys.executable)
    proc = subprocess.run(["node", "--test", "jwt.test.js"], cwd=NODE_DIR, env=env,
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout[-20000:] + proc.stderr[-5000:]
