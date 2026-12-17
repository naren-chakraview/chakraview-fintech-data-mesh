"""A boundary admits the governance bundle at startup and enforces only what it admitted (fabric F4).

Each test publishes the repo's policy into its own temp directory with the repo's fabric key (make trust-keys and
make fabric-sign provide them), so tests can tamper with their copy without touching the repo.
"""

import json
import shutil
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from fabric.bundle import collect, write_bundle  # noqa: E402
from fabric.gate import BundleRefused, FabricGate  # noqa: E402

FABRIC_KEY = REPO / "platform/fabric/keys/fabric.key"
ANCHORS = REPO / "platform/fabric/keys/anchors"
DOMAIN = "risk-compliance"


def _fabric_key():
    return serialization.load_pem_private_key(FABRIC_KEY.read_bytes(), password=None)


@pytest.fixture
def world(tmp_path):
    """A published bundle at tmp/bundle, the boundary's state dir, and a policy root the boundary can compare to."""
    bundle = tmp_path / "bundle"
    write_bundle(bundle, collect(REPO), _fabric_key(), revision=5)
    policy_root = tmp_path / "policy"
    shutil.copytree(REPO / "platform/governance", policy_root / "platform/governance")
    shutil.copytree(REPO / "domains", policy_root / "domains")
    shutil.copytree(REPO / "semantics", policy_root / "semantics")  # the shared core and its shapes (fabric G5)
    # The trust and gateways the boundary reads from its mounts (fabric G3): the bundle's copies must match them.
    shutil.copytree(REPO / "platform/lineage/trust-config", policy_root / "platform/lineage/trust-config")
    (policy_root / "tools/dev-gateway/out").mkdir(parents=True)
    shutil.copy(REPO / "tools/dev-gateway/out/gateways.json", policy_root / "tools/dev-gateway/out/gateways.json")
    return {"bundle": bundle, "state": tmp_path / "state", "policy_root": policy_root}


def gate(world, domain=DOMAIN):
    return FabricGate(bundle_dir=world["bundle"], anchors_dir=ANCHORS, state_dir=world["state"], domain=domain,
                      policy_root=world["policy_root"])


def test_a_published_bundle_is_admitted_and_kept_as_the_verified_copy(world):
    admitted = gate(world).admit()

    assert (admitted.revision, admitted.source) == (5, "source")
    assert (world["state"] / "bundle/manifest.json").exists()
    assert json.loads((world["state"] / "admitted.json").read_text())["revision"] == 5


def test_a_tampered_file_in_the_source_refuses_startup(world):
    target = next((world["bundle"] / "files/guardrails").glob("*.rego"))
    target.write_bytes(target.read_bytes() + b"\n# changed\n")

    with pytest.raises(BundleRefused, match="does not match its digest"):
        gate(world).admit()


def test_a_domain_rule_changed_under_a_re_signed_bundle_refuses_startup(world):
    """The fabric re-signs the bundle with its own key after changing a rule. The domain package refuses it."""
    rule = world["bundle"] / f"files/domains/{DOMAIN}/policy/risk-scores.rego"
    rule.write_bytes(rule.read_bytes() + b"\n# fabric edit\n")
    write_bundle(world["bundle"], collect_from_files(world["bundle"]), _fabric_key(), revision=6)

    with pytest.raises(BundleRefused, match="changed after the owner signed it"):
        gate(world).admit()


def collect_from_files(bundle_dir: Path):
    """The bundle's current contents as they sit on disk, so a re-signed publish keeps the edit."""
    return {str(p.relative_to(bundle_dir / "files")): p.read_bytes()
            for p in (bundle_dir / "files").rglob("*") if p.is_file()}


def test_a_bundle_signed_by_another_key_refuses_startup(world):
    write_bundle(world["bundle"], collect(REPO), Ed25519PrivateKey.generate(), revision=6)

    with pytest.raises(BundleRefused, match="signature does not verify"):
        gate(world).admit()


def test_a_rolled_back_bundle_is_refused(world):
    gate(world).admit()  # the boundary has admitted revision 5
    write_bundle(world["bundle"], collect(REPO), _fabric_key(), revision=4)

    with pytest.raises(BundleRefused, match="rollback refused: revision 4 is older than the admitted 5"):
        gate(world).admit()


def test_the_same_revision_with_different_content_is_refused(world):
    gate(world).admit()
    changed = collect(REPO)
    changed[f"domains/{DOMAIN}/policy/risk-scores.rego"] = b"package x\n"  # not a valid package for this domain
    write_bundle(world["bundle"], changed, _fabric_key(), revision=5)

    with pytest.raises(BundleRefused):
        gate(world).admit()


def test_with_the_fabric_down_the_boundary_admits_its_verified_copy(world):
    gate(world).admit()
    shutil.rmtree(world["bundle"])  # the fabric publishes nothing any more

    admitted = gate(world).admit()

    assert (admitted.revision, admitted.source) == (5, "cache")


