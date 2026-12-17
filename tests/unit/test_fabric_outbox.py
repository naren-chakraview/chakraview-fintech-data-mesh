"""Boundary-shipped, hash-chained audit and what the fabric answers from it (fabric F5).

The outbox is the boundary's side of the chain; the collector verifies it and indexes it. The tests use temp
directories, and read the repository's trust material and attestations (make trust-keys provides them) unchanged.
"""

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from boundary.main import stamp_revisions  # noqa: E402
from fabric import collect  # noqa: E402
from fabric.attestations import index_attestations  # noqa: E402
from fabric.evidence import EvidenceLog, accepted_under, attestation_index, lineage_walk  # noqa: E402
from fabric.outbox import GENESIS, Outbox, verify_outbox  # noqa: E402

FABRIC_KEY = REPO / "platform/fabric/keys/fabric.key"
PRODUCT = "accounts.customer-intake"
FIXTURE = REPO / "platform/boundary/fixtures" / f"{PRODUCT}.json"


def _genuine_attestations(tmp_path):
    """A directory with one attestation per product, each signed for its fixture snapshot with the producer's key from the
    repository's trust material. The repository's own attestations are not used: running stack containers rewrite them
    for other snapshots, so a test that read them would depend on what the stack last wrote."""
    from lineage.attest import publish_attestation
    from lineage.producers import PRODUCERS

    out = tmp_path / "attestations"
    out.mkdir()
    for product_id, (key_name, spiffe_id) in PRODUCERS.items():
        publish_attestation(product_id, (FIXTURE.parent / f"{product_id}.json").read_bytes(),
                            private_key_pem=(REPO / "platform/lineage/keys" / f"{key_name}.key").read_bytes(),
                            keyid=key_name, producer_spiffe_id=spiffe_id, code_commit="test", input_snapshots=[],
                            out_dir=out)
    return out


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record(n: int, **extra) -> dict:
    return {"timestamp": f"2026-12-16T10:00:{n:02d}Z", "action": "read", "decision": "allow",
            "product": "risk-compliance.risk-scores", "subject": f"s{n}", **extra}


@pytest.fixture
def outbox_dir(tmp_path):
    return tmp_path / "outbox"


def write_three(outbox_dir):
    outbox = Outbox(outbox_dir, "risk-compliance")
    for n in range(1, 4):
        outbox.append(record(n))
    return outbox_dir / "risk-compliance.jsonl"


# --- the chain ---------------------------------------------------------------------------------------------------

def test_every_appended_record_is_chained_to_the_one_before(outbox_dir):
    path = write_three(outbox_dir)
    lines = [json.loads(line) for line in path.read_text().splitlines()]

    assert [line["seq"] for line in lines] == [1, 2, 3]
    assert lines[0]["prev_hash"] == GENESIS
    assert lines[1]["prev_hash"] == lines[0]["hash"] and lines[2]["prev_hash"] == lines[1]["hash"]
    assert verify_outbox(path).ok


def test_a_restarted_boundary_continues_the_chain_from_its_own_file(outbox_dir):
    path = write_three(outbox_dir)

    Outbox(outbox_dir, "risk-compliance").append(record(4))

    report = verify_outbox(path)
    assert report.ok and len(report.records) == 4


def test_an_edited_line_is_reported_and_is_not_indexed(outbox_dir):
    path = write_three(outbox_dir)
    lines = path.read_text().splitlines()
    lines[1] = lines[1].replace('"decision": "allow"', '"decision": "deny"')
    path.write_text("\n".join(lines) + "\n")

    report = verify_outbox(path)

    assert not report.ok
    assert any(p["seq"] == 2 and "edited" in p["reason"] for p in report.problems)
    assert [sid for sid, _ in report.records] == ["outbox:risk-compliance:1", "outbox:risk-compliance:3"]


def test_a_removed_line_is_reported_as_a_gap_and_a_broken_link(outbox_dir):
    path = write_three(outbox_dir)
    lines = path.read_text().splitlines()
    del lines[1]  # the middle line is gone
    path.write_text("\n".join(lines) + "\n")

    report = verify_outbox(path)

    assert not report.ok
    reasons = " ".join(p["reason"] for p in report.problems)
    assert "sequence gap: expected 2, found 3" in reasons
    assert "prev_hash does not match" in reasons


