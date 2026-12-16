"""Verify the producers' attestations with public trust only (fabric F5).

The fabric reads the attestation directory and the producer trust configuration, both of which hold public material. It
verifies each product's served snapshot against its attestation, and it cannot create one: it holds no producer key.
"""

from pathlib import Path
from typing import Dict

from lineage.trust import load_trust, verify_product


def report(attestation_dir: Path, trust_dir: Path, snapshots: Dict[str, bytes]) -> Dict[str, bool]:
    """product id -> True if its attestation verifies for the snapshot served, False otherwise."""
    trust = load_trust(Path(trust_dir))
    return {product: verify_product(product, snapshot, Path(attestation_dir), trust)
            for product, snapshot in sorted(snapshots.items())}
