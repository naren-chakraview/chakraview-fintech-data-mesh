"""The fabric control plane (fabric-fix F2): builds and verifies the signed governance bundle.

The fabric distributes what must be shared to mean anything: platform guardrails, the shared core ontology, identity
parameters, the producer and delegation trust configuration, the agent registry, and each domain's policy as the
domain delivered it. It signs the bundle with its own Ed25519 key. It holds no data-signing key.

Bundle layout (the directory written by `fabric.publish`):
    manifest.json       canonical JSON: format, revision, issued_at, and a sha256 and size for every file
    manifest.sig        base64 Ed25519 signature over the exact bytes of manifest.json (the fabric key)
    files/<path>        the files the manifest lists, nothing else
"""
