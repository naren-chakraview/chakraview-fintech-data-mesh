"""F7 demo 5, the fabric cannot forge evidence: a forged attestation and an edited audit record are both detected.

Before: an attestation or an audit record could be changed, and nothing would say so.
After:  a snapshot that does not match its signed attestation fails verification. An audit record edited in the
        store is reported, an entry edited in the evidence log breaks the chain, and a line edited in a boundary's
        outbox is reported.
"""

import json
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization

from _common import REPO, fabric_key, ok, section, show
from fabric.attestations import report
from fabric.evidence import EvidenceLog
from fabric.outbox import Outbox, verify_outbox
from lineage.attest import build_statement, sign_envelope
from shared.identity.spiffe import boundary_signer

PRODUCT = "accounts.customer-intake"
FIXTURE = REPO / "platform/boundary/fixtures/accounts.customer-intake.json"


def main() -> None:
    section("The fabric cannot forge evidence")
    with tempfile.TemporaryDirectory(prefix="fabric-evidence-") as tmp:
        tmp = Path(tmp)
        attestations = tmp / "attestations"
        attestations.mkdir()
        trust = REPO / "platform/lineage/trust-config"
        genuine = FIXTURE.read_bytes()
        forged = genuine.replace(b'"', b"'", 1)
        keyid, producer = boundary_signer("accounts")
        key = serialization.load_pem_private_key((REPO / "platform/lineage/keys" / f"{keyid}.key").read_bytes(),
                                                 password=None)
        envelope = sign_envelope(build_statement(PRODUCT, genuine, producer, "demo", []), key, keyid)
        (attestations / f"{PRODUCT}.dsse.json").write_text(json.dumps(envelope))

        before = report(attestations, trust, {PRODUCT: genuine})
        show("attestation, genuine", "verifies" if before[PRODUCT] else "does not verify")
        assert before[PRODUCT] is True
        after = report(attestations, trust, {PRODUCT: forged})
        show("attestation, forged", "verifies" if after[PRODUCT] else "does not verify (snapshot changed)")
        assert after[PRODUCT] is False
        ok("a forged snapshot does not verify against the producer's signed statement")

        log = EvidenceLog(tmp / "evidence")
        records = [(f"audit-{i}", {"timestamp": f"2026-12-16T10:00:{i:02d}Z", "product": PRODUCT, "decision": "allow",
                                   "subject": f"s{i}"}) for i in range(1, 4)]
        log.ingest(records)
        assert log.verify(fabric_key().public_key())["ok"]
        show("evidence log", f"{len(log.entries())} entries, chain verifies")

        store = {sid: record for sid, record in records}
        store["audit-2"] = dict(store["audit-2"], decision="deny")  # edited in the audit store after it was logged
        edited = log.reconcile(store)
        show("reconcile", f"edited in the store: {edited['edited']}")
        assert edited["edited"] == ["audit-2"]

        lines = log.entries_path.read_text().splitlines()
        lines[1] = lines[1].replace('"decision": "allow"', '"decision": "deny"')
        log.entries_path.write_text("\n".join(lines) + "\n")
        result = log.verify(fabric_key().public_key())
        show("evidence log, edited", "chain does not verify" if not result["ok"] else "still verifies (bug)")
        assert result["ok"] is False
        ok("an edited audit record is reported, and an edited log entry breaks the chain")

        # The boundary's own outbox (F5): a line edited after it was shipped is reported, and a removed line is a gap.
        outbox = Outbox(tmp / "outbox", "risk-compliance")
        for n in range(1, 4):
            outbox.append({"timestamp": f"2026-12-16T10:00:{n:02d}Z", "action": "read", "decision": "allow",
                           "product": PRODUCT, "subject": f"s{n}"})
        shipped = verify_outbox(outbox.path)
        show("outbox, as shipped", f"{len(shipped.records)} lines, chain verifies" if shipped.ok else "problem (bug)")
        assert shipped.ok
        lines = outbox.path.read_text().splitlines()
        lines[1] = lines[1].replace('"decision": "allow"', '"decision": "deny"')
        outbox.path.write_text("\n".join(lines) + "\n")
        edited = verify_outbox(outbox.path)
        show("outbox, edited", f"{len(edited.problems)} problem(s): {edited.problems[0]['reason']}")
        assert not edited.ok and edited.problems[0]["seq"] == 2
        ok("an outbox line edited after shipping is reported and is not indexed")


if __name__ == "__main__":
    main()
