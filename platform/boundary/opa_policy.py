"""Load the verified policy into this boundary's own OPA, and confirm OPA serves exactly those bytes (fabric G1b).

The gate hands over the policy files it verified from the bundle. This module makes OPA hold exactly those files: it
replaces any that differ, deletes any the bundle no longer carries, then reads OPA back and compares every byte. A
mismatch after the write is a failure, so the boundary stops serving rather than serve something else. The OPA's
authorization policy (system.authz, loaded from the boundary's own mount) is not part of the domain policy and is left
alone.

The admin token is used for this and for nothing else. OPA runs in this boundary's network namespace and listens on
loopback only, so nothing outside the boundary can reach it.
"""

import time
from typing import Callable, Dict, Optional

import httpx

from fabric.gate import PolicyNotConfirmed
from governance.opa_auth import admin_headers

AUTHZ_SUFFIX = "authz.rego"  # the OPA authorization policy, loaded from the boundary's auth mount, not the domain policy


class OpaPolicySync:
    def __init__(self, base: str, *, attempts: int = 3, pause: float = 2.0,
                 transport: Optional[httpx.BaseTransport] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.base = base.rstrip("/")
        self.attempts = attempts
        self.pause = pause
        self.transport = transport
        self.sleep = sleep

    def __call__(self, files: Dict[str, bytes]) -> None:
        """Make OPA serve exactly `files` (id -> bytes), or raise PolicyNotConfirmed. Retries cover OPA still starting."""
        last: Optional[Exception] = None
        for attempt in range(self.attempts):
            try:
                self._sync_once(files)
                return
            except (httpx.HTTPError, PolicyNotConfirmed) as exc:
                last = exc
                if attempt + 1 < self.attempts:
                    self.sleep(self.pause)
        raise PolicyNotConfirmed(f"OPA does not serve the verified policy: {last}") from last

    def _sync_once(self, files: Dict[str, bytes]) -> None:
        expected = {}
        for path, data in files.items():
            try:
                expected[path] = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PolicyNotConfirmed(f"policy file {path} is not UTF-8") from exc
        with httpx.Client(timeout=5.0, transport=self.transport, headers=admin_headers()) as client:
            current = self._listed(client)
            for pid in sorted(expected):
                if current.get(pid) != expected[pid]:
                    self._check(client.put(f"{self.base}/v1/policies/{pid}", content=files[pid],
                                           headers={"Content-Type": "text/plain"}), f"load {pid}")
            for pid in sorted(current):
                if pid not in expected:
                    self._check(client.delete(f"{self.base}/v1/policies/{pid}"), f"remove {pid}")
            if self._listed(client) != expected:
                raise PolicyNotConfirmed("OPA serves different policy than the verified bundle")

    def _listed(self, client: httpx.Client) -> Dict[str, str]:
        response = client.get(f"{self.base}/v1/policies")
        self._check(response, "list policies")
        result = response.json()["result"]
        return {p["id"]: p["raw"] for p in result if not p["id"].endswith(AUTHZ_SUFFIX)}

    @staticmethod
    def _check(response: httpx.Response, action: str) -> None:
        if response.status_code != 200:
            raise PolicyNotConfirmed(f"OPA refused to {action}: HTTP {response.status_code}")
