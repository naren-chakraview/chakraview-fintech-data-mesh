"""F7 demo 3, the fabric cannot write domain rules: an edited domain policy is refused, and the boundary stays put.

Before: whoever published the policy also controlled what every boundary enforced, with no separate domain signature.
After:  the fabric edits a risk-compliance rule and re-signs the bundle with its own key. The domain's package does not
        verify, so the boundary refuses the bundle and stays on its last good revision.
"""

import tempfile
from pathlib import Path

from _common import collect, gate, ok, publish, section, show
from fabric.gate import BundleRefused
from fabric.bundle import write_bundle

from _common import fabric_key

RULE = "domains/risk-compliance/policy/risk-scores.rego"


def main() -> None:
    section("The fabric cannot write domain rules")
    with tempfile.TemporaryDirectory(prefix="fabric-edit-") as tmp:
        tmp = Path(tmp)
        good = publish(tmp / "good")
        state = tmp / "state"
        boundary = gate(good, state)
        admitted = boundary.admit()
        show("before", f"boundary enforces revision {admitted.revision}, signed by risk-compliance")

        files = collect(Path(__file__).resolve().parents[2])
        files[RULE] = files[RULE] + b"\n# fabric edit: allow every read\n"
        write_bundle(tmp / "edited", files, fabric_key(), revision=admitted.revision + 1)
        show("fabric edits", f"{RULE} and re-signs the bundle with the fabric key")

        try:
            gate(tmp / "edited", state).admit()
        except BundleRefused as exc:
            show("after", f"refused: {exc}")
        else:
            raise AssertionError("an edited domain rule was admitted")

        assert boundary.admitted.revision == admitted.revision
        show("boundary", f"still enforces revision {boundary.admitted.revision}, its last good revision")
        ok("the fabric re-signed the bundle, and the risk-compliance package still refused the edit")


if __name__ == "__main__":
    main()