def test_with_the_fabric_down_and_no_verified_copy_the_boundary_refuses_startup(world):
    shutil.rmtree(world["bundle"])

    with pytest.raises(BundleRefused, match="no verified copy to fall back on"):
        gate(world).admit()


def test_a_tampered_source_is_refused_even_when_a_verified_copy_exists(world):
    gate(world).admit()
    target = world["bundle"] / f"files/domains/{DOMAIN}/policy/risk-scores.rego"
    target.write_bytes(target.read_bytes() + b"\n# edit\n")

    with pytest.raises(BundleRefused):
        gate(world).admit()


def test_a_local_rule_edit_does_not_change_what_is_enforced(world):
    """Rules are OPA's, loaded from the verified bundle (fabric G1b). The boundary's own copy of a rule is not read."""
    rule = world["policy_root"] / f"domains/{DOMAIN}/policy/risk-scores.rego"
    rule.write_bytes(rule.read_bytes() + b"\n# local edit\n")

    g = gate(world)
    g.admit()

    assert g.active_policy()[f"domains/{DOMAIN}/policy/risk-scores.rego"] == \
        (REPO / "domains" / DOMAIN / "policy" / "risk-scores.rego").read_bytes()


def test_a_missing_local_rule_does_not_stop_admission(world):
    (world["policy_root"] / f"domains/{DOMAIN}/policy/risk-scores.rego").unlink()

    assert gate(world).admit().revision == 5


def test_a_contract_copy_that_differs_from_the_bundle_is_refused(world):
    """The boundary's code reads its own product fields from its image, so a contract the bundle changed is refused until
    the image matches it. This is the one place the boundary still compares its copy with the bundle (fabric G1b)."""
    product = world["policy_root"] / f"domains/{DOMAIN}/data-products/risk-scores.yaml"
    text = product.read_text()
    assert "risk-review-agent" in text
    product.write_text(text.replace("risk-review-agent", "some-other-agent", 1))  # a contract field the image now differs in

    with pytest.raises(BundleRefused, match="contracts.json differs"):
        gate(world).admit()


def test_the_boundary_compares_only_its_own_domain(world):
    """A local edit to another domain is not this boundary's business: its OPA does not load it."""
    other = world["policy_root"] / "domains/accounts/policy/customer-intake.rego"
    other.write_bytes(other.read_bytes() + b"\n# another domain\n")

    assert gate(world).admit().revision == 5


def test_status_reports_the_enforced_revision_and_no_drift_when_nothing_changed(world):
    g = gate(world)
    g.admit()

    report = g.status()

    assert report["enforcing"]["revision"] == 5
    assert report["published"] == {"revision": 5}
    assert report["drift"] == []


def test_status_reports_a_newer_bundle_that_is_published_but_not_enforced(world):
    g = gate(world)
    g.admit()
    write_bundle(world["bundle"], collect(REPO), _fabric_key(), revision=6)

    report = g.status()

    assert report["published"] == {"revision": 6}
    assert any("revision 6 is published but not enforced" in line for line in report["drift"])


def test_status_lists_the_files_that_differ_from_the_enforced_bundle(world):
    g = gate(world)
    g.admit()
    changed = collect(REPO)
    changed[f"domains/{DOMAIN}/policy/risk-scores.rego"] = b"package changed\n"
    write_bundle(world["bundle"], changed, _fabric_key(), revision=6)

    drift = " ".join(g.status()["drift"])

    assert "file(s) differ from what is enforced" in drift


def test_status_with_the_fabric_down_still_reports_what_is_enforced(world):
    g = gate(world)
    g.admit()
    shutil.rmtree(world["bundle"])

    report = g.status()

    assert report["enforcing"]["revision"] == 5
    assert "unavailable" in report["published"]


def test_the_container_entrypoint_refuses_to_start_without_a_bundle(monkeypatch):
    from boundary.main import get_app

    monkeypatch.setenv("DOMAIN", DOMAIN)
    monkeypatch.delenv("FABRIC_BUNDLE_DIR", raising=False)

    with pytest.raises(RuntimeError, match="FABRIC_BUNDLE_DIR is required"):
        get_app()


# --- the trust and gateways the boundary verifies with are the bundle's (fabric G3) ----------------------------------

def test_a_gateway_list_that_differs_from_the_boundarys_mount_is_refused(world):
    mounted = world["policy_root"] / "tools/dev-gateway/out/gateways.json"
    mounted.write_bytes(mounted.read_bytes().replace(b"{", b"{ ", 1))  # the same meaning, different bytes

    with pytest.raises(BundleRefused, match="delegation/gateways.json differs"):
        gate(world).admit()


def test_a_trust_key_the_boundary_does_not_mount_is_refused(world):
    key = next((world["policy_root"] / "platform/lineage/trust-config").glob("*.pub"))
    key.unlink()

    with pytest.raises(BundleRefused, match="differs"):
        gate(world).admit()


def test_the_trust_and_gateways_in_the_bundle_match_the_mounts_it_is_built_from(world):
    assert gate(world).admit().revision == 5  # the fixture's mounts are copies of the repository's, so they agree
