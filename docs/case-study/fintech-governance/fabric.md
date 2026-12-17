# The fabric: one boundary per domain, a signed bundle, and evidence that cannot be forged

The trust gaps page showed that every read proves who is asking, which workload, and what a grant allows. That still left
one shared process deciding for every domain, one key that signed for every domain, and a discovery service that said
nothing about which boundary to ask. The fabric control plane fixes those. This page is the evidence, in the same form
as the trust gaps: the "before" column describes the state at the `fabric-before` tag, the "after" column is the live
code, and each gap has a demo and a test. The before state is described, not re-run: the tag is kept so the old code can
be read, but the demos show the new behaviour.

## The gaps

| Gap | Before (`fabric-before`) | After (live code) | How it is caught now |
|---|---|---|---|
| **F1** One process decides for every domain | One boundary, one OPA, one signing key, one product table. A request for any domain's product reached the same process. | One boundary per domain (`boundary-<domain>`), each with its own OPA (`opa-<domain>`), its own delegation sidecar, its own SPIFFE ID (`spiffe://chakracommerce.com/ns/<domain>/sa/boundary`), its own writer key and its own proposal state. A boundary serves only its own domain's products and answers 404 `this boundary does not serve this product` for any other, on every route. nginx routes each product path to its domain's boundary. | `tests/trust/test_domain_boundaries.py`, `tests/unit/test_compose_doors.py`, `tests/unit/test_domain_signing.py` |
| **F2** No governance bundle | Each boundary read policy and keys from its own checkout. Nothing said which policy a boundary was running. | The fabric builds a governance bundle: platform guardrails, the core ontology and shapes (with the core version), identity parameters, the producer and gateway trust (public keys only), the agent registry, each domain's policy, and the catalog. The manifest lists a SHA-256 and size for every file and is signed with the fabric's Ed25519 key. Secrets never enter it. | `tests/unit/test_fabric_bundle.py` |
| **F3** One key signs for everything, and the fabric could edit rules | The platform wrote every rule. Nothing separated who owns a domain's rules from who distributes them. | Each domain signs its own package (its Rego and `contracts.json`), and the platform signs the guardrails. A verifier takes the public keys from anchors the boundary pins, never from the bundle. A rule the fabric changes is refused even when the fabric re-signs the bundle. | `tests/unit/test_signed_policy.py`, demo `demo_3_fabric_edits_policy.py` |
| **F4** Boundaries trust whatever arrives, and fail open | A boundary started on whatever files it found, and followed a rollback without noticing. | A boundary admits the bundle at startup and pulls it on an interval. It refuses a tampered bundle, a lower or equal revision that changes content, and a policy copy that differs from the verified bytes. It activates a newer bundle in one step. With the source gone, it keeps enforcing its last good bundle, records `fabric_unreachable_since`, and never fails open. Max staleness is optional and off by default. `/fabric/status` runs on a loopback admin port, and `python -m fabric.drift` reads every boundary's status file. Each audit record names the bundle it was decided under. | `tests/unit/test_fabric_gate.py`, `tests/unit/test_fabric_runtime.py`, demos `demo_2_fabric_down.py`, `demo_4_rollback_refused.py`, `demo_7_drift.py` |
| **F5** Evidence is a file anyone can edit | Audit records lived in one index. An edited record looked like an original. | Each boundary appends every audit record to its own hash-chained outbox. The collector verifies those chains and ingests them into an append-only evidence log, with checkpoints signed by the fabric key. An edited or removed record is detected. The fabric answers lineage and accepted-under questions from metadata only, and indexes only attestations that verify with public trust. The fabric holds no producer key. Withholding a record is not detected. | `tests/unit/test_fabric_evidence.py`, `tests/unit/test_fabric_outbox.py`, demo `demo_5_forged_evidence.py` |
| **F6** Discovery is a YAML portal with no route | An agent asked the portal, which named no boundary and signed nothing. | The fabric's catalog is part of the bundle. It names each product's owning boundary, read path, purpose requirement, the shared core terms it uses, whether a grant is required and what it covers, whether agents are allowed, and the agent write tier. Routing reads only the signed contract fields, and inferred metadata can order results but never routes or grants access. The catalog's facts must match the domain's signed contract, which is checked on load. | `tests/unit/test_fabric_catalog.py` |
| **F7** Nothing shows the whole chain | Each property was claimed in prose. | `make fabric-demo` runs seven before-and-after demos in CI. Each prints its before and after line and asserts its result. | `.github/workflows/fabric-demo.yml`, `examples/fabric-gaps/` |

