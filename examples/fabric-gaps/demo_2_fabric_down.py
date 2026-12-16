"""F7 demo 2, fabric down: boundaries keep enforcing, and a boundary restarts from its verified copy.

Before: when the control plane went down, nothing said what was still safe to run on.
After:  the boundary admitted the bundle once. With the fabric stopped, it starts from its verified copy and the
        allowed read still passes and the forbidden one still fails. When the fabric is back, the same revision is
        admitted from the source.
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
        admitted = gate(bundle, state).admit()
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
            from_copy = gate(bundle, state).admit()
            show("fabric down", f"boundary restarts from its verified copy (source: {from_copy.source})")
            assert from_copy.source == "cache" and from_copy.revision == admitted.revision

            allowed = read(stack, "customer_iri,risk_band,scored_at")
            forbidden = read(stack, "customer_iri,fraud_score")
            assert allowed.status_code == 200, allowed.text
            assert forbidden.status_code == 403, forbidden.status_code
            show("fabric down, enforced", f"allowed read {allowed.status_code}, forbidden read {forbidden.status_code}")

        shutil.copytree(saved, bundle)  # the fabric is back, serving the same published bundle
        back = gate(bundle, state).admit()
        show("fabric back", f"admitted revision {back.revision} from the source (source: {back.source})")
        assert back.source == "source" and back.revision == admitted.revision
        ok("enforcement continued with the fabric down, and the same revision is admitted when it returns")


if __name__ == "__main__":
    main()
