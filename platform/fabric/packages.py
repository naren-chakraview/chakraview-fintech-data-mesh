"""Signed policy packages (fabric F3): each domain signs its own policy, and the platform signs the guardrails.

A package lists, by bundle path, every file under its prefix with a sha256 and size: for a domain, its Rego files and
its contracts.json (the policy-relevant product fields: write kind and mode, subject consent, access policy, the agents
allowed to act on the product, the agent write tiers and the column classifications). The domain's
Ed25519 key signs the manifest. A verifier takes the public keys from pinned anchors (read-only config on the
boundary), never from the bundle, so the fabric cannot swap a domain's key. A file under the prefix that the package
does not list is refused, so the fabric cannot add a rule either.

Signing is done by the owner: `python -m fabric.sign_packages` (dev keys from make trust-keys; production keys sit
with each domain's governance owner).
"""

import base64
import hashlib
import json
from pathlib import Path
from typing import Dict, Optional

from .core import CORE_PREFIX, core_files

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


PACKAGE_FORMAT = "signed-policy-package/v1"
REPO = Path(__file__).resolve().parents[2]
FABRIC_DIR = Path(__file__).resolve().parent
DEFAULT_PACKAGES = FABRIC_DIR / "packages"
DEFAULT_KEYS = FABRIC_DIR / "keys"
PLATFORM = "platform"
CORE = "core"  # the shared core: the ontology, its shapes and the identity parameters (fabric G5), its own steward key


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PackageError(Exception):
    """A signed policy package is missing, unsigned, tampered, or does not cover the files under its prefix."""


