"""Signed policy packages (fabric F3): each domain signs its own policy, and the fabric cannot change it.

The keys are generated in memory. The "fabric" in these tests holds only the fabric key, as in production, and it can
re-sign the whole bundle, so the package signatures are what stop it.
"""

import base64
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for entry in (REPO, REPO / "platform"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from fabric.bundle import canonical as bundle_canonical  # noqa: E402
from fabric.bundle import build_manifest  # noqa: E402
from fabric.core import core_files  # noqa: E402
from fabric.packages import (  # noqa: E402
    PackageError, canonical, contracts, policy_files, sign_packages, verify_packages,
)

DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]


def _write_keys(keys_dir: Path) -> dict:
    keys = {"platform": Ed25519PrivateKey.generate(), "core": Ed25519PrivateKey.generate()}
    keys.update({d: Ed25519PrivateKey.generate() for d in DOMAINS})
    for name, key in keys.items():
        if name == "platform":
            path = keys_dir / "platform.key"
        elif name == "core":
            path = keys_dir / "core.key"
        else:
            path = keys_dir / "domains" / f"{name}.key"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return {name: key.public_key() for name, key in keys.items()}


@pytest.fixture
def signed(tmp_path):
    """A copy of the repo's policy files, signed by per-owner keys, and the anchors that verify them."""
    keys_dir = tmp_path / "keys"
    packages = tmp_path / "packages"
    anchors = _write_keys(keys_dir)
    files = {**policy_files(REPO), **core_files(REPO)}
    sign_packages(REPO, keys_dir, packages)
    return files, anchors, packages


def _bundle(files, packages_dir):
    """What the fabric publishes: the policy files plus every package file, as the bundle carries them."""
    bundle = dict(files)
    for name in ["platform", "core"] + DOMAINS:
        prefix = "guardrails/" if name == "platform" else "ontology/" if name == "core" else f"domains/{name}/"
        bundle[f"{prefix}PACKAGE.json"] = (packages_dir / name / "PACKAGE.json").read_bytes()
        bundle[f"{prefix}PACKAGE.sig"] = (packages_dir / name / "PACKAGE.sig").read_bytes()
    return bundle


def test_every_domain_and_the_platform_has_a_signed_package(signed):
    files, anchors, packages = signed

    verified = verify_packages(_bundle(files, packages), anchors)

    assert set(verified) == {"platform", "core", *DOMAINS}


def test_a_domain_package_lists_its_policy_and_its_contracts(signed):
    _, _, packages = signed
    manifest = (packages / "accounts" / "PACKAGE.json").read_text()

    assert "domains/accounts/policy/customer-intake.rego" in manifest
    assert "domains/accounts/contracts.json" in manifest


def test_contracts_carry_the_policy_relevant_product_fields():
    import json

    accounts = json.loads(contracts(REPO, "accounts"))["products"]

    assert accounts["customer-intake"]["write_kind"] == "captured"
    assert accounts["customer-intake"]["subject_consent"] is True
    assert accounts["customer-intake"]["access_policy"]["default"] == "deny"
    assert accounts["customer-intake"]["allow_agents"] == ["spiffe://chakracommerce.com/ns/agents/sa/onboarding-agent"]
    assert accounts["customer-intake"]["agent_writes"] == {
        "propose": True, "direct_columns": ["address", "customer_iri", "legal_name", "ssn"]}
    assert accounts["customer-intake"]["classifications"]["ssn"] == "pii"


def test_every_product_states_allow_agents_and_agent_writes_in_its_contract():
    import json

    for domain in DOMAINS:
        for name, fields in json.loads(contracts(REPO, domain))["products"].items():
            assert isinstance(fields["allow_agents"], list), name
            assert set(fields["agent_writes"]) == {"propose", "direct_columns"}, name
            columns = fields["access_policy"].get("columns") or []
            assert set(fields["classifications"]) == {c["name"] for c in columns}, name


def test_a_product_that_does_not_state_its_agent_fields_is_refused():
    from fabric.packages import policy_fields

    product = {"name": "x", "access_policy": {"default": "deny", "columns": []}, "allow_agents": [],
               "agent_writes": {"propose": False, "direct_columns": []}}
    del product["allow_agents"]

    with pytest.raises(PackageError, match="does not state allow_agents"):
        policy_fields(product)


def test_changing_allow_agents_without_the_domain_resigning_is_refused(signed):
    """The fabric adds an agent to a domain's allow_agents and keeps the domain's signature: the package refuses it."""
    import json

    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    contract = json.loads(bundle["domains/risk-compliance/contracts.json"])
    contract["products"]["risk-scores"]["allow_agents"].append("spiffe://chakracommerce.com/ns/agents/sa/other-agent")
    bundle["domains/risk-compliance/contracts.json"] = canonical(contract)

    with pytest.raises(PackageError, match="risk-compliance: a file changed after the owner signed it"):
        verify_packages(bundle, anchors)


