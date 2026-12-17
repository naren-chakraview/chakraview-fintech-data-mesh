"""The doors are closed in the files themselves: no published storage ports, no default credentials, no update endpoint."""

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]

DOMAINS = ["accounts", "counterparties", "market-data", "risk-compliance", "transactions"]
BOUNDARIES = [f"boundary-{d}" for d in DOMAINS]
OPAS = [f"opa-{d}" for d in DOMAINS]
SIDECARS = [f"boundary-{d}-zt" for d in DOMAINS]

INTERNAL_SERVICES = {"minio", "iceberg-catalog", "postgres", "elasticsearch", "risk-compliance-fuseki",
                     "discovery", *OPAS, *BOUNDARIES}


def compose():
    return yaml.safe_load((REPO / "docker-compose.yml").read_text())


def test_storage_and_services_publish_no_host_ports():
    services = compose()["services"]
    published = {name for name in INTERNAL_SERVICES & set(services) if services[name].get("ports")}

    assert published == set()


def test_only_the_gateway_and_dev_idp_have_trust_ports():
    services = compose()["services"]
    trust = {"gateway", "dev-idp", "discovery", "postgres", "minio", "iceberg-catalog", "elasticsearch",
             "risk-compliance-fuseki", *OPAS, *BOUNDARIES}
    published = {name for name in trust if services.get(name, {}).get("ports")}

    assert published == {"gateway", "dev-idp"}


def test_internal_network_is_internal():
    assert compose()["networks"]["internal"]["internal"] is True


def test_no_default_credentials_in_compose():
    text = (REPO / "docker-compose.yml").read_text()

    assert "minioadmin" not in text
    assert not re.search(r"PASSWORD:\s*\$\{[A-Z_]+:-", text)


def test_no_default_credentials_in_domain_composes():
    for path in (REPO / "domains").glob("*/docker-compose.yml"):
        text = path.read_text()
        assert not re.search(r"PASSWORD:\s*\$\{[A-Z_]+:-", text), path
        assert "minioadmin" not in text, path


def test_domain_composes_publish_no_ports():
    for path in (REPO / "domains").glob("*/docker-compose.yml"):
        assert "ports:" not in path.read_text(), path


def test_every_domain_opa_is_pinned_and_not_published():
    services = compose()["services"]
    for name in OPAS:
        assert services[name]["image"] == "openpolicyagent/opa:1.0.0", name
        assert "ports" not in services[name], name


def test_each_domain_opa_loads_only_its_own_domains_policy():
    """One OPA per domain (fabric F1): the platform guardrails and that domain's policy, never another domain's."""
    services = compose()["services"]
    for domain in DOMAINS:
        volumes = [str(v) for v in services[f"opa-{domain}"]["volumes"]]
        domain_mounts = [v for v in volumes if "/domains/" in v]
        # Enforcement reads the bytes the fabric published and the boundary verifies (fabric F4), not the repo tree.
        assert domain_mounts == [f"./platform/fabric/out/files/domains/{domain}/policy:/policies/domains/{domain}:ro"], domain


def test_each_boundary_admits_the_published_bundle_and_pins_read_only_anchors():
    services = compose()["services"]
    for domain in DOMAINS:
        boundary = services[f"boundary-{domain}"]
        assert boundary["environment"]["FABRIC_BUNDLE_DIR"] == "/fabric/bundle", domain
        volumes = [str(v) for v in boundary["volumes"]]
        assert "./platform/fabric/out:/fabric/bundle:ro" in volumes, domain
        assert "./platform/fabric/keys/anchors:/fabric/anchors:ro" in volumes, domain
        assert f"fabric-state-{domain}:/state/fabric" in volumes, domain


def test_each_boundary_is_one_domain_and_mounts_only_its_own_signing_key():
    services = compose()["services"]
    for domain in DOMAINS:
        boundary = services[f"boundary-{domain}"]
        assert boundary["environment"]["DOMAIN"] == domain
        assert boundary["environment"]["PROPOSAL_SIGNING_KEY"] == f"/run/secrets/{domain}-boundary.key"
        keys = [str(v) for v in boundary["volumes"] if str(v).endswith(".key:/run/secrets/" + f"{domain}-boundary.key:ro")]
        assert len(keys) == 1, domain
        other_keys = [str(v) for v in boundary["volumes"] if "-boundary.key" in str(v) and str(v) not in keys]
        assert other_keys == [], domain


def test_fuseki_configs_have_no_update_or_read_write_store():
    for path in (REPO / "domains").glob("*/config/fuseki-config.ttl"):
        text = path.read_text()
        assert "fuseki:update" not in text, path
        assert "fuseki:gsp-rw" not in text, path
        assert "fuseki:query" in text, path


def test_gateway_forwards_only_to_the_services_and_overwrites_the_cert_header():
    conf = (REPO / "platform/boundary/gateway/nginx.conf").read_text()

    assert "ssl_verify_client on" in conf
    # Every upstream (one per boundary, and discovery) overwrites the client certificate header.
    assert conf.count("proxy_pass https://") == 6
    assert conf.count("proxy_set_header X-Client-Cert $ssl_client_escaped_cert") == conf.count("proxy_pass https://")


