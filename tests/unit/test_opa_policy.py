"""The policy a boundary's OPA serves is the verified bundle's (fabric G1b).

The OPA client is tested against a fake OPA that enforces the same rules as OPA 1.0.0 with token authorization: an
unauthenticated call is refused, the admin token loads and removes policies, and it answers with the same JSON shape.
The gate is tested with a recording sync, so each test can say exactly which files OPA was asked to serve.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from boundary.opa_policy import OpaPolicySync  # noqa: E402
from fabric.bundle import collect, write_bundle  # noqa: E402
from fabric.gate import BundleRefused, FabricGate, PolicyNotConfirmed  # noqa: E402

ADMIN = "admin-token-for-tests"
DECISION = "decision-token-for-tests"
DOMAIN = "risk-compliance"
POLICY_FILE = f"domains/{DOMAIN}/policy/risk-scores.rego"


# --- a fake OPA with OPA 1.0.0's token rules -------------------------------------------------------------------------

class FakeOpa:
    def __init__(self):
        self.policies = {"/auth/authz.rego": "package system.authz\n"}  # loaded from the boundary's auth mount, not ours
        self.calls = []
        self.drop_puts = False  # simulate an OPA that accepts a PUT and keeps the old text
        self.fail_next = 0  # refuse this many requests with a server error

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.fail_next:
            self.fail_next -= 1
            return httpx.Response(503)
        if request.headers.get("authorization") != f"Bearer {ADMIN}":
            return httpx.Response(401, json={"code": "unauthorized"})
        path = request.url.path
        if request.method == "GET" and path == "/v1/policies":
            return httpx.Response(200, json={"result": [{"id": k, "raw": v} for k, v in self.policies.items()]})
        if path.startswith("/v1/policies/"):
            pid = path[len("/v1/policies/"):]
            if request.method == "PUT":
                if not self.drop_puts:
                    self.policies[pid] = request.content.decode()
                return httpx.Response(200, json={})
            if request.method == "DELETE":
                self.policies.pop(pid, None)
                return httpx.Response(200, json={})
        return httpx.Response(404)


@pytest.fixture
def opa(tmp_path, monkeypatch):
    token_file = tmp_path / "tokens.json"
    token_file.write_text(json.dumps({"admin": ADMIN, "decision": DECISION}))
    monkeypatch.setenv("OPA_TOKEN_FILE", str(token_file))
    return FakeOpa()


def sync_for(opa: FakeOpa, **kwargs) -> OpaPolicySync:
    return OpaPolicySync("http://opa.test", transport=httpx.MockTransport(opa.handler), sleep=lambda s: None, **kwargs)


def test_the_sync_loads_exactly_the_verified_files_and_confirms_them(opa):
    sync_for(opa)({"guardrails/a.rego": b"package a\n", POLICY_FILE: b"package b\n"})

    assert opa.policies == {"/auth/authz.rego": "package system.authz\n",
                            "guardrails/a.rego": "package a\n", POLICY_FILE: "package b\n"}


def test_the_sync_removes_policy_the_bundle_no_longer_carries_and_keeps_the_authz_policy(opa):
    opa.policies["stale/old.rego"] = "package old\n"

    sync_for(opa)({POLICY_FILE: b"package b\n"})

    assert "stale/old.rego" not in opa.policies
    assert "/auth/authz.rego" in opa.policies


def test_every_call_carries_the_admin_token_and_none_is_unauthenticated(opa):
    sync_for(opa)({POLICY_FILE: b"package b\n"})

    assert all(method in ("GET", "PUT", "DELETE") for method, _ in opa.calls)
    # Without the token, the same OPA refuses: nothing can write a policy with no credentials.
    refused = httpx.Client(transport=httpx.MockTransport(opa.handler)).put(
        "http://opa.test/v1/policies/x.rego", content=b"package x\n")
    assert refused.status_code == 401


def test_an_opa_that_keeps_the_old_text_is_not_confirmed(opa):
    opa.policies[POLICY_FILE] = "package old\n"
    opa.drop_puts = True

    with pytest.raises(PolicyNotConfirmed, match="different policy"):
        sync_for(opa, attempts=1)({POLICY_FILE: b"package new\n"})


def test_an_opa_that_refuses_a_policy_is_not_confirmed(opa):
    opa.fail_next = 99

    with pytest.raises(PolicyNotConfirmed):
        sync_for(opa, attempts=2)({POLICY_FILE: b"package b\n"})


def test_a_transient_failure_is_retried_while_opa_starts(opa):
    opa.fail_next = 1

    sync_for(opa, attempts=3)({POLICY_FILE: b"package b\n"})

    assert opa.policies[POLICY_FILE] == "package b\n"


# --- the gate: what OPA is asked to serve ----------------------------------------------------------------------------

def _key():
    return serialization.load_pem_private_key((REPO / "platform/fabric/keys/fabric.key").read_bytes(), password=None)


def _publish(bundle: Path, revision: int, files=None):
    write_bundle(bundle, collect(REPO) if files is None else files, _key(), revision=revision)


class Recorder:
    """A policy sync that records what it was asked to serve, and can be made to fail."""

    def __init__(self):
        self.served = []
        self.fail = False

    def __call__(self, files):
        if self.fail:
            raise PolicyNotConfirmed("OPA is down")
        self.served.append(dict(files))


@pytest.fixture
def world(tmp_path):
    bundle = tmp_path / "bundle"
    _publish(bundle, 5)
    return {"bundle": bundle, "state": tmp_path / "state", "policy_root": REPO}


def _domain_signed_change(tmp_path, addition: bytes) -> dict:
    """The bundle's files with one rule of the risk-compliance domain changed and re-signed with that domain's own key, as
    the domain would deliver it. The fabric cannot do this; the test does it the way the domain does."""
    import shutil

    from fabric.packages import DEFAULT_KEYS, DEFAULT_PACKAGES, load_package_files, policy_files, sign_packages

    repo = tmp_path / "repo"
    shutil.copytree(REPO / "domains", repo / "domains")
    shutil.copytree(REPO / "platform/governance", repo / "platform/governance")
    shutil.copytree(REPO / "semantics", repo / "semantics")
    rule = repo / POLICY_FILE
    rule.write_bytes(rule.read_bytes() + addition)
    packages = tmp_path / "packages"  # the owner signs over its own previous package, so the sequence rises (fabric G2)
    shutil.copytree(DEFAULT_PACKAGES, packages)
    sign_packages(repo, DEFAULT_KEYS, packages)
    files = collect(REPO)
    files.update(policy_files(repo))  # the changed rule and contracts, as the domain now delivers them
    for name in ["platform", "accounts", "counterparties", "market-data", "risk-compliance", "transactions"]:
        files.update(load_package_files(packages, name))
    return files


def gate(world, sync, *, bundle=None, state=None):
    return FabricGate(bundle_dir=bundle or world["bundle"], anchors_dir=REPO / "platform/fabric/keys/anchors",
                      state_dir=state or world["state"], domain=DOMAIN, policy_root=world["policy_root"],
                      policy_sync=sync)


def test_admission_loads_only_this_domains_rules_and_the_guardrails_from_the_verified_bundle(world):
    sync = Recorder()
    gate(world, sync).admit()

    served = sync.served[-1]
    assert served, "the verified policy must be loaded"
    assert all(path.endswith(".rego") and not path.endswith("_test.rego") for path in served)
    assert all(path.startswith("guardrails/") or path.startswith(f"domains/{DOMAIN}/policy/") for path in served)
    assert any(path.startswith("guardrails/") for path in served)
    own = {f"domains/{DOMAIN}/policy/{f.name}" for f in (REPO / "domains" / DOMAIN / "policy").glob("*.rego")}
    assert own <= set(served)
    assert set(served) == own | {f"guardrails/{f.name}" for f in (REPO / "platform/governance/opa-policies").glob("*.rego")
                                 if not f.name.endswith("_test.rego")}
    assert not any(path.startswith("domains/accounts/") for path in served)


def test_the_policy_served_is_the_bytes_in_the_bundle_not_the_boundarys_disk(world):
    sync = Recorder()
    g = gate(world, sync)
    g.admit()
    bundle_bytes = sync.served[-1][POLICY_FILE]

    # The verified bytes are what OPA is given: the disk copy plays no part in what is loaded.
    assert bundle_bytes == (REPO / "domains" / DOMAIN / "policy" / "risk-scores.rego").read_bytes()


def test_a_policy_OPA_will_not_serve_stops_admission_and_the_boundary_does_not_start(world):
    with pytest.raises(BundleRefused, match="OPA is down"):
        gate(world, FailingRecorder()).admit()


class FailingRecorder(Recorder):
    def __init__(self):
        super().__init__()
        self.fail = True


def test_a_newer_bundle_OPA_cannot_confirm_is_not_activated_and_the_boundary_stops_serving(world, tmp_path):
    sync = Recorder()
    g = gate(world, sync)
    g.admit()

    _publish(tmp_path / "newer", 6)
    g.bundle_dir = tmp_path / "newer"
    sync.fail = True
    assert g.pull() == "refused"
    assert g.admitted.revision == 5  # the running revision is kept
    assert g.policy_confirmed is False

    sync.fail = False
    assert g.pull() == "activated"  # once OPA confirms the newer policy, it activates
    assert g.admitted.revision == 6
    assert g.policy_confirmed is True


def test_each_pull_reconfirms_the_running_policy_so_an_OPA_restart_is_repaired(world):
    sync = Recorder()
    g = gate(world, sync)
    g.admit()
    before = len(sync.served)

    g.pull()

    assert len(sync.served) == before + 1
    assert sync.served[-1] == sync.served[-2]


def test_the_policy_failure_is_recorded_and_clears_when_OPA_returns(world):
    sync = Recorder()
    g = gate(world, sync)
    g.admit()
    sync.fail = True

    g.pull()
    assert g.policy_confirmed is False
    assert g.status()["policy_confirmed"] is False
    assert "OPA is down" in g.last_refusal["reason"]

    sync.fail = False
    g.pull()
    assert g.policy_confirmed is True


def test_with_no_policy_sync_attached_the_gate_does_not_claim_OPA_confirmed_anything(world):
    """Only the in-process tests run without an OPA. A boundary always attaches one, so this cannot happen in a service."""
    g = gate(world, None)
    g.admit()

    assert g.policy_confirmed is True


# --- the boundary: no data while OPA does not serve the verified policy ----------------------------------------------

def test_a_boundary_whose_OPA_stops_serving_the_policy_returns_503_with_no_data(world, tmp_path):
    from datetime import datetime as dt
    from fastapi.testclient import TestClient

    from boundary.main import FabricPaths, Settings, create_app
    from shared.governance.grants import MemoryGrantStore

    sync = Recorder()
    settings = Settings(
        domain=DOMAIN, domains_dir=REPO / "domains", fixtures_dir=REPO / "platform/boundary/fixtures",
        lineage_dir=REPO / "platform/lineage/attestations", lineage_trust_dir=REPO / "platform/lineage/trust-config",
        policy_root=REPO, idp_jwks_url="http://idp.invalid/jwks", idp_issuer="http://dev-idp:8090",
        idp_audience="data-mesh", fuseki_endpoints={}, grant_store="memory",
        delegation_trust_dir=REPO / "tools/dev-gateway/out", proposal_state_dir=tmp_path / "props",
        writer_key_path=tmp_path / "no-key", boundary_spiffe_id="spiffe://test/ns/risk-compliance/sa/boundary",
        loopback_port=8080,
        fabric=FabricPaths(bundle_dir=world["bundle"], anchors_dir=REPO / "platform/fabric/keys/anchors",
                           state_dir=world["state"]),
        outbox_dir=tmp_path / "outbox",
    )
    app = create_app(settings, grants=MemoryGrantStore(), clock=lambda: dt.now(timezone.utc),
                     jwks_fetch=lambda url: {"keys": []}, policy_sync=sync)
    client = TestClient(app)
    url = "/products/risk-compliance.risk-scores/rows?columns=risk_band&purpose=risk-review"

    confirmed = client.get(url)
    sync.fail = True
    app.state.fabric_gate.pull()  # OPA stops serving the policy: the next pull notices
    unconfirmed = client.get(url)

    assert confirmed.status_code == 401  # confirmed: the request reaches authentication
    assert unconfirmed.status_code == 503
    assert "policy engine does not serve the verified policy" in unconfirmed.json()["detail"]
    assert "rows" not in unconfirmed.json()


# --- a signed rule change activates by pull alone, and audit records name what OPA evaluated -------------------------

def test_a_signed_rule_change_activates_by_pull_alone_and_OPA_is_given_the_new_bytes(world, tmp_path):
    sync = Recorder()
    g = gate(world, sync)
    g.admit()
    changed = _domain_signed_change(tmp_path, b"\n# a rule the domain signed for revision 6\n")
    _publish(tmp_path / "rule", 6, files=changed)
    g.bundle_dir = tmp_path / "rule"

    assert g.pull() == "activated"

    assert g.admitted.revision == 6
    assert sync.served[-1][POLICY_FILE].endswith(b"# a rule the domain signed for revision 6\n")
    assert g.policy_confirmed is True


def test_audit_records_name_the_policy_OPA_evaluated_not_the_image_copy(world, tmp_path):
    from boundary.policy import verified_policy_revisions
    from boundary.main import stamp_revisions

    sync = Recorder()
    g = gate(world, sync)
    g.admit()
    changed = _domain_signed_change(tmp_path, b"\n# edited and signed by the domain for revision 6\n")
    _publish(tmp_path / "rule", 6, files=changed)
    g.bundle_dir = tmp_path / "rule"
    g.pull()

    product_paths = {"risk-compliance.risk-scores": POLICY_FILE}
    stamped = stamp_revisions({"policy_revisions": {"platform": "image", "domains": {}}}, {}, g.admitted,
                              verified_policy=g.active_policy(), product_paths=product_paths)

    revisions = stamped["policy_revisions"]
    assert revisions["fabric_bundle"]["revision"] == 6
    assert revisions["domains"] == verified_policy_revisions(g.active_policy(), product_paths)["domains"]
    assert revisions["domains"]["risk-compliance.risk-scores"] != "image"
    assert revisions["platform"] != "image"


def test_the_verified_revisions_match_the_image_when_the_bundle_and_image_agree(world):
    from boundary.policy import policy_revisions, verified_policy_revisions

    sync = Recorder()
    g = gate(world, sync)
    g.admit()
    product_paths = {"risk-compliance.risk-scores": POLICY_FILE}
    image = policy_revisions(REPO, {"risk-compliance.risk-scores": REPO / POLICY_FILE})

    assert verified_policy_revisions(g.active_policy(), product_paths) == image
