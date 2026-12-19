import sys
from pathlib import Path

# Integration scenarios reuse fixtures that live beside the unit tests
# (for example ``test_token_streaming.sse_response``). Make that folder
# importable when this directory is collected on its own.
_UNIT_DIR = Path(__file__).resolve().parents[1] / "unit"
if str(_UNIT_DIR) not in sys.path:
    sys.path.insert(0, str(_UNIT_DIR))
