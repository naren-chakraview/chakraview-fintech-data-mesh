"""F7 demo 6, one domain cannot sign for another: risk-compliance's signature on an accounts snapshot fails.

Before: one writer key signed every product, so a signature proved the write and nothing about whose domain it was.
After:  each domain's boundary signs with its own key, and the producer trust names the key expected for each product. A
        risk-compliance signature on an accounts snapshot does not verify. The accounts key's own signature does.
"""

import shutil
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from _common import REPO, ok, section, show
from lineage.attest import build_statement, sign_envelope
from lineage.trust import load_trust, verify_product
from shared.identity.spiffe import boundary_signer
import json

PRODUCT = "accounts.customer-intake"
FIXTURE = REPO / "platform/boundary/fixtures/accounts.customer-intake.json"


def signed_by(domain: str, snapshot: bytes, out: Path) -> None:
    keyid, producer = boundary_signer(domain)
    key_path = REPO / "platform/lineage/keys" / f"{keyid}.key"
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    envelope = sign_envelope(build_statement(PRODUCT, snapshot, producer, "demo", []), key, keyid)
    (out / f"{PRODUCT}.dsse.json").write_text(json.dumps(envelope))


def main() -> None:
    section("One domain cannot sign for another")
    snapshot = FIXTURE.read_bytes()
    trust = load_trust(REPO / "platform/lineage/trust-config")
    with tempfile.TemporaryDirectory(prefix="fabric-signing-") as tmp:
        tmp = Path(tmp)
        risk_out = tmp / "risk"
        accounts_out = tmp / "accounts"
        risk_out.mkdir()
        accounts_out.mkdir()
        signed_by("risk-compliance", snapshot, risk_out)
        signed_by("accounts", snapshot, accounts_out)

        risk_verifies = verify_product(PRODUCT, snapshot, risk_out, trust)
        show("risk-compliance signs", "accounts snapshot: " + ("verifies" if risk_verifies else "does not verify"))
        assert risk_verifies is False
        accounts_verifies = verify_product(PRODUCT, snapshot, accounts_out, trust)
        show("accounts signs", "accounts snapshot: " + ("verifies" if accounts_verifies else "does not verify"))
        assert accounts_verifies is True
        ok("a signature names its domain: only the accounts key verifies an accounts product")
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