## What the fabric is, and what it is not

The fabric distributes what must be shared for the mesh to mean anything, and it records what happened. It does not
decide access, it does not hold a data-signing key, and it does not serve rows or proxy a data call. Each boundary
enforces with the bundle it verified, and it keeps enforcing if the fabric goes away.

- It **signs** the bundle, the catalog and the evidence checkpoints, with the fabric key.
- It **cannot** change a domain's rule without that domain's key, and it cannot change a boundary's answer for a
  request.
- A boundary **does not** read the fabric on a request. It admits the bundle at startup, then pulls it every
  `FABRIC_PULL_INTERVAL_SECONDS` (default 60). A pulled bundle is activated in one step, only when its revision is
  higher than the running one. An equal or lower revision is never activated.

## How a boundary admits a bundle

```
bundle source (fabric)  ──▶ verify fabric signature on manifest.json
                        ──▶ verify each domain and platform package against the pinned anchor for that signer
                        ──▶ refuse a lower revision, or the same revision with other content (rollback)
                        ──▶ compare this boundary's own policy copy with the verified bytes
                        ──▶ keep the verified copy; admit; every audit record names this revision
source absent (fabric down) ──▶ admit the last verified copy, if one exists; otherwise refuse to start
source present but invalid  ──▶ refuse, even when a verified copy exists
```

Each OPA starts with no policy. Its boundary loads the policy bytes it verified from the bundle, reads them back to
confirm OPA serves exactly those bytes, and repeats that on each pull. So the policy that decides is the policy the
boundary verified (fabric G1b).

**Outage.** When the source is absent, a boundary keeps enforcing its last verified copy and records
`fabric_unreachable_since` in its status. The next good pull clears it. With `FABRIC_MAX_STALENESS_SECONDS` set, data
reads fail closed with 503 once the copy is older than that. The setting is off by default. Unset, a rule revoked during
an outage stays in force on that boundary until the fabric returns. Writes are not gated by the setting.

## Where each thing lives

| What | Lives in | Who can change it | Enforced by | Who could forge it |
|---|---|---|---|---|
| Platform guardrails | The bundle's guardrails, signed as the platform package | The platform governance key | Every boundary's OPA, together with the domain policy: both must allow | The platform governance key |
| A domain's policy and product contract fields (`allow_agents`, `agent_writes`, classifications, `write_kind`, `subject_consent`) | That domain's policy and `contracts.json`, signed as its package | That domain's key | That domain's boundary, which verifies the package against its pinned anchor | That domain's key only |
| The bundle manifest and catalog | `manifest.json` and `manifest.sig`, signed by the fabric key | The fabric, by publishing. It cannot change a domain's package | Each boundary on admit and on each pull. The catalog routes from the verified bundle | The fabric key |
| Producer and delegation trust | `trust/` and `delegation/gateways.json` in the bundle, and the copies each boundary mounts | Whoever changes the repo copy that is mounted | On admit and each pull, the boundary compares the bundle's copies with its mounts. A difference is refused (fabric G3) | Whoever can change the mounted copy |
| Shared core: the ontology, the shapes and the identity parameters | `ontology/` in the bundle, signed as the `core` package | The core steward key | Each boundary on admit and each pull: its image's core, version, shapes and identity parameters must match the bundle, and the shapes must be the bundle's exact set (fabric G5) | The core steward key only |
| Product attestations | Each domain's attestation directory | The producing boundary, with its own key | Readers verify the signature against that product's expected producer | That product's producer key only |
| Audit records | Each boundary's outbox, hash-chained | The boundary writes its own outbox | The collector verifies the chain and reports edits and gaps | The boundary, by rewriting its own file. Checkpoints the fabric signed are what show it |
| Grants | One Postgres table shared by the boundaries | Consent and admin flows | Each boundary checks the grant for its own products | Whoever can write the shared table (see residuals) |

