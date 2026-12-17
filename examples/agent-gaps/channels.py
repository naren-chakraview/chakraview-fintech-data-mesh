"""How the scripted agent reaches the boundary. Each call gets a fresh delegated credential.

StackChannel    the in-process demos and tests. The credential is minted by the test harness, in the shape the
                boundary's sidecar forwards.
HttpChannel     the compose stack. The agent's own sidecar (agent-zt, same network namespace) issues the credential:
                an edge mint of the analyst's IdP token, then an RFC 8693 exchange bound to the agent's certificate.
                The call goes to the boundary's sidecar (boundary-zt) over mTLS with that token.
"""

from typing import Iterable, Optional


def product_domain(path: str) -> str:
    """The domain of the product a request path names ("/products/<domain>.<name>/..."). Risk-compliance otherwise."""
    parts = path.split("?", 1)[0].split("/")
    if len(parts) > 2 and parts[1] == "products":
        return parts[2].split(".", 1)[0]
    return "risk-compliance"


class StackChannel:
    def __init__(self, stack, user: str, roles: Iterable[str], chain: Iterable[str], ttl_seconds: int = 60,
                 attributes: Optional[dict] = None):
        self.stack = stack
        self.user = user
        self.roles = list(roles)
        self.chain = list(chain)
        self.ttl_seconds = ttl_seconds
        self.attributes = attributes

    def _headers(self, path: str) -> dict:
        # The token's audience is the boundary that owns the product in the path (one boundary per domain).
        return self.stack.delegated_headers(self.user, self.roles, self.chain, ttl_seconds=self.ttl_seconds,
                                            attributes=self.attributes, domain=product_domain(path))

    def get(self, path: str):
        return self.stack.boundary().get(path, headers=self._headers(path))

    def post(self, path: str, json: Optional[dict] = None):
        return self.stack.boundary().post(path, json=json, headers=self._headers(path))


def boundaries_from_env(raw: str) -> dict:
    """BOUNDARY_ROUTES, one entry per domain: {"<domain>": {"url": "<that domain's boundary sidecar>",
    "spiffe_id": "<that boundary's SPIFFE ID>"}}. Each domain's boundary has its own sidecar and its own audience."""
    import json as _json
    return {domain: (entry["url"], entry["spiffe_id"]) for domain, entry in _json.loads(raw).items()}


class HttpChannel:
    """Calls over the sidecars in compose. Built from the agent's own certificate and the dev CA.

    `boundaries` maps each domain to (that boundary's sidecar URL, that boundary's SPIFFE ID). A call goes to the
    boundary that owns the product in its path, and the token is minted for that boundary's audience.
    """

    def __init__(self, *, admin_url: str, boundaries: dict, idp_url: str, idp_issuer: str,
                 agent_spiffe_id: str, cert: tuple, ca: str, user_token: str):
        import httpx
        self.admin = httpx.Client(base_url=admin_url, cert=cert, verify=ca, timeout=10)
        self.clients = {domain: (httpx.Client(base_url=url, cert=cert, verify=ca, timeout=10), spiffe_id)
                        for domain, (url, spiffe_id) in boundaries.items()}
        self.idp_issuer = idp_issuer
        self.agent_spiffe_id = agent_spiffe_id
        self.user_token = user_token

    def _delegated_token(self, audience: str) -> str:
        """Edge mint, then exchange. Called for every request: a token is single use at the boundary."""
        minted = self.admin.post("/v1/svid/jwt-with-user",
                                 json={"user_credential": self.user_token, "user_issuer": self.idp_issuer})
        minted.raise_for_status()
        exchanged = self.admin.post("/v1/token-exchange",
                                    json={"subject_token": minted.json()["token"], "audience": audience})
        exchanged.raise_for_status()
        return exchanged.json()["access_token"]

    def ready(self) -> None:
        """Raises while the agent's sidecar is not up: one exchange for the first boundary."""
        self._delegated_token(next(iter(self.clients.values()))[1])

    def _route(self, path: str):
        domain = product_domain(path)
        if domain not in self.clients:
            raise KeyError(f"no boundary is configured for domain {domain}")
        client, audience = self.clients[domain]
        return client, {"X-SPIFFE-OBO-Token": self._delegated_token(audience)}

    def get(self, path: str):
        client, headers = self._route(path)
        return client.get(path, headers=headers)

    def post(self, path: str, json: Optional[dict] = None):
        client, headers = self._route(path)
        return client.post(path, json=json, headers=headers)
