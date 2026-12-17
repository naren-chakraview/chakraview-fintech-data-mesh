"""The boundary at run time (fabric F4): pulls, atomic activation, outages, max staleness, the admin listener, drift.

Each test publishes the repo's policy into its own temp directory with the repo's fabric key (make trust-keys and
make fabric-sign provide them), so tests can change their copy without touching the repo.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from fabric.bundle import collect, write_bundle  # noqa: E402
from fabric.drift import drift_report, read_statuses  # noqa: E402
from fabric.gate import FabricGate, max_staleness_from_env, pull_interval_from_env, run_pulls  # noqa: E402

FABRIC_KEY = REPO / "platform/fabric/keys/fabric.key"
ANCHORS = REPO / "platform/fabric/keys/anchors"
DOMAIN = "risk-compliance"
RISK = "risk-compliance.risk-scores"


def _fabric_key():
    return serialization.load_pem_private_key(FABRIC_KEY.read_bytes(), password=None)


def publish(bundle: Path, revision: int, files=None) -> None:
    write_bundle(bundle, collect(REPO) if files is None else files, _fabric_key(), revision=revision)


@pytest.fixture
def world(tmp_path):
    """A published bundle at tmp/bundle (revision 5), the state and status dirs, and the policy root to compare to."""
    bundle = tmp_path / "bundle"
    publish(bundle, 5)
    policy_root = tmp_path / "policy"
    shutil.copytree(REPO / "platform/governance", policy_root / "platform/governance")
    shutil.copytree(REPO / "domains", policy_root / "domains")
    shutil.copytree(REPO / "semantics", policy_root / "semantics")  # the shared core and its shapes (fabric G5)
    # The trust and gateways the boundary reads from its mounts (fabric G3): the bundle's copies must match them.
    shutil.copytree(REPO / "platform/lineage/trust-config", policy_root / "platform/lineage/trust-config")
    (policy_root / "tools/dev-gateway/out").mkdir(parents=True)
    shutil.copy(REPO / "tools/dev-gateway/out/gateways.json", policy_root / "tools/dev-gateway/out/gateways.json")
    return {"bundle": bundle, "state": tmp_path / "state", "status": tmp_path / "status",
            "policy_root": policy_root, "tmp": tmp_path}


def gate(world, domain=DOMAIN, state=None, max_staleness=None):
    return FabricGate(bundle_dir=world["bundle"], anchors_dir=ANCHORS, state_dir=state or world["state"],
                      domain=domain, policy_root=world["policy_root"], status_dir=world["status"],
                      max_staleness_seconds=max_staleness)


T0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


# --- pulls and atomic activation ---------------------------------------------------------------------------------

def test_a_pull_activates_a_newer_verified_bundle_in_one_step(world):
    g = gate(world)
    before = g.admit()

    publish(world["bundle"], 6)
    result = g.pull(T0)

    assert result == "activated"
    assert g.admitted.revision == 6
    assert g.admitted is not before and before.revision == 5  # the old object is untouched: swapped, not edited
    assert json.loads((world["state"] / "admitted.json").read_text())["revision"] == 6


def test_a_pull_that_fails_verification_leaves_the_running_bundle_exactly_as_it_was(world):
    g = gate(world)
    g.admit()
    running = g.admitted

    publish(world["bundle"], 6)
    target = next((world["bundle"] / "files/guardrails").glob("*.rego"))
    target.write_bytes(target.read_bytes() + b"\n# tampered after signing\n")
    result = g.pull(T0)

    assert result == "refused"
    assert g.admitted is running and g.admitted.revision == 5


# --- rollback: lower and equal revisions on a pull ---------------------------------------------------------------

def test_a_pull_refuses_a_lower_revision(world):
    g = gate(world)
    g.admit()

    publish(world["bundle"], 4)
    result = g.pull(T0)

    assert result == "refused"
    assert g.admitted.revision == 5
    assert g.last_refusal["revision"] == 4
    assert "rollback refused: revision 4 is older than the admitted 5" in g.last_refusal["reason"]


def test_a_pull_refuses_an_equal_revision_with_different_content(world):
    g = gate(world)
    g.admit()
    changed = collect(REPO)
    changed["ontology/identity-params.json"] = b'{"audience": "other"}\n'  # re-signed, same revision, different content

    publish(world["bundle"], 5, changed)
    result = g.pull(T0)

    assert result == "refused"
    # The core steward's signature no longer covers the edited file, so the package refuses it before the revision check.
    assert "core: a file changed after the owner signed it: ontology/identity-params.json" in g.last_refusal["reason"]


def test_a_pull_never_activates_the_running_revision_again(world):
    g = gate(world)
    g.admit()

    result = g.pull(T0)

    assert result == "unchanged"  # confirmed, not re-activated
    assert g.admitted.revision == 5 and g.last_refusal is None


def test_a_restart_admits_the_same_revision_and_digest_again(world):
    gate(world).admit()

    again = gate(world).admit()

    assert (again.revision, again.source) == (5, "source")


# --- outage: fabric_unreachable_since -----------------------------------------------------------------------------

def test_an_absent_source_sets_fabric_unreachable_since_and_keeps_enforcing(world):
    g = gate(world)
    g.admit()
    shutil.rmtree(world["bundle"])

    first = g.pull(T0)
    second = g.pull(T0 + timedelta(minutes=5))

    assert first == second == "unreachable"
    assert g.fabric_unreachable_since == T0.isoformat()  # the first failure, not the latest one
    assert g.admitted.revision == 5


def test_the_next_good_pull_clears_fabric_unreachable_since(world):
    g = gate(world)
    g.admit()
    saved = world["tmp"] / "saved"
    shutil.copytree(world["bundle"], saved)  # the bytes the fabric published: it serves them again when it is back
    shutil.rmtree(world["bundle"])
    g.pull(T0)

    shutil.copytree(saved, world["bundle"])
    result = g.pull(T0 + timedelta(minutes=5))

    assert result == "unchanged"
    assert g.fabric_unreachable_since is None


def test_an_invalid_source_is_an_outage_too_and_never_fails_open(world):
    g = gate(world)
    g.admit()
    publish(world["bundle"], 6)
    target = next((world["bundle"] / "files/guardrails").glob("*.rego"))
    target.write_bytes(target.read_bytes() + b"\n# tampered\n")

    result = g.pull(T0)

    assert result == "refused"
    assert g.fabric_unreachable_since == T0.isoformat()
    assert g.admitted.revision == 5


def test_a_rollback_refusal_is_not_an_outage(world):
    g = gate(world)
    g.admit()
    publish(world["bundle"], 4)

    g.pull(T0)

    assert g.fabric_unreachable_since is None


def test_a_restart_with_the_fabric_down_records_the_outage_from_startup(world):
    gate(world).admit()
    shutil.rmtree(world["bundle"])

    restarted = gate(world)
    restarted.admit(now=T0)

    assert restarted.admitted.source == "cache"
    assert restarted.fabric_unreachable_since == T0.isoformat()


# --- max staleness: off by default, fail closed when set ----------------------------------------------------------

def test_max_staleness_is_off_by_default(monkeypatch):
    monkeypatch.delenv("FABRIC_MAX_STALENESS_SECONDS", raising=False)
    assert max_staleness_from_env() is None


def test_with_max_staleness_off_a_boundary_keeps_enforcing_indefinitely(world):
    g = gate(world)
    g.admit()
    shutil.rmtree(world["bundle"])
    g.pull(T0)

    assert g.is_stale(T0 + timedelta(days=3650)) is False


def test_with_max_staleness_set_the_boundary_is_stale_past_the_limit(world):
    g = gate(world, max_staleness=60)
    g.admit(now=T0)

    assert g.is_stale(T0 + timedelta(seconds=30)) is False
    assert g.is_stale(T0 + timedelta(seconds=61)) is True


def test_the_staleness_setting_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("FABRIC_MAX_STALENESS_SECONDS", "900")
    assert max_staleness_from_env() == 900.0
    monkeypatch.setenv("FABRIC_MAX_STALENESS_SECONDS", "0")
    with pytest.raises(ValueError):
        max_staleness_from_env()


def test_the_pull_interval_defaults_to_sixty_seconds(monkeypatch):
    monkeypatch.delenv("FABRIC_PULL_INTERVAL_SECONDS", raising=False)
    assert pull_interval_from_env() == 60.0


def test_a_stale_boundary_refuses_data_reads_with_503_before_anything_else(world, monkeypatch):
    """Through the app: a stale boundary answers 503 to a caller with no credentials, and a fresh one answers 401."""
    from fastapi.testclient import TestClient

    from boundary.main import Settings, FabricPaths, create_app
    from shared.governance.grants import MemoryGrantStore

    def app_for(max_staleness):
        settings = Settings(
            domain=DOMAIN, domains_dir=REPO / "domains", fixtures_dir=REPO / "platform/boundary/fixtures",
            lineage_dir=REPO / "platform/lineage/attestations",
            lineage_trust_dir=REPO / "platform/lineage/trust-config",
            policy_root=REPO, idp_jwks_url="http://idp.invalid/jwks", idp_issuer="http://dev-idp:8090",
            idp_audience="data-mesh", fuseki_endpoints={}, grant_store="memory",
            delegation_trust_dir=REPO / "tools/dev-gateway/out", proposal_state_dir=world["tmp"] / "props",
            writer_key_path=world["tmp"] / "no-key", boundary_spiffe_id="spiffe://test/ns/risk-compliance/sa/boundary",
            loopback_port=8080,
            fabric=FabricPaths(bundle_dir=world["bundle"], anchors_dir=ANCHORS, state_dir=world["state"],
                               max_staleness_seconds=max_staleness),
            outbox_dir=world["tmp"] / "outbox",
        )
        # The app's clock is two hours after the admission, so a 60-second limit is exceeded.
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        return create_app(settings, grants=MemoryGrantStore(), clock=lambda: later,
                          jwks_fetch=lambda url: {"keys": []}, policy_sync=lambda files: None)

    url = f"/products/{RISK}/rows?columns=risk_band&purpose=risk-review"
    stale = TestClient(app_for(60)).get(url)
    fresh = TestClient(app_for(None)).get(url)

    assert stale.status_code == 503
    assert "no data returned" in stale.json()["detail"]
    assert "rows" not in stale.json()
    assert fresh.status_code == 401  # not stale: the request reaches authentication


# --- status, the admin listener and the pull loop -----------------------------------------------------------------

def test_status_reports_the_pull_times_the_outage_and_the_last_refusal(world):
    g = gate(world)
    g.admit()
    publish(world["bundle"], 4)
    g.pull(T0)

    report = g.status()

    assert report["enforcing"]["revision"] == 5
    assert report["last_pull_at"] == T0.isoformat()
    assert report["fabric_unreachable_since"] is None
    assert report["last_refusal"]["revision"] == 4
    assert report["stale"] is False


def test_each_pull_and_each_start_writes_the_status_file_for_the_drift_aggregator(world):
    g = gate(world)
    g.admit()
    path = world["status"] / f"{DOMAIN}.json"
    assert json.loads(path.read_text())["enforcing"]["revision"] == 5

    publish(world["bundle"], 6)
    g.pull(T0)

    assert json.loads(path.read_text())["enforcing"]["revision"] == 6


def test_the_admin_listener_is_loopback_and_serves_only_status_and_health():
    from fastapi.testclient import TestClient

    from boundary.serve import DEFAULT_ADMIN_PORT, admin_config
    from boundary.main import create_admin_app

    config = admin_config(create_admin_app(None), DEFAULT_ADMIN_PORT)

    assert config.host == "127.0.0.1"
    assert config.port == 9100
    app = create_admin_app(None)
    paths = {route.path for route in app.routes if hasattr(route, "path")}
    assert {p for p in paths if not p.startswith(("/docs", "/redoc", "/openapi"))} == {"/health", "/fabric/status"}
    assert not any(getattr(route, "path", "").startswith("/products") for route in app.routes)
    assert TestClient(app).get("/fabric/status").json()["drift"] == ["no governance bundle configured"]


def test_the_pull_loop_pulls_on_its_interval_and_survives_a_failure():
    class Recorder:
        def __init__(self):
            self.calls = []

        def pull(self, now):
            self.calls.append(now)
            if len(self.calls) == 1:
                raise RuntimeError("boom")

        def record_failure(self, now, reason):
            self.calls.append(("failure", reason))

    fake = Recorder()

    async def run():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(run_pulls(fake, 0.01), timeout=0.2)

    asyncio.run(run())

    assert len([c for c in fake.calls if not isinstance(c, tuple)]) >= 2  # kept pulling after the failure
    assert any(isinstance(c, tuple) and "boom" in c[1] for c in fake.calls)


# --- the fabric's drift aggregator --------------------------------------------------------------------------------

def test_the_drift_report_names_the_boundary_held_behind_the_highest_published_revision(world):
    held = gate(world, domain="risk-compliance", state=world["tmp"] / "risk-state")
    held.admit()  # revision 5
    publish(world["bundle"], 6)
    current = gate(world, domain="accounts", state=world["tmp"] / "accounts-state")
    current.admit()
    current.pull(T0)  # accounts pulls revision 6; risk-compliance has not pulled

    report = drift_report(read_statuses(world["status"]), expected=["accounts", "risk-compliance", "transactions"])

    assert report["highest_revision"] == 6
    assert report["behind"] == ["risk-compliance", "transactions"]
    assert report["boundaries"]["accounts"]["behind"] is False
    assert report["boundaries"]["transactions"]["reported"] is False
    assert report["in_sync"] is False


def test_the_drift_cli_prints_the_report_and_exits_nonzero_when_a_boundary_is_behind(world):
    gate(world, domain="risk-compliance", state=world["tmp"] / "risk-state").admit()
    publish(world["bundle"], 6)
    gate(world, domain="accounts", state=world["tmp"] / "accounts-state").admit()  # admitted 6 from the source

    env = {**os.environ, "PYTHONPATH": str(REPO / "platform")}
    result = subprocess.run([sys.executable, "-m", "fabric.drift", "--status-dir", str(world["status"]),
                             "--domains", "accounts,risk-compliance"],
                            capture_output=True, text=True, env=env, cwd=str(REPO / "platform"))

    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["behind"] == ["risk-compliance"]