## Trust roots

| Key | Held by | Pinned in | Signs | If it is compromised |
|---|---|---|---|---|
| Platform governance | Platform team | Each boundary's read-only anchors (`platform.pub`) | The platform package (guardrails) | Any guardrail, on every domain. It cannot change a domain's package |
| Core steward: the shared core (ontology, shapes, identity parameters) | The shared-core owners | Each boundary's anchors (`core.pub`) | The core package | The shared vocabulary and shapes every boundary validates against. It cannot change a domain's package, and a different key from the platform's |
| Fabric | Fabric service | Each boundary's anchors (`fabric.pub`) | Bundle manifest, catalog, evidence checkpoints | A false bundle or catalog, and false checkpoints. It cannot change a domain's package, sign an attestation, or read data |
| One per domain: accounts, counterparties, market-data, risk-compliance, transactions | That domain's owners | That domain's anchor (`<domain>.pub`) | That domain's policy package | That domain's rules only |
| Producers: `accounts-boundary`, `risk-compliance-boundary`, `nightly-batch` | Each producer's workload | Lineage `producers.json`, mounted read-only | Attestations for the products that producer owns | Forged attestations for those products. `nightly-batch` covers `accounts/account-master` only |

No key signs for every domain, and the fabric holds no key that signs data.

## The bundle

Format `fabric-governance-bundle/v1`. The revision is a whole number that only goes up.

```
manifest.json   format, revision, issued_at, signature_algorithm, and files: {path: {sha256, size}}
manifest.sig    Ed25519 signature by the fabric key over the exact bytes of manifest.json
files/          every file the manifest lists: guardrails, ontology, identity, trust, delegation,
                catalog/products.json, domains, and each signed package with its PACKAGE.json
```

A verifier checks the fabric signature, then each file's digest, then each package against its pinned anchor, then the
revision, then the boundary's own contract copy.

## Finding: the policy engine was reachable from the agents (G1, G1b)

**Before.** Each domain's OPA ran `opa run --server` on `0.0.0.0:8181` with no authentication, on the `internal` network.
The agents were on that network too. OPA 1.0.0 accepted an unauthenticated policy write, so one HTTP call from the agent
replaced a domain's access policy. That bypassed the domain signature, the fabric bundle, the guardrails and the
boundary's verification, and no unit test saw it because the tests do not run compose networks. Each OPA also loaded its
policy from the fabric's output directory, not from what the boundary verified, so a restarted OPA could load bytes the
boundary had refused.

**After.**
- Each OPA shares its boundary's network namespace (`network_mode: service:boundary-<domain>`). It has no network of its
  own and listens on `127.0.0.1:8181`, so only that boundary, and its delegation sidecar, can reach it.
- OPA runs with `--authentication=token --authorization=basic`. The authorization policy admits the boundary's admin
  token for policy loads and health, and its decision token for `POST /v1/data/data_mesh/...` only. An unauthenticated
  call is refused with 401, and the decision token cannot write a policy.
- OPA starts with no policy. The boundary loads the policy bytes it verified from the bundle, confirms by reading them
  back that OPA serves exactly those bytes, and refuses to serve data until it does. Every pull repeats the confirmation,
  so an OPA restart is repaired by the next pull.
- Audit records name the policy revisions computed from the verified bytes, which are the rules OPA evaluated.
- Discovery holds no OPA. Its portal requests now wait for the product's owner, and the owning boundary enforces the grant.
  Previously a public product was approved by the portal at once. That is a change in behaviour.

**Checked.** `tests/unit/test_compose_doors.py` (containment, loopback, tokens, no duplicate keys in compose),
`tests/unit/test_opa_policy.py` (the OPA client against a fake OPA with the same token rules, the gate's policy, a
signed rule change activating by pull alone, the 503 while unconfirmed), and `make opa-containment` against the running
stack: no container outside a boundary reaches any OPA, and OPA refuses writes without the boundary's token.