def test_changing_allow_agents_and_re_signing_the_manifest_with_the_fabric_key_is_refused(signed):
    import json

    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    contract = json.loads(bundle["domains/risk-compliance/contracts.json"])
    contract["products"]["risk-scores"]["allow_agents"].append("spiffe://chakracommerce.com/ns/agents/sa/other-agent")
    edited = canonical(contract)
    bundle["domains/risk-compliance/contracts.json"] = edited
    domain_files = {p: (edited if p.endswith("contracts.json") else d)
                    for p, d in files.items() if p.startswith("domains/risk-compliance/")}
    manifest = bundle_canonical(build_manifest(domain_files, 9, "2026-12-16T00:00:00Z"))
    bundle["domains/risk-compliance/PACKAGE.json"] = manifest
    bundle["domains/risk-compliance/PACKAGE.sig"] = base64.b64encode(Ed25519PrivateKey.generate().sign(manifest))

    with pytest.raises(PackageError, match="signature does not verify under the pinned key"):
        verify_packages(bundle, anchors)


def test_the_contract_agrees_with_the_domain_rego_on_agents_and_writes():
    """allow_agents, allow_propose and the agent write columns in each YAML match what the domain Rego evaluates to."""
    import json
    import shutil
    import subprocess

    opa = shutil.which("opa")
    if opa is None:
        pytest.skip("needs the opa binary (make policy-test)")
    domain_files = [str(p) for p in sorted((REPO / "domains").glob("*/policy/*.rego"))]
    # allow_propose depends on the input, so the question is asked with a propose by any of the roles the domains name.
    propose = {"action": "propose", "principal": {"subject": "x", "roles": ["customer", "analyst", "risk_analyst"],
                                                  "owns": []}, "product": {"owner": "x", "approval_required": True}}
    out = subprocess.run([opa, "eval", "-f", "json", "--stdin-input", *sum([["-d", f] for f in domain_files], []),
                          "data.data_mesh.domain"], input=json.dumps(propose), capture_output=True, text=True, check=True)
    rego = json.loads(out.stdout)["result"][0]["expressions"][0]["value"]
    for domain in DOMAINS:
        for name, fields in json.loads(contracts(REPO, domain))["products"].items():
            policy = rego.get(domain, {}).get(name, {})
            assert fields["allow_agents"] == sorted(policy.get("allow_agents", [])), name
            assert fields["agent_writes"]["propose"] == bool(policy.get("allow_propose", False)), name
            assert fields["agent_writes"]["direct_columns"] == sorted(policy.get("agent_write_columns", [])), name


def test_a_rule_the_fabric_changed_is_refused_even_when_the_bundle_is_re_signed(signed):
    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    bundle["domains/accounts/policy/customer-intake.rego"] = b"package data_mesh.access\ndefault allow := true\n"

    with pytest.raises(PackageError, match="accounts: a file changed after the owner signed it"):
        verify_packages(bundle, anchors)


def test_a_rule_the_fabric_added_is_refused(signed):
    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    bundle["domains/accounts/policy/injected.rego"] = b"package data_mesh.access\nallow := true\n"

    with pytest.raises(PackageError, match="not covered by the signed package"):
        verify_packages(bundle, anchors)


def test_a_package_the_fabric_re_signed_with_its_own_key_is_refused(signed):
    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    edited = b"package data_mesh.access\ndefault allow := true\n"
    bundle["domains/accounts/policy/customer-intake.rego"] = edited
    # The fabric writes a manifest that matches its edit and signs it with the fabric key, not the accounts key.
    accounts_files = {p: (edited if p.endswith("customer-intake.rego") else d)
                      for p, d in files.items() if p.startswith("domains/accounts/")}
    forged = bundle_canonical(build_manifest(accounts_files, 9, "2026-12-16T00:00:00Z"))
    bundle["domains/accounts/PACKAGE.json"] = forged
    bundle["domains/accounts/PACKAGE.sig"] = base64.b64encode(Ed25519PrivateKey.generate().sign(forged))

    with pytest.raises(PackageError, match="signature does not verify under the pinned key"):
        verify_packages(bundle, anchors)


def test_a_missing_domain_package_is_refused(signed):
    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    del bundle["domains/risk-compliance/PACKAGE.sig"]

    with pytest.raises(PackageError, match="no signed package in the bundle"):
        verify_packages(bundle, anchors)


def test_an_anchor_is_the_only_trust_root(signed):
    """A package verifies against the key a boundary pins, never a key the bundle supplies."""
    files, anchors, packages = signed
    bundle = _bundle(files, packages)
    wrong = dict(anchors)
    wrong["accounts"] = Ed25519PrivateKey.generate().public_key()

    with pytest.raises(PackageError, match="accounts: the package signature does not verify"):
        verify_packages(bundle, wrong)


def test_the_anchors_are_not_in_the_bundle():
    from fabric.bundle import collect

    assert not [p for p in collect(REPO) if "anchors" in p or p.endswith(".key")]
