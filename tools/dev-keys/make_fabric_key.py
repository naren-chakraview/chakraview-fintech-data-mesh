"""Create the dev Ed25519 key the fabric signs the governance bundle with (platform/fabric/keys/, gitignored).

Production uses KMS. The public half is what boundaries pin to verify the bundle (F4). An existing key is kept, so a
rerun of `make trust-keys` does not invalidate bundles already published.
"""

from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

KEYS = Path(__file__).resolve().parents[2] / "platform/fabric/keys"


def main() -> None:
    KEYS.mkdir(parents=True, exist_ok=True)
    private_path = KEYS / "fabric.key"
    if private_path.exists():
        print(f"kept existing fabric key {private_path}")
        return
    key = Ed25519PrivateKey.generate()
    private_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    (KEYS / "fabric.pub").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    print(f"created fabric key {private_path}")


if __name__ == "__main__":
    main()