## Finding: an owner's older package could be replayed in a newer bundle (G2)

**Before.** The gate checked the bundle's revision: a lower revision was refused, a newer one was taken. A package is
signed by its owner, but nothing recorded which of an owner's packages a boundary had admitted. So a bundle at revision
7 could carry the domain's signed package from revision 5, with its old, valid signature, and the boundary would enforce
the older rules.

**After.** Each package carries a `sequence` that the signer raises whenever the package's files change, and keeps when
they do not. A boundary keeps the highest sequence it has admitted for each package, with the digest of that package,
in its state, and it survives a restart. A lower sequence is refused whatever the bundle revision. The same sequence with
different bytes is refused too, because the owner signed two things under one number.

**Checked.** `tests/unit/test_package_sequence.py` signs real packages with the domain's key: re-signing unchanged content
keeps the sequence, a change raises it, an older package in a newer bundle is refused, a restarted boundary refuses at
startup, two contents under one sequence are refused, and a higher sequence activates. With the check disabled three of
these fail. Live, all five boundaries admitted revision 3 with the marks for all six packages persisted.

**Residual.** A boundary's first admission of a package trusts the bundle's order, as it always did: it has no earlier
high-water mark to compare with. The sequence is only as good as the owner's signer, which raises it on each change.

## Finding: the bundle's trust and gateways were not what the boundary read (G3)

**Before.** The bundle carried `trust/` (the producer keys and the trust index) and `delegation/gateways.json` (the
gateways a boundary accepts delegated calls from). The boundaries read their own mounted copies and did not compare them
with the bundle. The article would have said the fabric distributes trust while a boundary kept a pinned copy.

**After.** On admit and on each pull, the boundary compares the bundle's `trust/` files and `delegation/gateways.json`
with the mounts it reads (`LINEAGE_TRUST_DIR`, `DELEGATION_TRUST_DIR`). A difference is refused, the same as a changed
contract. A boundary therefore only runs trust the bundle has signed. It does not read trust from the bundle itself, so a
new producer key still needs the mount updated and the boundary's trust rebuilt. The fabric refuses the change until the
two agree.

**The agent registry is not in the bundle (G5).** `delegation/agents.json` named each agent's roles, and no boundary
enforced it. The domains' signed `allow_agents` is what governs which agent may act on a product, so the registry was
removed from the bundle rather than enforced.

**Checked.** `tests/unit/test_fabric_gate.py`: a gateway list with different bytes is refused, a trust key the mount does
not hold is refused, and matching mounts admit. With the comparison removed, two of these fail. Live: all five boundaries
admit the bundle, and `make trust-smoke` passes.

## Finding: the agents still shared a network with the storage (G4)

**Before.** The two agents stayed on `internal`, with Postgres, MinIO, the Iceberg catalog, Elasticsearch (the boundaries'
audit index, with security disabled), discovery and the gateway. The OPA finding was closed, but an agent could still
edit or delete audit records in Elasticsearch. The fabric's reconciliation against the hash-chained outboxes would report
the change, so it was detected, not prevented.

**After.** The agents are on their own network, `agents`. Only the five boundaries' mTLS listeners and the dev IdP (which
issues the agents' tokens) join it. The onboarding agent no longer holds `FINTECH_IRI_KEY`: `make trust-keys` mints the
two customers' IRIs with the boundaries' key and writes them into the onboarding certificate directory, and the mock
reads them from there.

**Checked.** `tests/unit/test_compose_doors.py` fails CI if an agent is on any network but `agents`, if storage, the
audit index, discovery, the gateway or Fuseki joins `agents`, or if the onboarding agent has the IRI key. `make
agent-network` checks the running stack from each agent's network: Postgres, MinIO, the Iceberg catalog, Elasticsearch,
discovery, the gateway and Fuseki are unreachable, and the IdP and the boundaries' listeners are reachable.