def test_the_boundary_outbox_gets_the_bundle_identity_and_the_domain_revision_on_every_record():
    base = {"risk-compliance.risk-scores": "d-hash"}
    admitted = type("A", (), {"identity": lambda self: {"revision": 7, "manifest_sha256": "m"}})()
    stamped = stamp_revisions(record(1, policy_revisions={"platform": "p", "domains": base}), {"platform": "p"},
                              admitted)

    assert stamped["policy_revisions"]["fabric_bundle"] == {"revision": 7, "manifest_sha256": "m"}
    assert stamped["policy_revisions"]["domains"] == base  # the decision's own revision is kept
    assert stamp_revisions(record(2), {"platform": "p", "domains": base}, None)["policy_revisions"]["platform"] == "p"


# --- lineage across domains --------------------------------------------------------------------------------------

def build_lineage_log(tmp_path):
    """X is an accounts snapshot. Y is a risk snapshot written from X. Two readers read Y; one read Z, unrelated."""
    log = EvidenceLog(tmp_path / "evidence")
    X, Y, Z = "x" * 64, "y" * 64, "z" * 64
    log.append("a", {"action": "read", "decision": "allow", "product": "accounts.account-master", "snapshot_sha256": X})
    log.append("b", {"action": "write", "decision": "allow", "product": "risk-compliance.risk-scores",
                     "snapshot_sha256": Y, "derived_from": [X]})
    log.append("c", {"action": "read", "decision": "allow", "product": "risk-compliance.risk-scores",
                     "snapshot_sha256": Y})
    log.append("d", {"action": "read", "decision": "allow", "product": "risk-compliance.risk-scores",
                     "snapshot_sha256": Z})
    log.append("e", {"action": "read", "decision": "allow", "product": "risk-compliance.risk-scores",
                     "snapshot_sha256": Y})
    return log, X, Y, Z


def test_the_lineage_walk_returns_the_records_that_produced_or_read_a_snapshot_across_domains(tmp_path):
    log, X, Y, Z = build_lineage_log(tmp_path)

    chain = lineage_walk(log, Y)

    assert [r.get("snapshot_sha256") for r in chain] == [X, Y, Y, Y]
    domains = [r["product"].split(".")[0] for r in chain]
    assert domains == ["accounts", "risk-compliance", "risk-compliance", "risk-compliance"]
    assert all(r.get("snapshot_sha256") != Z for r in chain)  # the unrelated read is not in the chain


def test_the_lineage_walk_does_not_follow_downstream_readers_of_the_snapshot(tmp_path):
    """From X, the walk goes back to what produced X. It does not go forward to Q, which was derived from Y (not X)."""
    log, X, Y, Z = build_lineage_log(tmp_path)
    Q = "q" * 64
    log.append("f", {"action": "write", "decision": "allow", "product": "risk-compliance.risk-scores",
                     "snapshot_sha256": Q, "derived_from": [Y]})
    log.append("g", {"action": "read", "decision": "allow", "product": "risk-compliance.risk-scores",
                     "snapshot_sha256": Q})

    chain = lineage_walk(log, X)

    assert [r["seq"] for r in chain] == [1, 2]  # the read of X, and the write derived from X; nothing after Q


def test_accepted_under_returns_only_accepted_writes_recorded_under_that_domain_revision(tmp_path):
    log = EvidenceLog(tmp_path / "evidence")
    log.append("w1", {"action": "write", "decision": "allow", "product": "risk-compliance.risk-scores",
                      "policy_revisions": {"platform": "p", "domains": {"risk-compliance.risk-scores": "d1"}}})
    log.append("w2", {"action": "accept", "decision": "allow", "product": "risk-compliance.risk-scores",
                      "policy_revisions": {"platform": "p", "domains": {"risk-compliance.risk-scores": "d2"}}})
    log.append("w3", {"action": "write", "decision": "deny", "product": "risk-compliance.risk-scores",
                      "policy_revisions": {"platform": "p", "domains": {"risk-compliance.risk-scores": "d1"}}})
    log.append("r1", {"action": "read", "decision": "allow", "product": "risk-compliance.risk-scores",
                      "policy_revisions": {"platform": "p", "domains": {"risk-compliance.risk-scores": "d1"}}})

    accepted = accepted_under(log, "d1")

    assert [r["action"] for r in accepted] == ["write"]
    assert accepted[0]["decision"] == "allow"
    assert accepted_under(log, "d9") == []


