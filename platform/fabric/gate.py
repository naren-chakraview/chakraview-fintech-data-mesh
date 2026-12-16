"""Boundary-side admission of the governance bundle (fabric F4).

A boundary admits a bundle once, at startup, and enforces what it admitted:
- the fabric signature and every domain and platform package verify against the anchors the boundary pins;
- the revision is not lower than the last one this boundary admitted (no rollback), and the same revision has the same
  content;
- the boundary's own copy of the policy it loads matches the verified bytes for its domain and the platform;
- a bundle source that is absent (the fabric is down) falls back to the last verified copy this boundary kept. A source
  that is present but fails verification is refused and nothing is admitted.

After admission nothing is read from the source on a request, so the boundary keeps enforcing with the fabric down. A
newer bundle takes effect on the next start; `status()` reports when one is published and not yet enforced.

Admission failures raise BundleRefused. The boundary does not start.
"""

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from .bundle import _sha256
from .packages import PackageError, contracts, load_anchor, anchors_from_dir, verify_packages
from .verify import BundleError, load_bundle

STATE_NAME = "admitted.json"
CACHE_NAME = "bundle"


class BundleRefused(Exception):
    """The bundle cannot be admitted: it fails verification, rolls back, or differs from this boundary's policy."""


@dataclass(frozen=True)
class Admitted:
    revision: int
    manifest_sha256: str
    source: str  # "source" (the published bundle) or "cache" (the last verified copy, the fabric being unavailable)
    domain: str
    files: Dict[str, str] = field(repr=False)  # path -> sha256, as the admitted manifest lists them

    def identity(self) -> dict:
        return {"revision": self.revision, "manifest_sha256": self.manifest_sha256}


class FabricGate:
    def __init__(self, *, bundle_dir: Path, anchors_dir: Path, state_dir: Path, domain: str, policy_root: Path):
        self.bundle_dir = Path(bundle_dir)
        self.anchors_dir = Path(anchors_dir)
        self.state_dir = Path(state_dir)
        self.cache_dir = self.state_dir / CACHE_NAME
        self.domain = domain
        self.policy_root = Path(policy_root)
        self.admitted: Optional[Admitted] = None

    # --- admission -----------------------------------------------------------------------------------------------

    def admit(self) -> Admitted:
        fabric_key = self._fabric_key()
        pinned = {name: key for name, key in anchors_from_dir(self.anchors_dir).items() if name != "fabric"}

        if (self.bundle_dir / "manifest.json").exists():
            root, source = self.bundle_dir, "source"
        elif (self.cache_dir / "manifest.json").exists():
            root, source = self.cache_dir, "cache"
        else:
            raise BundleRefused(f"no governance bundle at {self.bundle_dir} and no verified copy to fall back on")

        try:
            manifest, contents = load_bundle(root, fabric_key)
            verify_packages(contents, pinned)
        except (BundleError, PackageError) as exc:
            raise BundleRefused(f"{source} bundle refused: {exc}") from exc

        revision = manifest["revision"]
        digest = _sha256((root / "manifest.json").read_bytes())  # the signed bytes, as stored
        self._refuse_rollback(revision, digest)
        self._refuse_local_drift(contents)

        if source == "source":
            self._keep_verified_copy(root)
        self._record(revision, digest)

        self.admitted = Admitted(
            revision=revision, manifest_sha256=digest, source=source, domain=self.domain,
            files={path: meta["sha256"] for path, meta in manifest["files"].items()},
        )
        return self.admitted

    def _fabric_key(self):
        try:
            return load_anchor(self.anchors_dir / "fabric.pub")
        except (OSError, ValueError) as exc:
            raise BundleRefused(f"the fabric anchor is missing or unreadable in {self.anchors_dir}") from exc

    def _state_path(self) -> Path:
        return self.state_dir / STATE_NAME

    def _refuse_rollback(self, revision: int, digest: str) -> None:
        state = self._state_path()
        if not state.exists():
            return
        last = json.loads(state.read_text())
        if revision < last["revision"]:
            raise BundleRefused(f"rollback refused: revision {revision} is older than the admitted {last['revision']}")
        if revision == last["revision"] and digest != last["manifest_sha256"]:
            raise BundleRefused(f"revision {revision} was admitted with different content: refusing a rewritten bundle")

    def _record(self, revision: int, digest: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._state_path().write_text(json.dumps({"revision": revision, "manifest_sha256": digest}, sort_keys=True))

    def _keep_verified_copy(self, root: Path) -> None:
        staging = self.cache_dir.with_name(CACHE_NAME + ".staging")
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(root, staging)
        shutil.rmtree(self.cache_dir, ignore_errors=True)
        staging.rename(self.cache_dir)

    def _refuse_local_drift(self, contents: Dict[str, bytes]) -> None:
        """The policy this boundary loads must be the verified bytes: guardrails, and its own domain's policy."""
        for path, data in contents.items():
            local = self._local_copy(path)
            if local is None:
                continue
            if local() != data:
                raise BundleRefused(f"this boundary's copy of {path} differs from the verified bundle")

    def _local_copy(self, path: str):
        """A callable returning the local bytes for a bundle path this boundary is responsible for, or None."""
        if path.endswith(("/PACKAGE.json", "/PACKAGE.sig")):
            return None  # the owner's signature files: they are verified, not compared to a local copy
        if path.startswith("guardrails/"):
            target = self.policy_root / "platform/governance/opa-policies" / path[len("guardrails/"):]
            return target.read_bytes if target.exists() else (lambda: b"")
        own = f"domains/{self.domain}/"
        if not path.startswith(own):
            return None
        if path == f"{own}contracts.json":
            return lambda: contracts(self.policy_root, self.domain)
        if path.startswith(f"{own}policy/"):
            target = self.policy_root / "domains" / self.domain / "policy" / path[len(own + "policy/"):]
            return target.read_bytes if target.exists() else (lambda: b"")
        return None

    # --- reporting ------------------------------------------------------------------------------------------------

    def status(self) -> dict:
        """What this boundary enforces, and what the fabric currently publishes (drift). Never raises."""
        if self.admitted is None:
            return {"enforcing": None, "published": None, "drift": ["not admitted"]}
        enforcing = {**self.admitted.identity(), "source": self.admitted.source}
        published, changed = self._published()
        report = {"domain": self.domain, "enforcing": enforcing, "published": published, "drift": []}
        if published and "revision" in published:
            if published["revision"] > self.admitted.revision:
                report["drift"].append(
                    f"revision {published['revision']} is published but not enforced: restart to adopt")
            if changed:
                report["drift"].append(f"{len(changed)} file(s) differ from what is enforced: {sorted(changed)[:5]}")
        return report

    def _published(self):
        if not (self.bundle_dir / "manifest.json").exists():
            return {"unavailable": "no bundle at the source (the fabric may be down)"}, []
        try:
            manifest, _ = load_bundle(self.bundle_dir, self._fabric_key())
        except (BundleError, BundleRefused) as exc:
            return {"unavailable": f"the published bundle does not verify: {exc}"}, []
        current = {path: meta["sha256"] for path, meta in manifest["files"].items()}
        changed = {p for p in set(current) | set(self.admitted.files) if current.get(p) != self.admitted.files.get(p)}
        return {"revision": manifest["revision"]}, changed
