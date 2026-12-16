"""F7 demo 4, rollback refused: republishing an older bundle is refused.

Before: a stale bundle, republished, replaced the current policy on the next restart.
After:  the boundary has admitted revision 3. Revision 2, validly signed, is refused as a rollback.
"""

import tempfile
from pathlib import Path

from _common import gate, ok, publish, section, show
from fabric.gate import BundleRefused


def main() -> None:
    section("Rollback refused")
    with tempfile.TemporaryDirectory(prefix="fabric-rollback-") as tmp:
        tmp = Path(tmp)
        state = tmp / "state"
        bundle = publish(tmp, revision=3)
        admitted = gate(bundle, state).admit()
        show("before", f"boundary admitted revision {admitted.revision}")

        publish(tmp, revision=2)  # an older, validly signed bundle is republished in its place
        show("republished", "revision 2 (signed by the fabric key, a real bundle)")
        try:
            gate(bundle, state).admit()
        except BundleRefused as exc:
            show("after", f"refused: {exc}")
        else:
            raise AssertionError("a rolled-back bundle was admitted")
        ok("a validly signed older revision is refused: the boundary does not go backwards")


if __name__ == "__main__":
    main()