**Residual.** The agents' network is the one place an agent can reach. A boundary's `:8444` listener is reachable from
it by design, and a token from the IdP is the only credential an agent holds. The live check runs a probe container on
the agent's network with the agent's image, because the agents are one-shot and their own network namespace is released
when they exit.

## Finding: the shared core was signed only by the fabric (G5)

**Before.** The ontology, the shapes and the identity parameters travelled in the bundle, under the fabric's manifest
signature alone. No owner signed them, and no boundary compared its image with them. So the fabric could publish any
vocabulary, and a boundary validated writes against its image without anything tying that image to the bundle.

**After.** The core is a package of its own, `core`, with the prefix `ontology/`. It is signed under the core steward's
key, which is separate from the platform's guardrails key, and it has a pinned anchor (`core.pub`) and a sequence like
the other packages. On admit and on each pull, a boundary compares its image's core, the version derived from it, its
shapes and its identity parameters with the verified package, as it compares its trust. The identity parameters are the
ones the boundary runs with, its IdP issuer and audience and the customer-IRI rule, so a boundary configured for a
different issuer is refused. The shapes must be the bundle's exact set, because validation loads every shape in the
directory.

**Checked.** `tests/unit/test_core_package.py`: a shape the fabric edits and re-signs in the manifest is refused; a
boundary whose image carries a different core is refused at admit; an extra shape in the image is refused; an older core
package inside a newer bundle is refused by sequence, and a matching image activates a higher sequence; a boundary with
another identity is refused, and the matching identity admits; a core signed with the platform's key is refused. With
the comparison removed, two of these fail.

**Residuals.** The identity parameters in the dev bundle are the dev stack's values. A production bundle must sign the
production issuer and audience, or every boundary refuses it, which is the intended failure. The customer-IRI rule is a
string in the core, and the code that implements it is pinned by the golden vectors in `semantics/core/identity-vectors.json`,
not by a comparison at run time. The core steward's key is a separate key here; in production it sits with the
shared-core owners, not the platform team.

## The seam


`make fabric-demo` runs demo 1 end to end, and this is the question it answers: an agent asks a cross-domain question
about a customer's risk.

1. The agent asks the fabric's catalog for the products and gets, for each, the owning boundary and the path to ask.
2. It reads risk scores from `boundary-risk-compliance` with its own delegated token. Allowed.
3. It asks `boundary-accounts` for account facts with a token for that boundary. Refused: the guardrails do not show
   personal data to a delegated read, whatever the domain says.
4. It proposes a review note to the risk boundary. The owner decides; nothing is written until then.
5. The evidence log shows the chain for the person, both decisions included, from metadata only.

Step 3 is the one a reader may want changed. It is a policy decision, not a gap in the mechanism. Only accounts and
risk-compliance have fixture data in this repo, so a second permitted domain needs a new fixture before the seam can
read from two domains the policy allows.

## The seven demos

| Demo | Claim | Expected result |
|---|---|---|
| `demo_1_seam` | One cross-domain question, discovered through the fabric | Risk read 200; accounts read refused; proposal 201; evidence shows both decisions |
| `demo_2_fabric_down` | Boundaries keep enforcing with the fabric down | Enforcement continues with the fabric down; the outage is recorded and the next pull clears it |
| `demo_3_fabric_edits_policy` | The fabric cannot write domain rules | Edited rule refused; boundary stays on its last good revision |
| `demo_4_rollback_refused` | Republishing an older bundle is refused | Revision 2 refused after revision 3 was admitted |
| `demo_5_forged_evidence` | The fabric cannot forge evidence | Forged snapshot does not verify; edited record reported; edited log entry breaks the chain; an outbox line edited after shipping is reported and not indexed |
| `demo_6_one_domain_cannot_sign` | One domain cannot sign for another | Risk-compliance signature on an accounts snapshot does not verify; the accounts key's does |
| `demo_7_drift` | A held boundary shows in the drift report | The held boundary is named behind revision 4 until its pull activates it; the report then shows in sync |

## Run it

```bash
make trust-keys          # dev keys, CA, fabric key and anchors, policy packages, and the governance bundle in platform/fabric/out (run before docker compose up)
make fabric-test         # the fabric's unit tests
make fabric-demo         # the seven demos
```

