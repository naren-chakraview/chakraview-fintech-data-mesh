"""Evidence for the fabric (F5): an append-only, hash-chained log of audit metadata, with signed checkpoints.

- Each entry carries the hash of the entry before it, so an edit to any entry breaks the chain at that entry.
- A checkpoint is the log's head (seq, hash), signed with the fabric key. A truncated log, or a log rewritten with a
  recomputed chain, no longer matches the checkpoints. Checkpoints must be kept somewhere the log's writer cannot edit
  (residual, in F8).
- `reconcile` compares the log with the live audit store: an edited audit record and a deleted one are both reported.
- Only audit metadata is stored. Fields that could carry row values are dropped, and queries return the stored
  metadata, never rows.

The fabric signs checkpoints with its own key. It holds no data-signing key and needs none to verify.
"""

import base64
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

GENESIS = "0" * 64
# Audit fields that could carry row values. Evidence never stores them, whatever the audit record holds.
DENIED_FIELDS = {"rows", "row", "values", "value", "data", "payload", "body", "sample", "snapshot"}


class EvidenceError(Exception):
    """The log is not what it claims to be: a broken chain, a checkpoint that does not match, or a bad signature."""


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def metadata_only(record: dict) -> dict:
    """The audit metadata that evidence keeps: the record without any field that could carry row values."""
    return {k: v for k, v in record.items() if k.lower() not in DENIED_FIELDS}


@dataclass(frozen=True)
class Problem:
    seq: Optional[int]
    reason: str