def canonical(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def policy_fields(product: dict) -> dict:
    """The policy-relevant fields of one product, as the domain signs them (the contract's entry for the product).

    `allow_agents` (the SPIFFE IDs that may act for a person on this product) and `agent_writes` (whether an agent may
    propose, and which columns it may write directly) must be stated in the YAML: a missing value is refused, not
    defaulted, so the signed contract always says what the domain decided. `classifications` are the per-column
    classes from access_policy.columns.
    """
    name = product.get("name", "?")
    access = product.get("access_policy") or {}
    for key in ("allow_agents", "agent_writes"):
        if key not in product:
            raise PackageError(f"{name}: the product YAML does not state {key}")
    allow_agents = product["allow_agents"]
    agent_writes = product["agent_writes"]
    if not isinstance(allow_agents, list) or not all(isinstance(a, str) for a in allow_agents):
        raise PackageError(f"{name}: allow_agents must be a list of SPIFFE IDs")
    if (not isinstance(agent_writes, dict) or set(agent_writes) != {"propose", "direct_columns"}
            or not isinstance(agent_writes["propose"], bool) or not isinstance(agent_writes["direct_columns"], list)):
        raise PackageError(f"{name}: agent_writes must be {{propose: bool, direct_columns: [column, ...]}}")
    return {
        "write_kind": product.get("write_kind"),
        "write_mode": product.get("write_mode"),
        "subject_consent": product.get("subject_consent"),
        "access_policy": access,
        "allow_agents": sorted(allow_agents),
        "agent_writes": {"propose": agent_writes["propose"],
                         "direct_columns": sorted(agent_writes["direct_columns"])},
        "classifications": {column["name"]: column.get("classification") for column in access.get("columns") or []},
    }


def contracts(repo: Path, domain: str) -> bytes:
    """The policy-relevant fields of each product in a domain, as canonical JSON. Derived from the data-product YAML."""
    products = {}
    for path in sorted((Path(repo) / "domains" / domain / "data-products").glob("*.yaml")):
        product = yaml.safe_load(path.read_text())
        products[product["name"]] = policy_fields(product)
    return canonical({"domain": domain, "products": products})


def policy_files(repo: Path) -> Dict[str, bytes]:
    """The files the packages sign, keyed by bundle path: the guardrails, and each domain's Rego and contracts."""
    repo = Path(repo)
    files: Dict[str, bytes] = {}
    for path in sorted((repo / "platform/governance/opa-policies").glob("*.rego")):
        if not path.name.endswith("_test.rego"):
            files[f"guardrails/{path.name}"] = path.read_bytes()
    for policy_dir in sorted((repo / "domains").glob("*/policy")):
        domain = policy_dir.parent.name
        for path in sorted(policy_dir.glob("*.rego")):
            files[f"domains/{domain}/policy/{path.name}"] = path.read_bytes()
        files[f"domains/{domain}/contracts.json"] = contracts(repo, domain)
    return files


def _prefix(name: str) -> str:
    if name == PLATFORM:
        return "guardrails/"
    if name == CORE:
        return CORE_PREFIX
    return f"domains/{name}/"


def package_prefix(name: str) -> str:
    """The bundle path prefix a package owns: guardrails/ for the platform, domains/<name>/ for a domain."""
    return _prefix(name)


def _file_meta(files: Dict[str, bytes]) -> dict:
    return {path: {"sha256": _sha256(data), "size": len(data)} for path, data in sorted(files.items())}


def _manifest(name: str, files: Dict[str, bytes], sequence: int) -> dict:
    return {
        "format": PACKAGE_FORMAT,
        "name": name,
        "prefix": _prefix(name),
        "sequence": sequence,
        "files": _file_meta(files),
    }


def _next_sequence(target: Path, files: Dict[str, bytes]) -> int:
    """The owner's sequence for this signing (fabric G2). It rises by one whenever the package's files change, and stays
    the same when they do not, so re-signing unchanged content keeps the sequence a boundary has already admitted."""
    previous = target / "PACKAGE.json"
    if not previous.exists():
        return 1
    old = json.loads(previous.read_bytes())
    last = max(int(old.get("sequence", 0)), 1)
    return last if old.get("files") == _file_meta(files) else last + 1


def sign_packages(repo: Path, keys_dir: Path, packages_dir: Path) -> None:
    """Sign the platform guardrails, the shared core, and each domain's policy. Writes <packages_dir>/<name>/PACKAGE.json
    and .sig."""
    keys_dir, packages_dir = Path(keys_dir), Path(packages_dir)
    everything = {**policy_files(repo), **core_files(repo)}
    names = [PLATFORM, CORE] + sorted({path.split("/")[1] for path in everything if path.startswith("domains/")})
    for name in names:
        prefix = _prefix(name)
        files = {path: data for path, data in everything.items() if path.startswith(prefix)}
        key_path = (keys_dir / "platform.key" if name == PLATFORM else keys_dir / "core.key" if name == CORE
                    else keys_dir / "domains" / f"{name}.key")
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise PackageError(f"{key_path} is not Ed25519")
        target = packages_dir / name
        target.mkdir(parents=True, exist_ok=True)
        manifest_bytes = canonical(_manifest(name, files, _next_sequence(target, files)))
        (target / "PACKAGE.json").write_bytes(manifest_bytes)
        (target / "PACKAGE.sig").write_text(base64.b64encode(key.sign(manifest_bytes)).decode() + "\n")


def load_package_files(packages_dir: Path, name: str) -> Dict[str, bytes]:
    """The package's two files, keyed by bundle path (guardrails/ or domains/<name>/)."""
    target = Path(packages_dir) / name
    prefix = _prefix(name)
    return {f"{prefix}PACKAGE.json": (target / "PACKAGE.json").read_bytes(),
            f"{prefix}PACKAGE.sig": (target / "PACKAGE.sig").read_bytes()}


def verify_packages(bundle_files: Dict[str, bytes], anchors: Dict[str, Ed25519PublicKey]) -> Dict[str, dict]:
    """Verify the platform package and every domain package in the bundle with the pinned anchor keys.

    `anchors` maps a name ("platform" or a domain) to its public key, read from the boundary's read-only config. Any
    name without an anchor is not verified here, so the caller must pass one for every domain it serves.
    """
    verified = {}
    for name, public_key in anchors.items():
        prefix = _prefix(name)
        manifest_bytes = bundle_files.get(f"{prefix}PACKAGE.json")
        signature_text = bundle_files.get(f"{prefix}PACKAGE.sig")
        if manifest_bytes is None or signature_text is None:
            raise PackageError(f"{name}: no signed package in the bundle")
        try:
            signature = base64.b64decode(signature_text.decode().strip(), validate=True)
            public_key.verify(signature, manifest_bytes)
        except (InvalidSignature, ValueError) as exc:
            raise PackageError(f"{name}: the package signature does not verify under the pinned key") from exc
        manifest = json.loads(manifest_bytes)
        if manifest.get("format") != PACKAGE_FORMAT or manifest.get("name") != name or manifest.get("prefix") != prefix:
            raise PackageError(f"{name}: the package is not for this name")

        listed = manifest["files"]
        for path, meta in listed.items():
            data = bundle_files.get(path)
            if data is None:
                raise PackageError(f"{name}: a file the package lists is missing: {path}")
            if _sha256(data) != meta["sha256"] or len(data) != meta["size"]:
                raise PackageError(f"{name}: a file changed after the owner signed it: {path}")
        covered = {p for p in bundle_files if p.startswith(prefix) and not p.startswith(f"{prefix}PACKAGE.")}
        extra = covered - set(listed)
        if extra:
            raise PackageError(f"{name}: a file is not covered by the signed package: {sorted(extra)[0]}")
        verified[name] = manifest
    return verified


def load_anchor(path: Path) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(Path(path).read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise PackageError(f"{path} is not an Ed25519 public key")
    return key


def anchors_from_dir(anchor_dir: Path, names: Optional[list] = None) -> Dict[str, Ed25519PublicKey]:
    """Read the pinned anchors: one <name>.pub per signer. A boundary reads only its own config directory."""
    anchor_dir = Path(anchor_dir)
    names = names or [p.stem for p in anchor_dir.glob("*.pub")]
    return {name: load_anchor(anchor_dir / f"{name}.pub") for name in names}
