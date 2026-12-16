"""Shared plumbing for the fabric demos (fabric F7): the fabric key, a bundle published into a temp directory, output.

The demos publish into temporary directories, so they never change the repository's published bundle. They need the
dev keys: run `make trust-keys` and `make fabric-sign` first (CI does).
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
for entry in (REPO, REPO / "platform", HERE):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

# Demo-only value. Real runs set their own.
os.environ.setdefault("FINTECH_IRI_KEY", "demo-only-key-not-for-production")

from cryptography.hazmat.primitives import serialization  # noqa: E402

from fabric.bundle import collect, write_bundle  # noqa: E402

KEYS = REPO / "platform/fabric/keys"
ANCHORS = KEYS / "anchors"


def section(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


def show(label: str, value) -> None:
    print(f"  {label:<26} {value}")


def ok(claim: str) -> None:
    print(f"  [ok] {claim}")


def fabric_key():
    return serialization.load_pem_private_key((KEYS / "fabric.key").read_bytes(), password=None)


def publish(root: Path, files=None, revision=None) -> Path:
    """Publish a bundle (the repo policy unless `files` is given) into root/bundle, signed by the fabric key."""
    write_bundle(Path(root) / "bundle", collect(REPO) if files is None else files, fabric_key(), revision=revision)
    return Path(root) / "bundle"


def gate(bundle: Path, state: Path, domain: str = "risk-compliance"):
    from fabric.gate import FabricGate

    return FabricGate(bundle_dir=bundle, anchors_dir=ANCHORS, state_dir=state, domain=domain, policy_root=REPO)
