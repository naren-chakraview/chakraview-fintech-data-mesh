"""The shared core is signed as its own package, by its steward, and a boundary compares what it runs with (fabric G5).

The ontology, the shapes and the identity parameters decide what a boundary accepts. The fabric must not be able to change
them without the core steward's signature, and a boundary must refuse to run a core its image does not match.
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
from fabric.core import DEV_AUDIENCE, DEV_IDP_ISSUER, core_files, identity_params  # noqa: E402
from fabric.gate import BundleRefused, FabricGate  # noqa: E402
from fabric.packages import DEFAULT_KEYS, DEFAULT_PACKAGES, load_package_files, policy_files, sign_packages  # noqa: E402

FABRIC_KEY = REPO / "platform/fabric/keys/fabric.key"
ANCHORS = REPO / "platform/fabric/keys/anchors"
DOMAIN = "risk-compliance"
DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]
NAMES = ["platform", "core"] + DOMAINS


def _fabric_key():
    return serialization.load_pem_private_key(FABRIC_KEY.read_bytes(), password=None)


def build(work: Path, *, edit=None, keys_dir: Path = DEFAULT_KEYS) -> dict:
    """The bundle's files for a repository copy at work/repo, with `edit` applied, signed into work/packages. The packages
    directory starts from the repository's own packages, so a changed owner's files take the next sequence."""
    repo = work / "repo"
    if not repo.exists():
        for part in ("domains", "platform/governance", "semantics"):
            shutil.copytree(REPO / part, repo / part)
    if edit:
        edit(repo)
    packages = work / "packages"
    if not packages.exists():
        shutil.copytree(DEFAULT_PACKAGES, packages)
    sign_packages(repo, keys_dir, packages)
    files = collect(REPO)
    files.update(policy_files(repo))
    files.update(core_files(repo))
    for name in NAMES:
        files.update(load_package_files(packages, name))
    return files


def set_image(world, semantics: Path) -> None:
    """The boundary's image carries this semantics directory."""
    target = world["policy_root"] / "semantics"
    shutil.rmtree(target)
    shutil.copytree(semantics, target)


def publish(bundle: Path, revision: int, files: dict) -> None:
    write_bundle(bundle, files, _fabric_key(), revision=revision)


@pytest.fixture
def world(tmp_path):
    bundle = tmp_path / "bundle"
    policy_root = tmp_path / "policy"
    shutil.copytree(REPO / "platform/governance", policy_root / "platform/governance")
    shutil.copytree(REPO / "domains", policy_root / "domains")
    shutil.copytree(REPO / "semantics", policy_root / "semantics")
    shutil.copytree(REPO / "platform/lineage/trust-config", policy_root / "platform/lineage/trust-config")
    (policy_root / "tools/dev-gateway/out").mkdir(parents=True)
    shutil.copy(REPO / "tools/dev-gateway/out/gateways.json", policy_root / "tools/dev-gateway/out/gateways.json")
    return {"bundle": bundle, "state": tmp_path / "state", "policy_root": policy_root, "tmp": tmp_path}


def gate(world, *, identity=None):
    return FabricGate(bundle_dir=world["bundle"], anchors_dir=ANCHORS, state_dir=world["state"], domain=DOMAIN,
                      policy_root=world["policy_root"], expected_identity=identity)


def _first_shape(files) -> str:
    return next(path for path in files if path.startswith("ontology/shapes/"))


def test_the_core_is_one_package_under_its_own_prefix_signed_by_the_steward(tmp_path):
    files = build(tmp_path / "work")

    manifest = json.loads(files["ontology/PACKAGE.json"])
    assert manifest["name"] == "core" and manifest["prefix"] == "ontology/"
    assert {p for p in files if p.startswith("ontology/") and not p.startswith("ontology/PACKAGE.")} == set(manifest["files"])


