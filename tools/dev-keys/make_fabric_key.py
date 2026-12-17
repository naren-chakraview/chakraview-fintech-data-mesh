"""Create the dev Ed25519 key the fabric signs the governance bundle with (platform/fabric/keys/, gitignored).

Also creates the signers of the signed policy packages (F3): the platform key (guardrails) and one key per domain,
and copies every public half to keys/anchors/, the directory a boundary pins from. Production uses KMS. Existing keys
are kept, so a rerun of `make trust-keys` does not invalidate what was published.
"""

from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

KEYS = Path(__file__).resolve().parents[2] / "platform/fabric/keys"
DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]


def _ensure(private_path: Path) -> Ed25519PrivateKey:
    if private_path.exists():
        return serialization.load_pem_private_key(private_path.read_bytes(), password=None)
    private_path.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    private_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    print(f"created {private_path}")
    return key


def main() -> None:
    signers = {"fabric": KEYS / "fabric.key", "platform": KEYS / "platform.key", "core": KEYS / "core.key"}
    signers.update({domain: KEYS / "domains" / f"{domain}.key" for domain in DOMAINS})
    anchors = KEYS / "anchors"
    anchors.mkdir(parents=True, exist_ok=True)
    for name, path in signers.items():
        key = _ensure(path)
        (anchors / f"{name}.pub").write_bytes(key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))


if __name__ == "__main__":
    main()
