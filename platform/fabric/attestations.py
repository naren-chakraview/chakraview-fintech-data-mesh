"""Verify the producers' attestations with public trust only (fabric F5).

The fabric reads the attestation directory and the producer trust configuration, both of which hold public material. It
verifies each product's served snapshot against its attestation, and it cannot create one: it holds no producer key.
"""

import hashlib
from pathlib import Path
from typing import Dict

from lineage.trust import load_trust, verify_product


def report(attestation_dir: Path, trust_dir: Path, snapshots: Dict[str, bytes]) -> Dict[str, bool]:
    """product id -> True if its attestation verifies for the snapshot served, False otherwise."""
    trust = load_trust(Path(trust_dir))
    return {product: verify_product(product, snapshot, Path(attestation_dir), trust)
            for product, snapshot in sorted(snapshots.items())}


def index_attestations(log, attestation_dir: Path, trust_dir: Path, snapshots: Dict[str, bytes]) -> Dict[str, str]:
    """Record each product's attestation check in the evidence log: "verified", or "rejected" for a forged, changed or
    missing attestation. One entry per (product, snapshot, attestation file), so a re-run adds nothing new. Returns
    product -> outcome."""
    verdicts = report(attestation_dir, trust_dir, snapshots)
    outcomes: Dict[str, str] = {}
    for product, snapshot in snapshots.items():
        path = Path(attestation_dir) / f"{product}.dsse.json"
        envelope_sha = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
        snapshot_sha = hashlib.sha256(snapshot).hexdigest()
        outcome = "verified" if verdicts[product] else "rejected"
        log.add_once(f"attestation:{product}:{snapshot_sha}:{envelope_sha}", {
            "action": "attestation", "product": product, "outcome": outcome,
            "snapshot_sha256": snapshot_sha, "envelope_sha256": envelope_sha,
        })
        outcomes[product] = outcome
    return outcomes
