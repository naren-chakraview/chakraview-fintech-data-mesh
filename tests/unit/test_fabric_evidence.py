"""Evidence flows to the fabric (fabric F5): a hash-chained, checkpointed log of audit metadata, and attestations the
fabric verifies with public trust only.

Keys are generated in memory, so these tests need no generated key material.
"""

import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from fabric.evidence import DENIED_FIELDS, EvidenceLog, metadata_only  # noqa: E402


def audit(n: int, **extra) -> dict:
    return {"timestamp": f"2026-12-16T10:00:{n:02d}Z", "product": "risk-compliance.risk-scores", "decision": "allow",
            "subject": f"s{n}", "purpose": "fraud-review", "columns": ["fraud_score"],
            "policy_revisions": {"platform": "p"},
            **extra}


@pytest.fixture
def keys():
    key = Ed25519PrivateKey.generate()
    return key, key.public_key()


@pytest.fixture
def log(tmp_path):
    return EvidenceLog(tmp_path / "evidence")


def fill(log: EvidenceLog, n: int = 3):
    for i in range(1, n + 1):
        log.append(f"es-{i}", audit(i))


def test_appended_entries_chain_and_verify(log, keys):
    _, public = keys
    fill(log)

    assert log.verify(public) == {"ok": True, "entries": 3, "problems": []}
    assert [e["prev"] for e in log.entries()][1] == log.entries()[0]["hash"]


def test_an_edited_entry_breaks_the_chain_at_that_entry(log, keys):
    _, public = keys
    fill(log)
    lines = log.entries_path.read_text().splitlines()
    tampered = json.loads(lines[1])
    tampered["record"]["decision"] = "deny"
    lines[1] = json.dumps(tampered, sort_keys=True)
    log.entries_path.write_text("\n".join(lines) + "\n")

    result = log.verify(public)

    assert result["ok"] is False
    assert any(p["seq"] == 2 and "edited" in p["reason"] for p in result["problems"])


def test_a_truncated_log_is_detected_by_a_checkpoint(log, keys):
    fabric_key, public = keys
    fill(log)
    log.checkpoint(fabric_key)
    lines = log.entries_path.read_text().splitlines()
    log.entries_path.write_text("\n".join(lines[:1]) + "\n")

    result = log.verify(public)

    assert result["ok"] is False
    assert any("shorter than a checkpoint" in p["reason"] for p in result["problems"])


def test_a_log_rewritten_with_a_recomputed_chain_is_detected_by_a_checkpoint(log, keys):
    """A writer who rebuilds the whole chain still cannot match the fabric's signed head."""
    fabric_key, public = keys
    fill(log)
    log.checkpoint(fabric_key)
    rewritten = EvidenceLog(log.directory.parent / "rewritten")
    fill(rewritten)
    rewritten.entries_path.write_text(
        rewritten.entries_path.read_text().replace('"decision": "allow"', '"decision": "deny"', 1))
    from fabric.evidence import _canonical, _sha256
    entries = [json.loads(line) for line in rewritten.entries_path.read_text().splitlines()]
    prev = "0" * 64
    for entry in entries:
        entry["record_sha256"] = _sha256(_canonical(entry["record"]))
        entry["prev"] = prev
        body = {k: entry[k] for k in ("seq", "prev", "source_id", "record_sha256", "record")}
        entry["hash"] = _sha256(_canonical(body))
        prev = entry["hash"]
    log.entries_path.write_text("\n".join(json.dumps(e, sort_keys=True) for e in entries) + "\n")

    result = log.verify(public)

    assert result["ok"] is False
    assert any("rewritten after this checkpoint" in p["reason"] for p in result["problems"])


def test_a_checkpoint_signed_by_another_key_is_refused(log, keys):
    _, public = keys
    fill(log)
    log.checkpoint(Ed25519PrivateKey.generate())

    result = log.verify(public)

    assert result["ok"] is False
    assert any("does not verify under the fabric key" in p["reason"] for p in result["problems"])


def test_evidence_keeps_only_metadata_and_drops_row_values(log):
    log.append("es-1", audit(1, rows=[{"fraud_score": 0.97}], value=3, snapshot="rows-here", reason="ok"))

    stored = log.entries()[0]["record"]

    assert "rows" not in stored and "value" not in stored and "snapshot" not in stored
    assert stored["reason"] == "ok"
    assert {"rows", "value", "snapshot"} <= DENIED_FIELDS
    assert metadata_only({"rows": [1]}) == {}


def test_the_fabric_answers_a_cross_domain_question_from_metadata_only(log):
    log.append("es-1", audit(1, product="risk-compliance.risk-scores", subject="s1"))
    log.append("es-2", audit(2, product="accounts.account-master", subject="s1", decision="deny"))
    log.append("es-3", audit(3, product="accounts.account-master", subject="s9"))

    answers = log.query(subject="s1")

    assert sorted(a["product"] for a in answers) == ["accounts.account-master", "risk-compliance.risk-scores"]
    assert all("rows" not in a for a in answers)
    assert log.query(product="accounts.account-master", decision=["deny", "allow"])[0]["seq"] == 2


def test_reconcile_reports_an_edited_audit_record_and_a_deleted_one(log):
    fill(log)
    source = {"es-1": audit(1), "es-2": audit(2, decision="deny")}  # es-2 edited in the store, es-3 deleted

    report = log.reconcile(source)

    assert report == {"edited": ["es-2"], "missing": ["es-3"], "new": []}


def test_ingest_appends_only_new_records_and_keeps_the_chain(log, keys):
    _, public = keys
    fill(log, 2)

    report = log.ingest([("es-1", audit(1)), ("es-2", audit(2)), ("es-3", audit(3))])

    assert report["new"] == ["es-3"]
    assert len(log.entries()) == 3
    assert log.verify(public)["ok"]


def test_an_attestation_verifies_for_the_snapshot_it_names_and_not_for_another(tmp_path):
    """The fabric verifies with the producers' public trust only: a snapshot that differs from its attestation fails."""
    from fabric.attestations import report
    from lineage.attest import build_statement, sign_envelope

    keys_dir = REPO / "platform/lineage/keys"
    trust_dir = REPO / "platform/lineage/trust-config"
    snapshot = (REPO / "platform/boundary/fixtures/accounts.customer-intake.json").read_bytes()
    from shared.identity.spiffe import boundary_signer
    keyid, producer = boundary_signer("accounts")
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key((keys_dir / f"{keyid}.key").read_bytes(), password=None)
    envelope = sign_envelope(build_statement("accounts.customer-intake", snapshot, producer, "test", []), key, keyid)
    attest = tmp_path / "attestations"
    attest.mkdir()
    (attest / "accounts.customer-intake.dsse.json").write_text(json.dumps(envelope))

    verified = report(attest, trust_dir, {"accounts.customer-intake": snapshot,
                                          "accounts.account-master": b'{"tampered": true}'})

    assert verified["accounts.customer-intake"] is True
    assert verified["accounts.account-master"] is False


def test_the_fabric_package_holds_no_producer_or_boundary_key_material():
    """The fabric signs checkpoints and bundles with its own key. Nothing in platform/fabric reads a producer key."""
    for path in (REPO / "platform/fabric").glob("*.py"):
        text = path.read_text()
        assert "lineage/keys" not in text, path.name
        assert "risk-compliance-boundary.key" not in text, path.name
        assert "sign_envelope" not in text, path.name
