"""Collect the audit store into the fabric's evidence log, and checkpoint it.

    python -m fabric.collect --es-url http://elasticsearch:9200 --log-dir <dir> [--checkpoint --fabric-key <pem>]

Reads the audit index (read-only), ingests every record the log does not have yet, and reports the records that were
edited or deleted in the audit store since they were logged. The boundaries do not wait for this: a fabric that is
down or slow never holds up a read.
"""

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from typing import List, Tuple

from cryptography.hazmat.primitives import serialization

from .evidence import EvidenceLog

AUDIT_INDEX = "governance-audit"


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
    parser.add_argument("--es-url", required=True)
    parser.add_argument("--log-dir", required=True, type=Path)
    parser.add_argument("--checkpoint", action="store_true", help="sign the log's head with the fabric key")
    parser.add_argument("--fabric-key", type=Path,
                        default=Path(__file__).resolve().parent / "keys/fabric.key")
    args = parser.parse_args(argv)

    log = EvidenceLog(args.log_dir)
    report = log.ingest(fetch_audit(args.es_url))
    print(json.dumps({"ingested": len(report["new"]), "edited": report["edited"], "missing": report["missing"]}))
    if args.checkpoint:
        key = serialization.load_pem_private_key(args.fabric_key.read_bytes(), password=None)
        print(json.dumps(log.checkpoint(key)))
    return 1 if report["edited"] or report["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