With the stack up, `GET /fabric/status` on a boundary reports what it enforces, when it last pulled, and its last refusal.
It is served on a loopback admin listener (`127.0.0.1:9100`) that compose and nginx do not publish. Each boundary also
writes that status to the shared status directory, and `python -m fabric.drift --status-dir <dir>` builds the drift
report from those files. nginx routes only `/products/` to a boundary.

## Residuals

These are real limits of the current version. They are listed so nobody mistakes them for finished work.

- **Shared grant table.** Grants are still one Postgres table that every boundary reads. A boundary checks the grant for
  its own products, but the table is not partitioned by domain.
- **Shared, writable attestation directory in compose.** The boundaries write attestations into one directory. A
  boundary can only write what its own key signs, and readers verify signatures, so a foreign file is refused. The
  directory itself is still shared.
- **Checkpoints must live outside the log's writer.** A writer with file access can delete checkpoints, and the log
  then verifies. The checkpoints have to be published somewhere that writer cannot edit.
- **The evidence collector runs by hand.** `python -m fabric.collect` reads the boundaries' outboxes. It is not scheduled,
  and the evidence query is a library call, not an endpoint.
- **The catalog is not in compose.** The discovery app runs in-process in the demos and against a published bundle with
  `FABRIC_BUNDLE_DIR`. Agents in the live stack still use the portal.
- **The revision counter lives in the output directory.** Deleting the published bundle restarts the count at 1, and
  every boundary then refuses it as a rollback. That fails closed, but it stops the platform until someone restores the
  bundle or raises the revision. A persisted high-water mark is the fix.
- **Contracts still come from the image.** The boundary reads its own domain's product fields from its image copy, so a
  contract change the bundle carries is refused until the image is rebuilt. Rules activate by pull alone.
- **An OPA restart denies until the next pull.** A restarted OPA starts empty, so decisions are denied (fail closed) until
  the boundary's next pull reloads the verified policy, up to one pull interval. The status reports `policy_confirmed`
  as it was before the restart until then.
- **The delegation sidecar shares the boundary's namespace, and so can reach its OPA on loopback.** It is platform code
  with its own key, but it is inside the boundary's trust zone.
- **Withholding is not detected.** The outbox chain shows that what a boundary sent is consistent. A boundary that never
  sends a record, or truncates the tail of its own file, is not caught by the chain. A checkpoint kept outside the
  boundary's reach is the fix.
- **Max staleness is off by default.** Unset, a boundary keeps enforcing through an outage, so rules revoked during the
  outage stay in force there. When `FABRIC_MAX_STALENESS_SECONDS` is set, data reads fail closed with 503. Writes are not
  gated by it.
- **Boundaries do not compare the bundle's trust and delegation copies.** The bundle publishes `trust/` and
  `delegation/`, but the lineage and delegation checks read each boundary's mounted directory, and the gate does not
  compare the two. A mismatch is not detected. The fix is to compare them on admit, or to read them from the verified bundle.
- **The fabric is a single instance in compose.** Its outage is handled as described above, but there is no replica
  or failover.
- **A retired key is still in the producer directory.** `governed-writer.pub` is in `trust-config` with no product
  mapped to it. It should be removed so nobody reads it as a live signer.
- **Keys are dev keys.** `make trust-keys` writes the fabric, platform and domain keys to gitignored directories. Production
  puts them in KMS, with the anchors distributed to each boundary's read-only configuration.
- **The old Elasticsearch discovery does not exist.** Elasticsearch holds only the audit index. The path marked
  `fabric-before` is the in-memory YAML portal in `platform/discovery/backend`. It still runs for the human portal.

## Where to read next

- The brief's acceptance criteria are in the PR descriptions for F1 to F8.
- [Trust gaps](trust-gaps.md): the boundary, identity and grants this builds on.
- [Agent gaps](agent-gaps.md): agents as governed participants.
- [Architecture overview](../../architecture/00-overview.md): the fabric in the overall design.
