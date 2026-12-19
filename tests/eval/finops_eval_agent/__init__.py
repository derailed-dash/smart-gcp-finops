"""ADK eval entrypoint shim exposing `finops_agent.agent` without altering production `__init__.py`."""

import os
import sys

_AGENT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "agent"))
if _AGENT_DIR not in sys.path:
    sys.path.insert(0, _AGENT_DIR)

from finops_agent import agent  # noqa: E402, F401
