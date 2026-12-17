"""Collect the boundaries' evidence into the fabric's evidence log, verify it, and index the attestations (fabric F5).

    python -m fabric.collect --log-dir <dir> --outbox-dir <boundary outbox dir> [--outbox-dir ...] \
        [--snapshot-dir <dir>] [--checkpoint --fabric-key <pem>]
    python -m fabric.collect --log-dir <dir> --es-url http://elasticsearch:9200     (the legacy audit index)

The primary source is each boundary's outbox: a hash-chained JSONL file. The collector verifies each chain (an edited
line or a removed one is reported, and an edited line is not indexed), ingests the intact records, and then checks each
product's attestation with public trust only and records "verified" or "rejected" in the same log.

Reads are read-only: the collector never writes to a boundary's outbox or to the audit store. The boundaries do not wait
for this: a fabric that is down or slow never holds up a read.

Exit status is 1 when a chain has a problem, an indexed record was edited or is missing, or an attestation was rejected.
"""

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from typing import List, Tuple

from cryptography.hazmat.primitives import serialization

from .attestations import index_attestations
from .evidence import EvidenceLog
from .outbox import verify_outbox

AUDIT_INDEX = "governance-audit"
REPO = Path(__file__).resolve().parents[2]


def fetch_audit(es_url: str, index: str = AUDIT_INDEX, size: int = 10000) -> List[Tuple[str, dict]]:
    """(document id, record) for the audit records, oldest first. A read-only search, nothing written."""
    body = json.dumps({"size": size, "sort": [{"timestamp": {"order": "asc"}}], "query": {"match_all": {}}}).encode()
    request = urllib.request.Request(f"{es_url.rstrip('/')}/{index}/_search", data=body,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        hits = json.loads(response.read())["hits"]["hits"]
    return [(hit["_id"], hit["_source"]) for hit in hits]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log-dir", required=True, type=Path)
    parser.add_argument("--outbox-dir", action="append", default=[], type=Path,
                        help="a boundary's outbox directory (repeat for each boundary)")
    parser.add_argument("--es-url", help="legacy: ingest the Elasticsearch audit index instead of the outboxes")
    parser.add_argument("--attestation-dir", type=Path, default=REPO / "platform/lineage/attestations")
    parser.add_argument("--trust-dir", type=Path, default=REPO / "platform/lineage/trust-config")
    parser.add_argument("--snapshot-dir", type=Path, default=REPO / "platform/boundary/fixtures",
                        help="the snapshot each product serves, one <product>.json file each")
    parser.add_argument("--checkpoint", action="store_true", help="sign the log's head with the fabric key")
    parser.add_argument("--fabric-key", type=Path, default=Path(__file__).resolve().parent / "keys/fabric.key")
    args = parser.parse_args(argv)
    if not args.outbox_dir and not args.es_url:
        parser.error("give --outbox-dir (a boundary's outbox) or --es-url")

    log = EvidenceLog(args.log_dir)
    chain = []
    if args.outbox_dir:
        records = []
        for directory in args.outbox_dir:
            for path in sorted(Path(directory).glob("*.jsonl")):
                outbox = verify_outbox(path)
                chain.append({"file": path.name, "lines": outbox.lines, "problems": outbox.problems})
                records.extend(outbox.records)
        ingested = log.ingest(records, prefix="outbox:")
    else:
        ingested = log.ingest([(f"es:{doc}", record) for doc, record in fetch_audit(args.es_url)], prefix="es:")

    snapshots = {path.stem: path.read_bytes() for path in sorted(Path(args.snapshot_dir).glob("*.json"))}
    outcomes = index_attestations(log, args.attestation_dir, args.trust_dir, snapshots)

    summary = {
        "ingested": len(ingested["new"]), "edited": ingested["edited"], "missing": ingested["missing"],
        "chain_problems": [item for item in chain if item["problems"]],
        "attestations": outcomes,
    }
    print(json.dumps(summary, sort_keys=True))
    if args.checkpoint:
        key = serialization.load_pem_private_key(args.fabric_key.read_bytes(), password=None)
        print(json.dumps(log.checkpoint(key)))
    bad = (any(item["problems"] for item in chain) or ingested["edited"] or ingested["missing"]
           or "rejected" in outcomes.values())
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
