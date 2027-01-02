"""Plugin Hub tests and shared fixtures."""

from pathlib import Path
import sys

_WEBDAV_RUNTIME = Path(__file__).resolve().parents[1] / "adapters" / "webdav" / "runtime"
if _WEBDAV_RUNTIME.is_dir() and str(_WEBDAV_RUNTIME) not in sys.path:
    sys.path.insert(0, str(_WEBDAV_RUNTIME))
