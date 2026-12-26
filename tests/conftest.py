import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "privacy"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Never touch a developer's real ~/.dfcode or login during tests.
os.environ["DFCODE_HOME"] = tempfile.mkdtemp(prefix="dfcode-tests-")