# --- attestations ------------------------------------------------------------------------------------------------

def test_the_index_records_a_verified_attestation_and_a_rejected_one(tmp_path):
    trust = REPO / "platform/lineage/trust-config"
    attestations = _genuine_attestations(tmp_path)
    log = EvidenceLog(tmp_path / "evidence")
    genuine = FIXTURE.read_bytes()

    first = index_attestations(log, attestations, trust, {PRODUCT: genuine})
    forged = genuine.replace(b'"', b"'", 1)
    second = index_attestations(log, attestations, trust, {PRODUCT: forged})

    assert first == {PRODUCT: "verified"} and second == {PRODUCT: "rejected"}
    assert [r["outcome"] for r in attestation_index(log)] == ["verified"]  # the index holds only what verified
    rejected = log.query(action="attestation", outcome="rejected")
    assert rejected and rejected[0]["snapshot_sha256"] == sha(forged)


def test_a_re_run_of_the_attestation_check_adds_nothing_new(tmp_path):
    log = EvidenceLog(tmp_path / "evidence")
    trust = REPO / "platform/lineage/trust-config"
    attestations = _genuine_attestations(tmp_path)

    index_attestations(log, attestations, trust, {PRODUCT: FIXTURE.read_bytes()})
    before = len(log.entries())
    index_attestations(log, attestations, trust, {PRODUCT: FIXTURE.read_bytes()})

    assert len(log.entries()) == before


def test_an_attestation_file_changed_on_disk_is_recorded_as_rejected(tmp_path):
    attestations = tmp_path / "attestations"
    attestations = _genuine_attestations(tmp_path)  # the test edits its own copy
    envelope = attestations / f"{PRODUCT}.dsse.json"
    envelope.write_text(envelope.read_text().replace('"payloadType"', '"payloadType "', 1))
    log = EvidenceLog(tmp_path / "evidence")

    outcome = index_attestations(log, attestations, REPO / "platform/lineage/trust-config",
                                 {PRODUCT: FIXTURE.read_bytes()})

    assert outcome == {PRODUCT: "rejected"}
    assert attestation_index(log) == []


# --- the collector ----------------------------------------------------------------------------------------------

def test_the_collector_ingests_the_outboxes_verifies_the_chain_and_indexes_attestations(tmp_path, capsys):
    outbox = tmp_path / "outbox"
    write_three(outbox)
    log_dir = tmp_path / "evidence"

    status = collect.main(["--log-dir", str(log_dir), "--outbox-dir", str(outbox),
                           "--attestation-dir", str(_genuine_attestations(tmp_path)),
                           "--trust-dir", str(REPO / "platform/lineage/trust-config"),
                           "--snapshot-dir", str(FIXTURE.parent)])
    summary = json.loads(capsys.readouterr().out.splitlines()[0])

    assert status == 0, summary
    assert summary["ingested"] == 3 and summary["edited"] == [] and summary["missing"] == []
    log = EvidenceLog(log_dir)
    assert log.verify(serialization.load_pem_private_key(FABRIC_KEY.read_bytes(), password=None).public_key())["ok"]
    assert len(attestation_index(log)) >= 1


def test_the_collector_exits_nonzero_for_a_tampered_outbox(tmp_path, capsys):
    outbox = tmp_path / "outbox"
    path = write_three(outbox)
    log_dir = tmp_path / "evidence"
    attest = ["--attestation-dir", str(_genuine_attestations(tmp_path)),
              "--trust-dir", str(REPO / "platform/lineage/trust-config"), "--snapshot-dir", str(FIXTURE.parent)]
    assert collect.main(["--log-dir", str(log_dir), "--outbox-dir", str(outbox), *attest]) == 0
    capsys.readouterr()

    lines = path.read_text().splitlines()
    lines[0] = lines[0].replace('"subject": "s1"', '"subject": "someone-else"')  # edited after it was shipped
    path.write_text("\n".join(lines) + "\n")
    status = collect.main(["--log-dir", str(log_dir), "--outbox-dir", str(outbox), *attest])
    summary = json.loads(capsys.readouterr().out.splitlines()[0])

    assert status == 1
    assert summary["chain_problems"] and "edited" in summary["chain_problems"][0]["problems"][0]["reason"]
    assert summary["missing"] == ["outbox:risk-compliance:1"]  # the logged copy is kept, and the gap is reported
