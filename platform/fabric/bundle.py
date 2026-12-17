"""Build the governance bundle: collect the sources, write the manifest, sign it with the fabric key.

Secrets never enter the bundle. Only public keys from the trust configuration are copied, and the agent registry
holds no bootstrap tokens. `collect` is the one place that decides what the bundle carries.
"""

import base64
import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .catalog import build_catalog
from .packages import DEFAULT_PACKAGES, load_package_files, policy_files

DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]

BUNDLE_FORMAT = "fabric-governance-bundle/v1"
SIGNATURE_ALGORITHM = "Ed25519"
FABRIC_DIR = Path(__file__).resolve().parent

# Identity-library parameters the boundaries need. Never the HMAC key that mints customer IRIs: that stays with the
# boundary that mints (FINTECH_IRI_KEY), and the bundle carries only the rule it follows.
IDENTITY_PARAMS = {
    "idp_issuer": "http://dev-idp:8090",
    "audience": "data-mesh",
    "principal_claim": "sub",
    "customer_iri": {"rule": "hmac-sha256(normalize(email) + '|' + normalize(kyc_id))", "key_in_bundle": False},
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _core_version(core_ttl: str) -> str:
    match = re.search(r'owl:versionInfo\s+"([^"]+)"', core_ttl)
    if not match:
        raise ValueError("the core ontology has no owl:versionInfo")
    return match.group(1)


def collect(repo: Path) -> Dict[str, bytes]:
    """Every file the bundle carries, keyed by its path inside the bundle (always with forward slashes)."""
    repo = Path(repo)
    files: Dict[str, bytes] = dict(policy_files(repo))  # guardrails, and each domain's Rego and contracts

    core = (repo / "semantics/core/fintech-core.ttl").read_text()
    files["ontology/fintech-core.ttl"] = core.encode()
    for path in sorted((repo / "semantics/shapes").glob("*.ttl")):
        files[f"ontology/shapes/{path.name}"] = path.read_bytes()
    files["ontology/version.json"] = (json.dumps({"core": _core_version(core)}, sort_keys=True) + "\n").encode()

    files["identity/params.json"] = (json.dumps(IDENTITY_PARAMS, sort_keys=True) + "\n").encode()

    trust = repo / "platform/lineage/trust-config"
    files["trust/producers.json"] = (trust / "producers.json").read_bytes()
    for path in sorted(trust.glob("*.pub")):  # public keys only; never a .key file
        files[f"trust/{path.name}"] = path.read_bytes()

    files["delegation/agents.json"] = (FABRIC_DIR / "config/agents.json").read_bytes()
    files["catalog/products.json"] = (json.dumps(build_catalog(repo), sort_keys=True, indent=2) + "\n").encode()
    # The gateways boundaries accept delegated tokens from, with their public keys (make trust-keys writes it).
    gateways = repo / "tools/dev-gateway/out/gateways.json"
    if not gateways.exists():
        raise FileNotFoundError(f"{gateways} is missing: run `make trust-keys` first")
    files["delegation/gateways.json"] = gateways.read_bytes()

    # The signed policy packages (F3): each owner's signature over its own files. Run `make fabric-sign` first.
    for name in ["platform"] + sorted(d for d in DOMAINS):
        files.update(load_package_files(DEFAULT_PACKAGES, name))
    return files


def build_manifest(files: Dict[str, bytes], revision: int, issued_at: str) -> dict:
    return {
        "format": BUNDLE_FORMAT,
        "revision": revision,
        "issued_at": issued_at,
        "signature_algorithm": SIGNATURE_ALGORITHM,
        "files": {path: {"sha256": _sha256(data), "size": len(data)} for path, data in sorted(files.items())},
    }


def canonical(manifest: dict) -> bytes:
    """The exact bytes that are signed and stored as manifest.json."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def load_private_key(pem: bytes) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("the fabric signing key must be Ed25519")
    return key


def next_revision(out_dir: Path) -> int:
    """One more than the revision already published in out_dir, so revisions only ever increase."""
    manifest = Path(out_dir) / "manifest.json"
    if not manifest.exists():
        return 1
    return int(json.loads(manifest.read_text())["revision"]) + 1


def write_bundle(out_dir: Path, files: Dict[str, bytes], private_key: Ed25519PrivateKey, *,
                 revision: Optional[int] = None, issued_at: Optional[str] = None) -> dict:
    """Write the bundle into out_dir, replacing the previous one in a single rename. Returns the manifest."""
    out_dir = Path(out_dir)
    revision = next_revision(out_dir) if revision is None else revision
    issued_at = issued_at or datetime.now(timezone.utc).isoformat()
    manifest = build_manifest(files, revision, issued_at)
    manifest_bytes = canonical(manifest)
    signature = base64.b64encode(private_key.sign(manifest_bytes)).decode() + "\n"

    staging = out_dir.with_name(out_dir.name + ".staging")
    shutil.rmtree(staging, ignore_errors=True)
    for path, data in files.items():
        target = staging / "files" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (staging / "manifest.json").write_bytes(manifest_bytes)
    (staging / "manifest.sig").write_text(signature)

    shutil.rmtree(out_dir, ignore_errors=True)
    staging.rename(out_dir)
    return manifest
