"""Boundary-side governance bundle: admission at startup, pulls while serving, outages and status (fabric F4).

Verification is the same for every path. A bundle is admitted or activated only after all of this holds:
- the fabric signature and every file digest verify, and every domain and platform package verifies under its
  pinned key;
- the boundary's own copy of the policy it loads (its guardrails and its own domain's policy) is the verified bytes.

Rollback rule, stated plainly:
- At startup (admit), a bundle at the revision the boundary last ran is admitted again when its manifest digest is the
  same (a restart). A lower revision is refused, and the same revision with different content is refused.
- On a pull (pull), a bundle is activated only when its revision is HIGHER than the running one. A lower revision is
  refused. An equal revision is never activated: with the same digest it is the running bundle, so the pull only
  confirms it; with different content it is a rewrite, and it is refused.

Activation is atomic. The new state is built and verified in full, then one assignment makes it the running state. A
request reads the running state once, so it sees the old bundle or the new one, never a mix.

Outage. When a pull finds the source absent (the fabric is down) or invalid, the boundary keeps enforcing with the last
good bundle. It never fails open. `fabric_unreachable_since` is the time the current outage began and is cleared by the
next good pull. A refusal for rollback or local drift is recorded in `last_refusal` but does not start an outage: the
fabric is reachable there, and it is not delivering a newer bundle. A boundary without a verified bundle does not start.

Max staleness (FABRIC_MAX_STALENESS_SECONDS) is OFF by default. Unset, a boundary keeps enforcing its last good bundle
indefinitely through an outage. The trade-off: rules revoked or changed by the fabric during the outage are not
enforced here until the fabric is reachable again. When set, data reads are refused with 503 and no rows once the last
confirmed good bundle is older than the limit. That is fail closed: reads stop rather than run on rules that may be
stale. It trades read availability for freshness. Writes are not gated by this limit (residual).

Status (`status()`, served on the admin listener and written to FABRIC_STATUS_DIR) reports what runs, what the source
publishes (drift), the pull times, the outage and the last refusal.
"""

import asyncio
import json
import os
import shutil
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from .bundle import _sha256
from .core import CORE_ONTOLOGY, CORE_PREFIX, IDENTITY_PATH, SHAPES_DIR, identity_params_bytes, version_bytes
from .packages import PackageError, anchors_from_dir, contracts, load_anchor, package_prefix, verify_packages
from .verify import BundleError, load_bundle

STATE_NAME = "admitted.json"
CACHE_NAME = "bundle"
DEFAULT_PULL_INTERVAL_SECONDS = 60.0


class BundleRefused(Exception):
    """The bundle cannot be admitted or activated: it fails verification, rolls back, or differs from this boundary's
    policy. `revision` is the revision the refused bundle claims, when it could be read."""

    def __init__(self, message: str, revision: Optional[int] = None):
        super().__init__(message)
        self.revision = revision


class SourceAbsent(BundleRefused):
    """No bundle at the source: the fabric is down, or has published nothing."""


class RollbackRefused(BundleRefused):
    """A revision lower than the running one, or the running revision with different content."""


class PolicyNotConfirmed(Exception):
    """OPA does not serve exactly the verified policy. The boundary must not serve data until it does (fabric G1b)."""


PolicySync = Callable[[Dict[str, bytes]], None]  # loads the given policy files into OPA; raises PolicyNotConfirmed


class LocalDrift(BundleRefused):
    """The boundary's own copy of its policy differs from the verified bundle."""


