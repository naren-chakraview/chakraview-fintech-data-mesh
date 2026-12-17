"""The fabric's drift report: which boundary runs which revision, and which are behind the highest published one (F4-5).

Each boundary writes its status to <FABRIC_STATUS_DIR>/<domain>.json on startup and on every pull. This module reads
those files and reports, per boundary, the revision it enforces. A boundary is behind when it runs a revision lower than
the highest revision any boundary has seen published, or when it has never reported (missing). The report is read-only:
it decides nothing and changes no bundle.

    python -m fabric.drift --status-dir <dir> [--domains accounts,risk-compliance,...]

Prints the report as JSON. Exit status is 1 when any boundary is behind or missing.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, Iterable, Optional

from .bundle import DOMAINS


def read_statuses(status_dir: Path) -> Dict[str, dict]:
    """domain -> the status that boundary last wrote. Unreadable files are reported as such, never skipped."""
    statuses: Dict[str, dict] = {}
    for path in sorted(Path(status_dir).glob("*.json")):
        try:
            statuses[path.stem] = json.loads(path.read_text())
        except ValueError:
            statuses[path.stem] = {"unreadable": f"{path.name} is not valid JSON"}
    return statuses


def drift_report(statuses: Dict[str, dict], expected: Optional[Iterable[str]] = None) -> dict:
    expected = sorted(expected) if expected is not None else sorted(DOMAINS)
    published = [s["published"]["revision"] for s in statuses.values()
                 if isinstance(s.get("published"), dict) and "revision" in s["published"]]
    running = {d: (s.get("enforcing") or {}).get("revision") for d, s in statuses.items()}
    seen = published + [rev for rev in running.values() if rev is not None]
    highest = max(seen) if seen else None

    boundaries = {}
    for domain in sorted(set(statuses) | set(expected)):
        status = statuses.get(domain)
        if status is None:
            boundaries[domain] = {"reported": False, "revision": None, "behind": True}
            continue
        enforcing = status.get("enforcing") or {}
        revision = enforcing.get("revision")
        boundaries[domain] = {
            "reported": True,
            "revision": revision,
            "manifest_sha256": enforcing.get("manifest_sha256"),
            "source": enforcing.get("source"),
            "last_pull_at": status.get("last_pull_at"),
            "fabric_unreachable_since": status.get("fabric_unreachable_since"),
            "last_refusal": status.get("last_refusal"),
            "behind": highest is not None and (revision is None or revision < highest),
        }
    behind = sorted(d for d, b in boundaries.items() if b["behind"])
    return {"highest_revision": highest, "boundaries": boundaries, "behind": behind, "in_sync": not behind}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--status-dir", required=True, type=Path)
    parser.add_argument("--domains", help="comma-separated boundaries that must report (default: all five)")
    args = parser.parse_args(argv)
    expected = [d for d in args.domains.split(",") if d] if args.domains else None
    report = drift_report(read_statuses(args.status_dir), expected)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["in_sync"] else 1


if __name__ == "__main__":
    sys.exit(main())