# R2 and R4: the services accept only the gateway's certificate, and no service holds a CA private key.
def _command(service):
    cmd = compose()["services"][service]["command"]
    return cmd if isinstance(cmd, list) else cmd.split()


def test_boundary_and_discovery_require_a_client_certificate_from_the_internal_ca():
    cmd = _command("discovery")
    assert "--ssl-cert-reqs" in cmd and cmd[cmd.index("--ssl-cert-reqs") + 1] == "2"
    assert "--ssl-ca-certs" in cmd and cmd[cmd.index("--ssl-ca-certs") + 1] == "/certs/ca.pem"
    assert "--ssl-certfile" in cmd
    # The boundary serves its mTLS listener from boundary/serve.py, which passes the same settings in code.
    serve = (REPO / "platform/boundary/serve.py").read_text()
    assert '"ssl_cert_reqs": 2' in serve and '"ssl_ca_certs": "/certs/ca.pem"' in serve


def test_each_delegation_sidecar_shares_the_namespace_of_the_one_workload_it_serves():
    services = compose()["services"]
    assert services["agent-zt"]["network_mode"] == "service:agent"
    for domain in DOMAINS:
        sidecar = services[f"boundary-{domain}-zt"]
        assert sidecar["network_mode"] == f"service:boundary-{domain}", domain
        assert "ports" not in sidecar and "networks" not in sidecar, domain
    assert "ports" not in services["agent-zt"] and "networks" not in services["agent-zt"]


def test_the_boundary_loopback_listener_is_never_published():
    services = compose()["services"]
    for name in BOUNDARIES:
        assert not any("8080" in str(port) for port in services[name].get("ports", [])), name
    assert "ports" not in services["agent"]


def test_no_service_mounts_a_ca_private_key():
    for name, service in compose()["services"].items():
        for volume in service.get("volumes", []):
            source = str(volume).split(":")[0]
            assert source not in ("./tools/dev-ca/out", "./tools/dev-ca/out/ca", "./tools/dev-ca/out/internal"), name
            assert not str(volume).endswith("ca.key"), name


def test_fuseki_is_reachable_only_from_the_risk_compliance_boundary():
    services = compose()["services"]
    assert services["risk-compliance-fuseki"]["networks"] == ["fuseki-risk"]
    assert "fuseki-risk" in services["boundary-risk-compliance"]["networks"]
    for name in BOUNDARIES:
        if name != "boundary-risk-compliance":
            assert "fuseki-risk" not in services[name]["networks"], name
    assert "fuseki-risk" not in services["discovery"]["networks"]
    assert compose()["networks"]["fuseki-risk"]["internal"] is True


def test_gateway_verifies_the_services_and_presents_its_own_certificate():
    conf = (REPO / "platform/boundary/gateway/nginx.conf").read_text()

    assert "proxy_ssl_verify on" in conf
    assert re.search(r"proxy_ssl_certificate\s+/certs/client\.pem;", conf)
    assert re.search(r"proxy_ssl_trusted_certificate\s+/certs/internal-ca\.pem;", conf)


# Fabric runtime (F4-6, F5-1): one status directory shared by the five boundaries, a private outbox per boundary, and an
# admin listener that no port publishes.
def test_the_five_boundaries_share_one_status_directory_for_the_drift_report():
    services = compose()["services"]
    for domain in DOMAINS:
        boundary = services[f"boundary-{domain}"]
        assert boundary["environment"]["FABRIC_STATUS_DIR"] == "/fabric/status", domain
        assert "fabric-status:/fabric/status" in [str(v) for v in boundary["volumes"]], domain
    assert "fabric-status" in compose()["volumes"]


def test_the_admin_listener_is_loopback_and_no_port_publishes_it():
    services = compose()["services"]
    for name in BOUNDARIES:
        boundary = services[name]
        assert boundary["environment"]["ADMIN_PORT"] == "9100", name
        assert "ports" not in boundary, name
        assert not any("9100" in str(port) for port in services["gateway"].get("ports", [])), name


def test_each_boundary_ships_its_audit_to_its_own_outbox_and_no_other_boundary_mounts_it():
    services = compose()["services"]
    for domain in DOMAINS:
        boundary = services[f"boundary-{domain}"]
        assert boundary["environment"]["FABRIC_OUTBOX_DIR"] == "/outbox", domain
        volumes = [str(v) for v in boundary["volumes"]]
        assert f"fabric-outbox-{domain}:/outbox" in volumes, domain
        assert f"fabric-outbox-{domain}" in compose()["volumes"], domain
        others = [v for v in volumes if v.startswith("fabric-outbox-") and not v.startswith(f"fabric-outbox-{domain}:")]
        assert others == [], domain


def test_the_pull_interval_is_set_for_every_boundary():
    services = compose()["services"]
    for domain in DOMAINS:
        assert services[f"boundary-{domain}"]["environment"]["FABRIC_PULL_INTERVAL_SECONDS"] == "60", domain
