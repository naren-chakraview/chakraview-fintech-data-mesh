"""Run the boundary with its listeners and its pull loop, in one process so they share the app's state.

- mTLS on :8443 (0.0.0.0): for callers that present a certificate from the internal CA, which is the nginx gateway.
  Delegated (X-ZT-*) headers are never read here.
- loopback on 127.0.0.1:$LOOPBACK_PORT (plain HTTP): for the boundary's own delegation sidecar only. Nothing outside
  this network namespace can reach it, and it is the only listener that accepts forwarded delegated calls.
- admin on 127.0.0.1:$ADMIN_PORT (default 9100, plain HTTP): status and health only (fabric F4-4). Bound to loopback and
  published by nothing: compose publishes no port for it, and nginx does not route to it.
- a pull of the governance bundle every $FABRIC_PULL_INTERVAL_SECONDS (default 60), for as long as the boundary serves.

Run: python -m boundary.serve   (with platform/ on the path, as the Dockerfile sets it)
"""

import asyncio
import os

import uvicorn

from boundary.main import LOOPBACK_HOST, create_admin_app, get_app
from fabric.gate import DEFAULT_PULL_INTERVAL_SECONDS, run_pulls

TLS = {
    "ssl_keyfile": "/certs/server.key",
    "ssl_certfile": "/certs/server.pem",
    "ssl_ca_certs": "/certs/ca.pem",
    "ssl_cert_reqs": 2,  # CERT_REQUIRED: no certificate, no connection
}
DEFAULT_ADMIN_PORT = 9100


def admin_config(app, port: int) -> uvicorn.Config:
    """The admin listener: plain HTTP, bound to loopback only. A test asserts this, so the bind cannot drift."""
    return uvicorn.Config(app, host=LOOPBACK_HOST, port=port)


async def serve() -> None:
    app = get_app()  # one app, shared by the data listeners
    gate = app.state.fabric_gate
    mtls = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=8443, **TLS))
    loopback = uvicorn.Server(uvicorn.Config(
        app, host=LOOPBACK_HOST, port=int(os.getenv("LOOPBACK_PORT", "8080")),
    ))
    admin = uvicorn.Server(admin_config(create_admin_app(gate), int(os.getenv("ADMIN_PORT", DEFAULT_ADMIN_PORT))))
    tasks = [mtls.serve(), loopback.serve(), admin.serve()]
    if gate is not None:
        interval = app.state.fabric_pull_interval or DEFAULT_PULL_INTERVAL_SECONDS
        tasks.append(run_pulls(gate, interval))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(serve())
