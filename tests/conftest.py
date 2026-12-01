"""
Layer 0: deterministic tests. No API calls, no network, no API key needed.

Everything runs against the frozen fixtures in evals/fixtures/ so results
don't change when the live catalog picks up web-searched cards.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from evals.env import freeze_data  # noqa: E402

freeze_data()
