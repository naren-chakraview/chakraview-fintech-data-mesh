"""The governance bundle (fabric F2): what it carries, how it is signed, and what a verifier refuses.

Keys are generated in memory, so these tests need only the repo's trust configuration and domain policies.
"""

import base64
import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from fabric.bundle import BUNDLE_FORMAT, canonical, collect, write_bundle  # noqa: E402
from fabric.verify import BundleError, load_bundle  # noqa: E402

DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]


@pytest.fixture
def signer():
    return Ed25519PrivateKey.generate()


def publish(out: Path, key: Ed25519PrivateKey) -> dict:
    return write_bundle(out, collect(REPO), key)


def test_the_bundle_carries_every_section_the_fabric_distributes():
    files = collect(REPO)

    assert any(path.startswith("guardrails/") and path.endswith(".rego") for path in files)
    assert "ontology/fintech-core.ttl" in files
    assert any(path.startswith("ontology/shapes/") for path in files)
    assert json.loads(files["ontology/version.json"]) == {"core": "1.0.0"}
    assert "ontology/identity-params.json" in files  # the shared core's identity parameters (G5)
    assert "trust/producers.json" in files
    assert "delegation/gateways.json" in files
    assert "delegation/agents.json" not in files  # no boundary enforces the registry, so the bundle does not carry it (G5)
    for domain in DOMAINS:
        assert any(path.startswith(f"domains/{domain}/") and path.endswith(".rego") for path in files), domain


def test_a_published_bundle_verifies_with_the_fabric_key(tmp_path, signer):
    publish(tmp_path / "out", signer)

    manifest, contents = load_bundle(tmp_path / "out", signer.public_key())

    assert manifest["format"] == BUNDLE_FORMAT
    assert manifest["revision"] == 1
    assert set(contents) == set(collect(REPO))


def test_the_manifest_records_a_digest_and_size_for_every_file(tmp_path, signer):
    manifest = publish(tmp_path / "out", signer)

    for path, data in collect(REPO).items():
        assert manifest["files"][path]["size"] == len(data), path


def test_a_changed_file_is_refused(tmp_path, signer):
    out = tmp_path / "out"
    publish(out, signer)
    target = next((out / "files/guardrails").glob("*.rego"))
    target.write_bytes(target.read_bytes() + b"\n# edited\n")

    with pytest.raises(BundleError, match="does not match its digest"):
        load_bundle(out, signer.public_key())


def test_an_edited_manifest_fails_the_fabric_signature(tmp_path, signer):
    out = tmp_path / "out"
    publish(out, signer)
    manifest = json.loads((out / "manifest.json").read_text())
    manifest["revision"] = 99
    (out / "manifest.json").write_bytes(canonical(manifest))

    with pytest.raises(BundleError, match="signature does not verify"):
        load_bundle(out, signer.public_key())


def test_a_bundle_signed_by_another_key_is_refused(tmp_path, signer):
    publish(tmp_path / "out", signer)

    with pytest.raises(BundleError, match="signature does not verify"):
        load_bundle(tmp_path / "out", Ed25519PrivateKey.generate().public_key())


def test_a_file_the_manifest_does_not_list_is_refused(tmp_path, signer):
    out = tmp_path / "out"
    publish(out, signer)
    (out / "files/guardrails/extra.rego").write_text("package extra\n")

    with pytest.raises(BundleError, match="not in the manifest"):
        load_bundle(out, signer.public_key())


def test_a_path_that_escapes_the_bundle_is_refused(tmp_path, signer):
    out = tmp_path / "out"
    publish(out, signer)
    manifest = json.loads((out / "manifest.json").read_text())
    manifest["files"]["../escape.txt"] = {"sha256": "0" * 64, "size": 0}
    (out / "manifest.json").write_bytes(canonical(manifest))
    (out / "manifest.sig").write_text(base64.b64encode(signer.sign(canonical(manifest))).decode() + "\n")

    with pytest.raises(BundleError, match="unsafe path"):
        load_bundle(out, signer.public_key())


def test_the_revision_increases_on_every_publish(tmp_path, signer):
    out = tmp_path / "out"
    first = publish(out, signer)
    second = publish(out, signer)

    assert (first["revision"], second["revision"]) == (1, 2)


def test_the_bundle_carries_no_secret_material():
    for path, data in collect(REPO).items():
        assert b"PRIVATE KEY" not in data, path
        assert b"demo-only-key-not-for-production" not in data, path
        assert b"bootstrap_token" not in data, path
        assert not path.endswith(".key"), path


def test_the_trust_directory_carries_public_keys_only():
    for path, data in collect(REPO).items():
        if path.startswith("trust/") and path.endswith(".pub"):
            assert data.startswith(b"-----BEGIN PUBLIC KEY-----"), path
    gateways = json.loads(collect(REPO)["delegation/gateways.json"])
    for gateway in gateways["gateways"]:
        assert all("d" not in key for key in gateway["jwks"]["keys"]), gateway["issuer"]  # no RSA private part


def test_the_core_is_one_signed_package_under_its_own_prefix():
    files = collect(REPO)
    manifest = json.loads(files["ontology/PACKAGE.json"])

    assert manifest["name"] == "core" and manifest["prefix"] == "ontology/"
    assert set(manifest["files"]) == {p for p in files if p.startswith("ontology/") and not p.startswith("ontology/PACKAGE.")}