def test_a_shape_the_fabric_edits_and_re_signs_the_bundle_is_refused(world):
    files = build(world["tmp"] / "work")
    shape = _first_shape(files)
    tampered = dict(files)
    tampered[shape] = files[shape] + b"\n# edited by the fabric, not the core steward\n"
    publish(world["bundle"], 5, tampered)  # the fabric re-signs the manifest with its own key

    with pytest.raises(BundleRefused, match="core: a file changed after the owner signed it"):
        gate(world).admit()


def test_a_boundary_whose_image_carries_a_different_core_is_refused_at_admit(world):
    publish(world["bundle"], 5, build(world["tmp"] / "work"))
    core = world["policy_root"] / "semantics/core/fintech-core.ttl"
    core.write_text(core.read_text().replace('owl:versionInfo "1.0.0"', 'owl:versionInfo "9.9.9"', 1))

    with pytest.raises(BundleRefused, match="ontology/fintech-core.ttl differs"):
        gate(world).admit()


def test_a_shape_the_image_has_and_the_bundle_does_not_is_refused(world):
    publish(world["bundle"], 5, build(world["tmp"] / "work"))
    (world["policy_root"] / "semantics/shapes/extra.ttl").write_text("# a shape the core does not sign\n")

    with pytest.raises(BundleRefused, match="shapes differ from the verified bundle: extra.ttl"):
        gate(world).admit()


def test_an_older_core_package_inside_a_newer_bundle_is_refused_by_sequence(world):
    work = world["tmp"] / "work"
    v1 = build(work)

    def change_a_shape(repo):
        shape = next((repo / "semantics/shapes").glob("*.ttl"))
        shape.write_bytes(shape.read_bytes() + b"\n# the core steward's second signed change\n")

    v2 = build(work, edit=change_a_shape)
    publish(world["bundle"], 5, v1)
    g = gate(world)
    g.admit()
    set_image(world, work / "repo/semantics")
    publish(world["bundle"], 6, v2)
    assert g.pull() == "activated"

    set_image(world, REPO / "semantics")  # the image of revision 5, so only the sequence can refuse the replay
    publish(world["bundle"], 7, v1)
    assert g.pull() == "refused"

    assert g.admitted.revision == 6
    assert "core: package sequence 1 is older than the admitted 2" in g.status()["last_refusal"]["reason"]


def test_a_legitimate_core_change_with_the_matching_image_activates(world):
    work = world["tmp"] / "work"
    v1 = build(work)

    def change_a_shape(repo):
        shape = next((repo / "semantics/shapes").glob("*.ttl"))
        shape.write_bytes(shape.read_bytes() + b"\n# a change the core steward signed\n")

    v2 = build(work, edit=change_a_shape)
    publish(world["bundle"], 5, v1)
    g = gate(world)
    g.admit()
    set_image(world, work / "repo/semantics")
    publish(world["bundle"], 6, v2)

    assert g.pull() == "activated"
    assert g.admitted.packages["core"]["sequence"] == 2


def test_the_identity_the_boundary_runs_with_must_match_the_signed_identity(world):
    publish(world["bundle"], 5, build(world["tmp"] / "work"))

    with pytest.raises(BundleRefused, match="ontology/identity-params.json differs"):
        gate(world, identity=identity_params("http://another-idp:8090", DEV_AUDIENCE)).admit()


def test_the_identity_the_boundary_runs_with_admits_when_it_matches(world):
    publish(world["bundle"], 5, build(world["tmp"] / "work"))

    assert gate(world, identity=identity_params(DEV_IDP_ISSUER, DEV_AUDIENCE)).admit().revision == 5


def test_a_core_signed_with_the_platform_key_is_refused(world):
    """The core has its own steward. The platform's guardrails key does not sign it (the anchor is core.pub)."""
    keys = world["tmp"] / "keys"
    shutil.copytree(DEFAULT_KEYS, keys)
    shutil.copy(DEFAULT_KEYS / "platform.key", keys / "core.key")
    files = build(world["tmp"] / "work", keys_dir=keys)
    publish(world["bundle"], 5, files)

    with pytest.raises(BundleRefused, match="core"):
        gate(world).admit()
