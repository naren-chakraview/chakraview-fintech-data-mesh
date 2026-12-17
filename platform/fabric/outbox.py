"""The boundary's audit outbox: every audit record a boundary writes, appended to its own hash-chained file (fabric F5).

One file per boundary: <FABRIC_OUTBOX_DIR>/<domain>.jsonl. Each line is
    {"seq": n, "prev_hash": <hash of line n-1, or 64 zeros for the first>, "hash": <sha256>, "record": {...}}
where hash = sha256 over the canonical JSON of {"seq", "prev_hash", "record"}. The boundary writes the outbox line after
the audit write succeeds, so a record the outbox holds was written to the audit store first.

What the collector (verify_outbox, used by fabric.collect) detects:
- an edited line: its hash no longer matches its content;
- a removed line: a gap in seq, and a prev_hash that does not match the line before it;
- a reordered or inserted line: the same two checks.

What it does NOT detect, as the brief states: withholding. A boundary that never sends a record leaves no line for
it, and a consistent chain proves only what was sent. Truncating the tail of the boundary's own file also leaves a
shorter, consistent chain (residual: only a checkpoint kept outside the boundary's reach would show it). The chain does
not authenticate the writer either; the fabric holds no boundary key, so the boundary's signed snapshots and
attestations carry that proof, not the outbox.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

GENESIS = "0" * 64


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _line_hash(seq, prev_hash: str, record: dict) -> str:
    return _sha256(_canonical({"seq": seq, "prev_hash": prev_hash, "record": record}))


class Outbox:
    """The boundary's writer. It continues the chain from the last line already in its file, so a restart keeps it."""

    def __init__(self, directory: Path, domain: str):
        self.path = Path(directory) / f"{domain}.jsonl"
        self.seq, self.head = self._tail()

    def _tail(self) -> Tuple[int, str]:
        if not self.path.exists():
            return 0, GENESIS
        last = None
        for line in self.path.read_text().splitlines():
            if line.strip():
                last = json.loads(line)
        return (last["seq"], last["hash"]) if last else (0, GENESIS)

    def append(self, record: dict) -> dict:
        """Append one audit record. Raises if the line cannot be written: the caller then fails the request closed."""
        seq = self.seq + 1
        entry = {"seq": seq, "prev_hash": self.head, "hash": _line_hash(seq, self.head, record), "record": record}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.seq, self.head = seq, entry["hash"]
        return entry


@dataclass(frozen=True)
class OutboxReport:
    domain: str
    lines: int
    problems: List[dict] = field(default_factory=list)
    records: List[Tuple[str, dict]] = field(default_factory=list)  # (evidence source id, record) for every intact line

    @property
    def ok(self) -> bool:
        return not self.problems


def verify_outbox(path: Path) -> OutboxReport:
    """Recompute the chain of one outbox file. Intact lines are returned as records; an edited line is reported and
    not returned, so an edit is never indexed as if it were what the boundary wrote."""
    path = Path(path)
    domain = path.stem
    problems: List[dict] = []
    records: List[Tuple[str, dict]] = []
    prev = GENESIS
    expected = 1
    lines = [line for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    for index, raw in enumerate(lines, start=1):
        try:
            entry = json.loads(raw)
            seq, prev_hash, record, recorded = entry["seq"], entry["prev_hash"], entry["record"], entry["hash"]
        except (ValueError, KeyError, TypeError):
            problems.append({"line": index, "seq": None, "reason": "line is not a complete outbox entry"})
            continue
        if _line_hash(seq, prev_hash, record) != recorded:
            problems.append({"line": index, "seq": seq, "reason": "the line was edited: its hash does not match"})
        else:
            records.append((f"outbox:{domain}:{seq}", record))
        if seq != expected:
            problems.append({"line": index, "seq": seq,
                             "reason": f"sequence gap: expected {expected}, found {seq} (lines removed or reordered)"})
        if prev_hash != prev:
            problems.append({"line": index, "seq": seq,
                             "reason": "prev_hash does not match the line before (a line before this one changed)"})
        expected = seq + 1
        prev = recorded  # the chain continues from what was recorded, so one edit is reported where it happened
    return OutboxReport(domain=domain, lines=len(lines), problems=problems, records=records)
