"""F7 demo 7, drift: a boundary held on an older revision shows up in the drift report.

Before: a boundary that never pulled ran an old policy, and nothing reported it.
After:  both boundaries run revision 3. Revision 4 is published. The accounts boundary pulls and activates it. The
        risk-compliance boundary has not pulled, so the drift report (the fabric's aggregator over the boundaries'
        status files) names it as behind revision 4. When it pulls, the report is in sync.
"""

import tempfile
from pathlib import Path

from _common import gate, ok, publish, section, show
from fabric.drift import drift_report, read_statuses


def main() -> None:
    section("Drift: a boundary held on an older revision")
    with tempfile.TemporaryDirectory(prefix="fabric-drift-") as tmp:
        tmp = Path(tmp)
        status_dir = tmp / "status"
        bundle = publish(tmp, revision=3)
        held = gate(bundle, tmp / "risk-state", domain="risk-compliance")
        held.status_dir = status_dir
        held.admit()
        current = gate(bundle, tmp / "accounts-state", domain="accounts")
        current.status_dir = status_dir
        current.admit()
        show("both boundaries", "admitted revision 3")

        publish(tmp, revision=4)
        result = current.pull()
        show("accounts pull", f"{result}: now enforcing revision {current.admitted.revision}")
        assert result == "activated" and current.admitted.revision == 4

        expected = ["accounts", "risk-compliance"]
        report = drift_report(read_statuses(status_dir), expected)
        show("drift report", f"highest revision {report['highest_revision']}, behind: {report['behind']}")
        assert report["highest_revision"] == 4 and report["behind"] == ["risk-compliance"]
        assert any("revision 4 is published but not enforced" in line for line in held.status()["drift"])

        result = held.pull()
        report = drift_report(read_statuses(status_dir), expected)
        show("risk-compliance pull", f"{result}: now enforcing revision {held.admitted.revision}")
        show("drift report, after", f"behind: {report['behind']}, in sync: {report['in_sync']}")
        assert result == "activated" and report["in_sync"] is True
        ok("the held boundary is named behind revision 4 until it pulls; the aggregator reports the drift and its end")


if __name__ == "__main__":
    main()
