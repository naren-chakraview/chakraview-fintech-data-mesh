"""F7 demo 7, drift: a boundary held on an older revision shows up in the drift report.

Before: a boundary that never restarted ran an old policy, and nothing reported it.
After:  revision 4 is published. The accounts boundary restarts and admits it. The risk-compliance boundary is held on
        revision 3, and its status reports the newer revision it is not enforcing.
"""

import tempfile
from pathlib import Path

from _common import gate, ok, publish, section, show


def main() -> None:
    section("Drift: a boundary held on an older revision")
    with tempfile.TemporaryDirectory(prefix="fabric-drift-") as tmp:
        tmp = Path(tmp)
        bundle = publish(tmp, revision=3)
        held = gate(bundle, tmp / "risk-state", domain="risk-compliance")
        held.admit()
        show("risk-compliance", "admitted revision 3 and is held there")

        publish(tmp, revision=4)
        restarted = gate(bundle, tmp / "accounts-state", domain="accounts")
        restarted.admit()
        show("accounts", "restarted and admitted revision 4")

        status = held.status()
        show("risk-compliance drift", "; ".join(status["drift"]))
        assert status["enforcing"]["revision"] == 3 and status["published"]["revision"] == 4
        assert any("revision 4 is published but not enforced" in line for line in status["drift"])
        assert restarted.status()["drift"] == []
        ok("the held boundary reports the newer revision it is not enforcing; the restarted one reports no drift")


if __name__ == "__main__":
    main()
