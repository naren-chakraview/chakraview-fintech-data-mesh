"""F7 demo 2, fabric down: boundaries keep enforcing, the outage is recorded, and the next good pull clears it.

Before: when the control plane went down, nothing said what was still safe to run on.
After:  the boundary pulls the bundle on its interval. With the fabric stopped, the pull finds no source, the boundary
        keeps enforcing its last good bundle (the allowed read still passes, the forbidden one still fails), and it
        records fabric_unreachable_since. When the fabric is back, the next pull confirms the same revision and
        clears it.
"""

import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

from _common import gate, ok, publish, section, show
from shared.testing.harness import AGENT_SPIFFE_ID, open_proposal_stack

ANALYST = "risk.analyst@chakra.fintech"
ROLES = ["risk_analyst"]
RISK = "risk-compliance.risk-scores"
PURPOSE = "risk-review"


def read(stack, columns: str):
    headers = stack.delegated_headers(ANALYST, ROLES, [AGENT_SPIFFE_ID])
    return stack.boundary().get(f"/products/{RISK}/rows?columns={columns}&purpose={PURPOSE}", headers=headers)


def main() -> None:
    section("Fabric down: the boundary keeps enforcing")
    with tempfile.TemporaryDirectory(prefix="fabric-down-") as tmp:
        tmp = Path(tmp)
        bundle = publish(tmp)
        saved = tmp / "saved-bundle"
        shutil.copytree(bundle, saved)  # the bytes the fabric published: what it serves again when it is back
        state = tmp / "state"
        boundary = gate(bundle, state)
        admitted = boundary.admit()
        show("before", f"admitted revision {admitted.revision} from the published bundle")

        with open_proposal_stack(tmp / "stack") as stack:
            stack.grants.create(subject=ANALYST, workload_spiffe_id=AGENT_SPIFFE_ID, product_id=RISK,
                                columns=["customer_iri", "risk_band", "scored_at"], purpose=PURPOSE,
                                expires_at=stack.now + timedelta(hours=1))
            allowed = read(stack, "customer_iri,risk_band,scored_at")
            forbidden = read(stack, "customer_iri,fraud_score")
            assert allowed.status_code == 200, allowed.text
            assert forbidden.status_code == 403, forbidden.status_code
            show("fabric up", f"allowed read {allowed.status_code}, forbidden read {forbidden.status_code}")

            shutil.rmtree(bundle)  # the fabric stops publishing
            result = boundary.pull()
            show("fabric down", f"pull: {result}; outage since {boundary.fabric_unreachable_since}")
            assert result == "unreachable" and boundary.fabric_unreachable_since is not None
            assert boundary.admitted.revision == admitted.revision  # still the last good bundle

            allowed = read(stack, "customer_iri,risk_band,scored_at")
            forbidden = read(stack, "customer_iri,fraud_score")
            assert allowed.status_code == 200, allowed.text
            assert forbidden.status_code == 403, forbidden.status_code
            show("fabric down, enforced", f"allowed read {allowed.status_code}, forbidden read {forbidden.status_code}")

        shutil.copytree(saved, bundle)  # the fabric is back, serving the same published bundle
        result = boundary.pull()
        show("fabric back", f"pull: {result}; outage since {boundary.fabric_unreachable_since}")
        assert result == "unchanged" and boundary.fabric_unreachable_since is None
        ok("enforcement continued with the fabric down, the outage was recorded, and the next pull cleared it")


if __name__ == "__main__":
    main()