class EvidenceLog:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.entries_path = self.directory / "log.jsonl"
        self.checkpoints_path = self.directory / "checkpoints.jsonl"

    # --- reading -------------------------------------------------------------------------------------------------

    def entries(self) -> List[dict]:
        if not self.entries_path.exists():
            return []
        return [json.loads(line) for line in self.entries_path.read_text().splitlines() if line]

    def head(self) -> Tuple[int, str]:
        entries = self.entries()
        return (entries[-1]["seq"], entries[-1]["hash"]) if entries else (0, GENESIS)

    # --- writing -------------------------------------------------------------------------------------------------

    def append(self, source_id: str, record: dict) -> dict:
        """Append one audit record. Only the metadata is written; the entry is chained to the head before it."""
        kept = metadata_only(record)
        seq, prev = self.head()
        body = {"seq": seq + 1, "prev": prev, "source_id": source_id, "record_sha256": _sha256(_canonical(kept)),
                "record": kept}
        entry = {**body, "hash": _sha256(_canonical(body))}
        self.directory.mkdir(parents=True, exist_ok=True)
        with open(self.entries_path, "a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    def checkpoint(self, fabric_key: Ed25519PrivateKey) -> dict:
        """Sign the current head. Keep the checkpoint outside the log's writer's reach."""
        seq, head = self.head()
        signature = base64.b64encode(fabric_key.sign(_canonical({"seq": seq, "hash": head}))).decode()
        record = {"seq": seq, "hash": head, "signature": signature}
        with open(self.checkpoints_path, "a") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    # --- verifying -----------------------------------------------------------------------------------------------

    def verify(self, fabric_public: Ed25519PublicKey) -> Dict:
        """Recompute the chain and check every checkpoint. Returns {"ok": bool, "entries": n, "problems": [...]}."""
        problems: List[Problem] = []
        entries = self.entries()
        prev = GENESIS
        for index, entry in enumerate(entries, start=1):
            body = {k: entry[k] for k in ("seq", "prev", "source_id", "record_sha256", "record")}
            if entry["seq"] != index:
                problems.append(Problem(index, "sequence is not consecutive"))
            if entry["prev"] != prev:
                problems.append(Problem(entry["seq"], "the entry before this one does not match its link"))
            if _sha256(_canonical(body)) != entry["hash"]:
                problems.append(Problem(entry["seq"], "the entry was edited: its hash does not match its content"))
            if _sha256(_canonical(entry["record"])) != entry["record_sha256"]:
                problems.append(Problem(entry["seq"], "the stored record does not match its digest"))
            prev = entry["hash"]

        by_seq = {entry["seq"]: entry["hash"] for entry in entries}
        for checkpoint in self._checkpoints():
            signed = _canonical({"seq": checkpoint["seq"], "hash": checkpoint["hash"]})
            try:
                fabric_public.verify(base64.b64decode(checkpoint["signature"]), signed)
            except (InvalidSignature, ValueError):
                problems.append(Problem(checkpoint["seq"], "a checkpoint does not verify under the fabric key"))
                continue
            if checkpoint["seq"] not in by_seq:
                problems.append(Problem(checkpoint["seq"],
                                        "the log is shorter than a checkpoint: entries were removed"))
            elif by_seq[checkpoint["seq"]] != checkpoint["hash"]:
                problems.append(Problem(checkpoint["seq"], "the log was rewritten after this checkpoint"))
        return {"ok": not problems, "entries": len(entries), "problems": [p.__dict__ for p in problems]}

    def _checkpoints(self) -> List[dict]:
        if not self.checkpoints_path.exists():
            return []
        return [json.loads(line) for line in self.checkpoints_path.read_text().splitlines() if line]

    # --- answering -----------------------------------------------------------------------------------------------

    def query(self, **filters) -> List[dict]:
        """Metadata of the audit records that match every filter. A filter value may be a list of accepted values."""
        matches = []
        for entry in self.entries():
            record = entry["record"]
            if all((record.get(k) in v) if isinstance(v, (list, tuple, set)) else record.get(k) == v
                   for k, v in filters.items()):
                matches.append({"seq": entry["seq"], **record})
        return matches

    def reconcile(self, source: Dict[str, dict], prefix: str = "") -> Dict[str, List[str]]:
        """Compare the log with the live audit store (source: id -> record). Reports what was edited, deleted or new.
        Only the entries whose source id starts with `prefix` are compared, so one log can hold several sources."""
        logged = {entry["source_id"]: entry for entry in self.entries() if entry["source_id"].startswith(prefix)}
        edited = [sid for sid, entry in logged.items()
                  if sid in source and _sha256(_canonical(metadata_only(source[sid]))) != entry["record_sha256"]]
        missing = [sid for sid in logged if sid not in source]
        new = [sid for sid in source if sid not in logged]
        return {"edited": sorted(edited), "missing": sorted(missing), "new": sorted(new)}

    def ingest(self, source: Iterable[Tuple[str, dict]], prefix: str = "") -> Dict[str, List[str]]:
        """Append every record the log does not have yet, in the order the source gives them."""
        pairs = list(source)
        report = self.reconcile(dict(pairs), prefix)
        new = set(report["new"])
        for source_id, record in pairs:
            if source_id in new:
                self.append(source_id, record)
        return report

    def add_once(self, source_id: str, record: dict) -> bool:
        """Append a record under a source id the log does not hold yet. Returns False when it is already there."""
        if any(entry["source_id"] == source_id for entry in self.entries()):
            return False
        self.append(source_id, record)
        return True


# --- answering across domains from evidence alone ------------------------------------------------------------------

ACCEPTED_WRITE_ACTIONS = ("write", "accept", "accept_consent")


def lineage_walk(log: EvidenceLog, snapshot_sha256: str) -> List[dict]:
    """The records that produced or read a snapshot, across domains, and the records behind the snapshots it was
    derived from. A record touches a digest when its snapshot_sha256 is that digest (it produced or read it) or when it
    cites it in derived_from (it was derived from it). From the snapshot, the walk follows derived_from to the inputs
    of each record that produced a snapshot, and so back to the source. Downstream records are not followed: a
    snapshot's later readers are not part of where it came from. Returns the metadata in log order."""
    entries = [{"seq": entry["seq"], **entry["record"]} for entry in log.entries()]
    found: Dict[int, dict] = {}
    seen = {snapshot_sha256}
    frontier = [snapshot_sha256]
    while frontier:
        digest = frontier.pop()
        for record in entries:
            inputs = record.get("derived_from") or []
            if record.get("snapshot_sha256") != digest and digest not in inputs:
                continue
            found[record["seq"]] = record
            if record.get("snapshot_sha256") == digest:
                for parent in inputs:
                    if parent not in seen:
                        seen.add(parent)
                        frontier.append(parent)
    return [found[seq] for seq in sorted(found)]


def accepted_under(log: EvidenceLog, policy_revision: str) -> List[dict]:
    """Accepted write decisions whose recorded domain policy revision for their product equals policy_revision.
    The domain revision is the digest of the product's policy file, as the boundary's audit records name it."""
    accepted = []
    for record in log.query(decision="allow", action=list(ACCEPTED_WRITE_ACTIONS)):
        revisions = record.get("policy_revisions") or {}
        if revisions.get("domains", {}).get(record.get("product")) == policy_revision:
            accepted.append(record)
    return accepted


def attestation_index(log: EvidenceLog) -> List[dict]:
    """The product attestations the collector verified. A forged or changed attestation is in the log as rejected, and
    is not in this index."""
    return log.query(action="attestation", outcome="verified")
