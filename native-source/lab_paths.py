"""Where the lab lives, shared by the setup and launch scripts."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from native_client import LAB_ROOT  # noqa: E402

BUNDLE_ID = 'local.codex.shapr3d-native-lab'
APP = LAB_ROOT / 'Shapr3D Native Lab.app'
EXECUTABLE = APP / 'Contents/MacOS/Shapr3D'
