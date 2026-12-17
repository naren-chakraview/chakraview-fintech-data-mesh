"""The bearer token a boundary presents to its own OPA (fabric G1).

OPA_TOKEN_FILE names a JSON file with {"decision": ..., "admin": ...} (written by tools/dev-keys/make_opa_auth.py and
mounted read-only into the boundary). Decisions send the decision token. Policy loads send the admin token. With no file
configured, no header is sent, which is the in-process test harness's OPA without authentication.
"""

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Dict


@lru_cache(maxsize=4)
def _tokens(path: str) -> Dict[str, str]:
    return json.loads(Path(path).read_text())


def _bearer(role: str) -> Dict[str, str]:
    path = os.getenv("OPA_TOKEN_FILE")
    if not path:
        return {}
    return {"Authorization": f"Bearer {_tokens(path)[role]}"}


def decision_headers() -> Dict[str, str]:
    """Headers for a decision or masking call: the decision token only."""
    return _bearer("decision")


def admin_headers() -> Dict[str, str]:
    """Headers for loading or inspecting policies: the admin token only."""
    return _bearer("admin")
