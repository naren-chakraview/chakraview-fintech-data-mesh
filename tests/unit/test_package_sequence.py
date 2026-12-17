"""An owner's signed package never goes back, even inside a newer bundle (fabric G2).

Each package carries a sequence that rises when the owner changes its files. A boundary keeps the highest sequence it has
admitted per package in its state, and refuses a lower one, or the same one with different bytes, whatever the bundle
revision. These tests sign real packages with the repository's domain keys, so the signatures are the ones a domain uses.
"""
import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from cryptography.hazmat.primitives import serialization  # noqa: E402

from fabric.bundle import collect, write_bundle  # noqa: E402
from fabric.gate import BundleRefused, FabricGate  # noqa: E402
from fabric.packages import DEFAULT_KEYS, load_package_files, policy_files, sign_packages  # noqa: E402

FABRIC_KEY = REPO / "platform/fabric/keys/fabric.key"
ANCHORS = REPO / "platform/fabric/keys/anchors"
DOMAIN = "risk-compliance"
RULE = f"domains/{DOMAIN}/policy/risk-scores.rego"
NAMES = ["platform", "accounts", "counterparties", "market-data", "risk-compliance", "transactions"]


def _fabric_key():
    return serialization.load_pem_private_key(FABRIC_KEY.read_bytes(), password=None)


def _sign(tmp: Path, addition: bytes = b"") -> dict:
    """Sign the policy with `addition` appended to the domain's rule, into tmp/packages (which keeps the sequence).
    Returns the bundle's files: the policy, the signed packages, and the repository's other files."""
    repo = tmp / "repo"
    if not repo.exists():
        shutil.copytree(REPO / "domains", repo / "domains")
        shutil.copytree(REPO / "platform/governance", repo / "platform/governance")
        shutil.copytree(REPO / "semantics", repo / "semantics")
    rule = repo / RULE
    base = (REPO / RULE).read_bytes()
    rule.write_bytes(base + addition)
    packages = tmp / "packages"
    sign_packages(repo, DEFAULT_KEYS, packages)
    files = collect(REPO)
    files.update(policy_files(repo))
    for name in NAMES:
        files.update(load_package_files(packages, name))
    return files


def _package(files: dict) -> dict:
    return json.loads(files[f"domains/{DOMAIN}/PACKAGE.json"])


def _publish(bundle: Path, revision: int, files: dict) -> None:
    write_bundle(bundle, files, _fabric_key(), revision=revision)


@pytest.fixture
def world(tmp_path):
    return {"bundle": tmp_path / "bundle", "state": tmp_path / "state",
            "policy_root": REPO}


def gate(world):
    return FabricGate(bundle_dir=world["bundle"], anchors_dir=ANCHORS, state_dir=world["state"], domain=DOMAIN,
                      policy_root=world["policy_root"])


def test_re_signing_unchanged_content_keeps_the_sequence(tmp_path):
    first = _package(_sign(tmp_path / "a"))
    again = _package(_sign(tmp_path / "a"))

    assert first["sequence"] == 1
    assert again["sequence"] == 1


def test_a_changed_package_gets_the_next_sequence(tmp_path):
    work = tmp_path / "a"
    _sign(work)
    changed = _package(_sign(work, b"\n# a rule the domain changed\n"))

    assert changed["sequence"] == 2


def test_an_older_package_is_refused_inside_a_newer_bundle(world, tmp_path):
    v1 = _sign(tmp_path / "work")
    v2 = _sign(tmp_path / "work", b"\n# the domain's second signed change\n")
    _publish(world["bundle"], 5, v1)
    g = gate(world)
    g.admit()
    _publish(world["bundle"], 6, v2)
    assert g.pull() == "activated"
    assert g.admitted.packages[DOMAIN]["sequence"] == 2

    # The bundle moves on to revision 7, but carries the domain's old signed package from sequence 1.
    _publish(world["bundle"], 7, v1)
    assert g.pull() == "refused"

    assert g.admitted.revision == 6
    assert "older than the admitted 2" in g.status()["last_refusal"]["reason"]


def test_the_high_water_marks_survive_a_restart(world, tmp_path):
    v1 = _sign(tmp_path / "work")
    v2 = _sign(tmp_path / "work", b"\n# the domain's second signed change\n")
    _publish(world["bundle"], 5, v1)
    gate(world).admit()
    _publish(world["bundle"], 6, v2)
    gate(world).pull()
    assert json.loads((world["state"] / "admitted.json").read_text())["packages"][DOMAIN]["sequence"] == 2

    _publish(world["bundle"], 7, v1)
    with pytest.raises(BundleRefused, match="older than the admitted 2"):
        gate(world).admit()  # a restarted boundary remembers the sequence and refuses at startup


def test_the_same_sequence_with_different_bytes_is_refused(world, tmp_path):
    v1 = _sign(tmp_path / "work")
    other = _sign(tmp_path / "other", b"\n# a different rule under the same sequence number\n")
    assert _package(other)["sequence"] == 1 and _package(v1)["sequence"] == 1
    _publish(world["bundle"], 5, v1)
    g = gate(world)
    g.admit()

    _publish(world["bundle"], 6, other)
    assert g.pull() == "refused"

    assert g.admitted.revision == 5
    assert "admitted with different content" in g.status()["last_refusal"]["reason"]


def test_a_higher_sequence_from_the_owner_activates_in_a_newer_bundle(world, tmp_path):
    v1 = _sign(tmp_path / "work")
    v2 = _sign(tmp_path / "work", b"\n# a legitimate change\n")
    _publish(world["bundle"], 5, v1)
    g = gate(world)
    g.admit()

    _publish(world["bundle"], 6, v2)

    assert g.pull() == "activated"
    assert g.admitted.packages[DOMAIN]["sequence"] == 2