@dataclass(frozen=True)
class Admitted:
    revision: int
    manifest_sha256: str
    source: str  # "source" (the published bundle) or "cache" (the last verified copy, the fabric being unavailable)
    domain: str
    confirmed_at: str  # ISO time the fabric last confirmed this bundle (a good pull, or the last good admission)
    files: Dict[str, str] = field(repr=False)  # path -> sha256, as the admitted manifest lists them
    # name -> {"sequence", "sha256" of its PACKAGE.json}: each owner's signed package in this bundle (fabric G2)
    packages: Dict[str, dict] = field(default_factory=dict, repr=False)

    def identity(self) -> dict:
        return {"revision": self.revision, "manifest_sha256": self.manifest_sha256}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class FabricGate:
    def __init__(self, *, bundle_dir: Path, anchors_dir: Path, state_dir: Path, domain: str, policy_root: Path,
                 status_dir: Optional[Path] = None, max_staleness_seconds: Optional[float] = None,
                 policy_sync: Optional[PolicySync] = None, trust_dir: Optional[Path] = None,
                 delegation_dir: Optional[Path] = None, expected_identity: Optional[dict] = None):
        self.bundle_dir = Path(bundle_dir)
        self.anchors_dir = Path(anchors_dir)
        self.state_dir = Path(state_dir)
        self.cache_dir = self.state_dir / CACHE_NAME
        self.domain = domain
        self.policy_root = Path(policy_root)
        self.status_dir = Path(status_dir) if status_dir else None
        self.max_staleness_seconds = max_staleness_seconds
        self.policy_sync = policy_sync
        # The mounted trust the boundary verifies with (LINEAGE_TRUST_DIR) and the gateways it accepts from
        # (DELEGATION_TRUST_DIR). The bundle carries the same files; a difference is refused (fabric G3).
        self.trust_dir = Path(trust_dir) if trust_dir else self.policy_root / "platform/lineage/trust-config"
        self.delegation_dir = Path(delegation_dir) if delegation_dir else self.policy_root / "tools/dev-gateway/out"
        # The identity parameters this boundary runs with (its IdP issuer and audience). None: not compared (fabric G5).
        self.expected_identity = expected_identity
        # Without a policy_sync (tests, the in-process harness) there is no OPA to confirm; the boundary always attaches one.
        self.policy_confirmed = policy_sync is None
        self._active: Optional[Admitted] = None
        self._active_policy: Dict[str, bytes] = {}
        self.last_pull_at: Optional[str] = None
        self.fabric_unreachable_since: Optional[str] = None
        self.last_refusal: Optional[dict] = None

    def active_policy(self) -> Dict[str, bytes]:
        """The verified policy bytes the running bundle carries for this boundary (what OPA is serving)."""
        return dict(self._active_policy)

    @property
    def admitted(self) -> Optional[Admitted]:
        """The running bundle. Read it once per request: it is replaced as a whole, never edited in place."""
        return self._active

    # --- startup -------------------------------------------------------------------------------------------------

    def admit(self, now: Optional[datetime] = None) -> Admitted:
        """Startup. Admit the source if it verifies; with the source absent, admit the verified copy kept from the last
        good admission. A source that is present but invalid refuses startup, even when a copy exists."""
        now = now or _now()
        now_iso = now.isoformat()
        last = self._last_state()
        try:
            if (self.bundle_dir / "manifest.json").exists():
                candidate, root, policy = self._load(self.bundle_dir, "source", now_iso)
                self._order(candidate, last)
                self._activate(candidate, root, policy)
            elif (self.cache_dir / "manifest.json").exists():
                confirmed = last["confirmed_at"] if last and "confirmed_at" in last else now_iso
                candidate, root, policy = self._load(self.cache_dir, "cache", confirmed)
                self._order(candidate, last)
                self._apply_policy(policy)
                self._active = candidate
                self._mark_unreachable(now_iso)
            else:
                raise SourceAbsent(f"no governance bundle at {self.bundle_dir} and no verified copy to fall back on")
        except PolicyNotConfirmed as exc:  # the boundary does not start with OPA serving something else
            raise BundleRefused(str(exc)) from exc
        self.last_pull_at = now_iso
        self._write_status()
        return self._active

    # --- pulling -------------------------------------------------------------------------------------------------

    def pull(self, now: Optional[datetime] = None) -> str:
        """One pull from the source. Returns "activated" (a newer verified bundle is now running), "unchanged" (the
        running bundle is confirmed), "refused" (the source delivered a bundle that was not activated) or
        "unreachable" (the source is absent). Never raises for an ordinary failure, and never changes the running
        bundle unless a newer one verified in full. Every pull also makes OPA serve the running policy again if it has
        drifted, for example after an OPA restart."""
        now = now or _now()
        now_iso = now.isoformat()
        self.last_pull_at = now_iso
        result = self._pull_once(now_iso)
        self._reconfirm(now_iso)
        self._write_status()
        return result

    def _pull_once(self, now_iso: str) -> str:
        try:
            candidate, root, policy = self._load(self.bundle_dir, "source", now_iso)
            outcome = self._order(candidate, self._last_state())
        except SourceAbsent as exc:
            self._mark_unreachable(now_iso)
            self._refuse(now_iso, exc)
            return "unreachable"
        except (RollbackRefused, LocalDrift) as exc:  # reachable, but not a bundle this boundary may run
            self._refuse(now_iso, exc)
            return "refused"
        except BundleRefused as exc:  # present but invalid: the fabric is not delivering a usable bundle
            self._mark_unreachable(now_iso)
            self._refuse(now_iso, exc)
            return "refused"

        if outcome == "newer":
            try:
                self._activate(candidate, root, policy)
            except PolicyNotConfirmed as exc:  # OPA would not serve the candidate: keep the running bundle
                self._refuse(now_iso, BundleRefused(str(exc), revision=candidate.revision))
                return "refused"
            result = "activated"
        else:
            self._active = replace(candidate, source="source", confirmed_at=now_iso)
            self._record(self._active)
            result = "unchanged"
        self.fabric_unreachable_since = None
        return result

    def _reconfirm(self, now_iso: str) -> None:
        """Make OPA serve the running bundle's policy. Never raises; a failure stops the boundary serving data."""
        if self._active is None or self.policy_sync is None:
            return
        try:
            self.policy_sync(self._active_policy)
            self.policy_confirmed = True
        except PolicyNotConfirmed as exc:
            self.policy_confirmed = False
            self.last_refusal = {"at": now_iso, "revision": self._active.revision, "reason": str(exc)}

    def record_failure(self, now: datetime, reason: str) -> None:
        """An unexpected failure during a pull: no good bundle was confirmed, so it counts as an outage."""
        self._mark_unreachable(now.isoformat())
        self.last_refusal = {"at": now.isoformat(), "revision": None, "reason": reason}
        self._write_status()

    # --- verification and activation -----------------------------------------------------------------------------

    def _load(self, root: Path, source: str, confirmed_at: str) -> Tuple[Admitted, Path, Dict[str, bytes]]:
        if not (root / "manifest.json").exists():
            raise SourceAbsent(f"no governance bundle at {root}")
        try:
            manifest, contents = load_bundle(root, self._fabric_key())
            pinned = {name: key for name, key in anchors_from_dir(self.anchors_dir).items() if name != "fabric"}
            verified = verify_packages(contents, pinned)
        except (BundleError, PackageError) as exc:
            raise BundleRefused(f"{source} bundle refused: {exc}") from exc
        revision = manifest["revision"]
        candidate = Admitted(
            revision=revision,
            manifest_sha256=_sha256((root / "manifest.json").read_bytes()),  # the signed bytes, as stored
            source=source,
            domain=self.domain,
            confirmed_at=confirmed_at,
            files={path: meta["sha256"] for path, meta in manifest["files"].items()},
            packages={
                name: {"sequence": int(package.get("sequence", 0)),
                       "sha256": _sha256(contents[f"{package_prefix(name)}PACKAGE.json"])}
                for name, package in verified.items()
            },
        )
        try:
            self._refuse_local_drift(contents)
        except LocalDrift as exc:
            exc.revision = revision
            raise
        return candidate, root, self._policy_files(contents)

    def _policy_files(self, contents: Dict[str, bytes]) -> Dict[str, bytes]:
        """The policy OPA must serve for this boundary: the platform guardrails and its own domain's rules, taken from the
        verified bytes. Tests are not policy; other domains' packages are not this boundary's."""
        own = f"domains/{self.domain}/policy/"
        return {
            path: data for path, data in contents.items()
            if path.endswith(".rego") and not path.endswith("_test.rego")
            and (path.startswith("guardrails/") or path.startswith(own))
        }

    def _apply_policy(self, policy: Dict[str, bytes]) -> None:
        """Make OPA serve exactly this policy, or raise. The running policy is only replaced once OPA confirms it."""
        if self.policy_sync is None:
            self._active_policy = policy
            return
        try:
            self.policy_sync(policy)
        except PolicyNotConfirmed:
            self.policy_confirmed = False
            raise
        self._active_policy = policy
        self.policy_confirmed = True

    def _order(self, candidate: Admitted, last: Optional[dict]) -> str:
        """Compare the candidate with the running revision. Returns "newer", or "same" when the digest is the same."""
        self._check_package_sequences(candidate, (last or {}).get("packages", {}))
        if last is None or candidate.revision > last["revision"]:
            return "newer"
        if candidate.revision < last["revision"]:
            raise RollbackRefused(
                f"rollback refused: revision {candidate.revision} is older than the admitted {last['revision']}",
                revision=candidate.revision)
        if candidate.manifest_sha256 == last["manifest_sha256"]:
            return "same"
        raise RollbackRefused(
            f"revision {candidate.revision} was admitted with different content: refusing a rewritten bundle",
            revision=candidate.revision)

    @staticmethod
    def _check_package_sequences(candidate: Admitted, marks: Dict[str, dict]) -> None:
        """An owner's package never goes back, even inside a newer bundle (fabric G2). A lower sequence than the one this
        boundary admitted is refused. The same sequence with different bytes is refused too: the owner signed two things
        under one number."""
        for name, mark in sorted(marks.items()):
            now = candidate.packages.get(name)
            if now is None:
                continue  # a package the bundle does not carry is not a rollback; the anchors keep every owner present
            if now["sequence"] < mark["sequence"]:
                raise RollbackRefused(
                    f"{name}: package sequence {now['sequence']} is older than the admitted {mark['sequence']}",
                    revision=candidate.revision)
            if now["sequence"] == mark["sequence"] and now["sha256"] != mark["sha256"]:
                raise RollbackRefused(
                    f"{name}: package sequence {now['sequence']} was admitted with different content",
                    revision=candidate.revision)

    def _activate(self, candidate: Admitted, root: Path, policy: Dict[str, bytes]) -> None:
        """Make the candidate the running bundle: OPA first, then the copy, the record, and the swap in one assignment."""
        self._apply_policy(policy)
        if candidate.source == "source":
            self._keep_verified_copy(root)
        self._record(candidate)
        self._active = candidate

    def _fabric_key(self):
        try:
            return load_anchor(self.anchors_dir / "fabric.pub")
        except (OSError, ValueError) as exc:
            raise BundleRefused(f"the fabric anchor is missing or unreadable in {self.anchors_dir}") from exc

    def _last_state(self) -> Optional[dict]:
        path = self.state_dir / STATE_NAME
        return json.loads(path.read_text()) if path.exists() else None

    def _record(self, admitted: Admitted) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        # The high-water marks: the checks have already refused any lower sequence, so the candidate's values are the max.
        marks = {**(self._last_state() or {}).get("packages", {}), **admitted.packages}
        _atomic_write(self.state_dir / STATE_NAME, json.dumps({
            "revision": admitted.revision, "manifest_sha256": admitted.manifest_sha256,
            "confirmed_at": admitted.confirmed_at, "packages": marks,
        }, sort_keys=True).encode())

    def _keep_verified_copy(self, root: Path) -> None:
        staging = self.cache_dir.with_name(CACHE_NAME + ".staging")
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(root, staging)
        shutil.rmtree(self.cache_dir, ignore_errors=True)
        staging.rename(self.cache_dir)

    def _refuse_local_drift(self, contents: Dict[str, bytes]) -> None:
        """What this boundary reads from its own image or mounts must be the verified bytes: its contracts, the trust it
        verifies lineage with, and the gateways it accepts. Its rules are OPA's, loaded from the bundle (fabric G1b, G3)."""
        for path, data in contents.items():
            local = self._local_copy(path)
            if local is None:
                continue
            if local() != data:
                raise LocalDrift(f"this boundary's copy of {path} differs from the verified bundle")
        # The shapes a boundary validates against are the bundle's exactly: an extra local shape changes what is enforced.
        bundled = {path.rsplit("/", 1)[1] for path in contents if path.startswith("ontology/shapes/")}
        local_shapes = {path.name for path in (self.policy_root / SHAPES_DIR).glob("*.ttl")}
        if bundled and local_shapes != bundled:
            extra = sorted(local_shapes - bundled) or sorted(bundled - local_shapes)
            raise LocalDrift(f"this boundary's shapes differ from the verified bundle: {extra[0]}")

    def _local_copy(self, path: str):
        """A callable returning the local bytes for a bundle path this boundary still reads from its own image, or None.

        Rules (.rego) are not here: OPA loads the verified bytes, so the image copy plays no part in what is enforced
        (fabric G1b). The contracts are: the boundary's code reads its own domain's product fields from the image, so a
        contract the bundle changed is refused until the image matches it. The trust and the gateways are compared with
        the mounts the boundary reads (fabric G3): a bundle that changes them is refused until the mounts change too.
        The shared core, its shapes and its identity parameters are compared as well (fabric G5).
        """
        if path.endswith(("/PACKAGE.json", "/PACKAGE.sig")):
            return None  # the owner's signature files: they are verified, not compared to a local copy
        own = f"domains/{self.domain}/"
        if path == f"{own}contracts.json":
            return lambda: contracts(self.policy_root, self.domain)
        if path.startswith("trust/"):  # the producer keys and the trust index the boundary verifies lineage with
            return self._mounted(self.trust_dir / path[len("trust/"):])
        if path == "delegation/gateways.json":  # the gateways the boundary accepts delegated calls from
            return self._mounted(self.delegation_dir / "gateways.json")
        if path.startswith(CORE_PREFIX):
            return self._core_copy(path)
        return None

    def _core_copy(self, path: str):
        """The shared core as this boundary's image carries it (fabric G5): the ontology, the version derived from it, the
        shapes, and the identity parameters it runs with."""
        if path == "ontology/fintech-core.ttl":
            return self._mounted(self.policy_root / CORE_ONTOLOGY)
        if path == "ontology/version.json":
            target = self.policy_root / CORE_ONTOLOGY
            return (lambda: version_bytes(target.read_text())) if target.exists() else (lambda: b"")
        if path.startswith("ontology/shapes/"):
            return self._mounted(self.policy_root / SHAPES_DIR / path[len("ontology/shapes/"):])
        if path == IDENTITY_PATH and self.expected_identity is not None:
            expected = identity_params_bytes(self.expected_identity)
            return lambda: expected
        return None

    @staticmethod
    def _mounted(target: Path):
        return target.read_bytes if target.exists() else (lambda: b"")

    def _mark_unreachable(self, now_iso: str) -> None:
        if self.fabric_unreachable_since is None:
            self.fabric_unreachable_since = now_iso

    def _refuse(self, now_iso: str, exc: BundleRefused) -> None:
        self.last_refusal = {"at": now_iso, "revision": exc.revision, "reason": str(exc)}

    # --- staleness -----------------------------------------------------------------------------------------------

    def is_stale(self, now: Optional[datetime] = None) -> bool:
        """True only when a max staleness is set and the last confirmed bundle is older than it. Off by default."""
        if self.max_staleness_seconds is None or self._active is None:
            return False
        confirmed = datetime.fromisoformat(self._active.confirmed_at)
        return ((now or _now()) - confirmed).total_seconds() > self.max_staleness_seconds

    # --- reporting -----------------------------------------------------------------------------------------------

    def status(self) -> dict:
        """What this boundary enforces, and what the fabric currently publishes (drift). Never raises."""
        if self._active is None:
            return {"domain": self.domain, "enforcing": None, "published": None, "drift": ["not admitted"],
                    "last_pull_at": self.last_pull_at, "fabric_unreachable_since": self.fabric_unreachable_since,
                    "last_refusal": self.last_refusal, "stale": False}
        enforcing = {**self._active.identity(), "source": self._active.source,
                     "confirmed_at": self._active.confirmed_at}
        published, changed = self._published()
        drift = []
        if published and "revision" in published:
            if published["revision"] > self._active.revision:
                drift.append(f"revision {published['revision']} is published but not enforced: "
                             "the next pull adopts it")
            if changed:
                drift.append(f"{len(changed)} file(s) differ from what is enforced: {sorted(changed)[:5]}")
        return {"domain": self.domain, "enforcing": enforcing, "published": published, "drift": drift,
                "last_pull_at": self.last_pull_at, "fabric_unreachable_since": self.fabric_unreachable_since,
                "last_refusal": self.last_refusal, "stale": self.is_stale(),
                "max_staleness_seconds": self.max_staleness_seconds, "policy_confirmed": self.policy_confirmed}

    def write_status(self) -> None:
        """Write the status file for the fabric's drift aggregator (no-op without FABRIC_STATUS_DIR)."""
        self._write_status()

    def _write_status(self) -> None:
        if self.status_dir is None:
            return
        _atomic_write(self.status_dir / f"{self.domain}.json",
                      (json.dumps(self.status(), indent=2, sort_keys=True) + "\n").encode())

    def _published(self):
        if not (self.bundle_dir / "manifest.json").exists():
            return {"unavailable": "no bundle at the source (the fabric may be down)"}, set()
        try:
            manifest, _ = load_bundle(self.bundle_dir, self._fabric_key())
        except (BundleError, BundleRefused) as exc:
            return {"unavailable": f"the published bundle does not verify: {exc}"}, set()
        current = {path: meta["sha256"] for path, meta in manifest["files"].items()}
        admitted = self._active.files
        changed = {p for p in set(current) | set(admitted) if current.get(p) != admitted.get(p)}
        return {"revision": manifest["revision"]}, changed


def pull_interval_from_env(value: Optional[str] = None) -> float:
    raw = value if value is not None else os.getenv("FABRIC_PULL_INTERVAL_SECONDS")
    seconds = float(raw) if raw else DEFAULT_PULL_INTERVAL_SECONDS
    if seconds <= 0:
        raise ValueError("FABRIC_PULL_INTERVAL_SECONDS must be positive")
    return seconds


def max_staleness_from_env(value: Optional[str] = None) -> Optional[float]:
    raw = value if value is not None else os.getenv("FABRIC_MAX_STALENESS_SECONDS")
    if not raw:
        return None  # off by default: a boundary keeps enforcing through an outage
    seconds = float(raw)
    if seconds <= 0:
        raise ValueError("FABRIC_MAX_STALENESS_SECONDS must be positive when set")
    return seconds


async def run_pulls(gate: FabricGate, interval_seconds: float, clock=_now) -> None:
    """Pull on an interval for as long as the boundary serves. A failed pull never stops the loop or the enforcement."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            gate.pull(clock())
        except Exception as exc:  # any unexpected failure is recorded as an outage; the next pull tries again
            gate.record_failure(clock(), f"pull failed: {exc}")
