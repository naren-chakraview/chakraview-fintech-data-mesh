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

The OPA containers load their policy from the published bundle files, read-only, so the policy that decides is the
policy the boundary verified.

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
| `demo_2_fabric_down` | Boundaries keep enforcing with the fabric down | Allowed read 200 and forbidden read 403, before and after; same revision back when the fabric returns |
| `demo_3_fabric_edits_policy` | The fabric cannot write domain rules | Edited rule refused; boundary stays on its last good revision |
| `demo_4_rollback_refused` | Republishing an older bundle is refused | Revision 2 refused after revision 3 was admitted |
| `demo_5_forged_evidence` | The fabric cannot forge evidence | Forged snapshot does not verify; edited record reported; edited log entry breaks the chain |
| `demo_6_one_domain_cannot_sign` | One domain cannot sign for another | Risk-compliance signature on an accounts snapshot does not verify; the accounts key's does |
| `demo_7_drift` | A held boundary shows in the drift report | Held boundary reports revision 4 published but not enforced; the restarted one reports none |

## Run it

```bash
make trust-keys          # dev keys, CA, the fabric key and anchors, signed fixture attestations
make fabric-sign         # the platform and domain policy packages
make fabric-publish      # the governance bundle, in platform/fabric/out (run before docker compose up)
make fabric-test         # the fabric's unit tests
make fabric-demo         # the seven demos
```

With the stack up, `GET /fabric/status` on a boundary reports what it enforces and the drift from what is published.
The app serves it on both of the boundary's listeners, and nginx routes only `/products/` to a boundary.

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
- **The boundary checks its policy copy at startup and on each pull.** A change to the boundary's policy files between
  pulls is not detected until the next pull. A pulled bundle activates only if the policy it carries matches the copy the
  boundary loads, so a new rule needs a new image, not only a new bundle.
- **Withholding is not detected.** The outbox chain shows that what a boundary sent is consistent. A boundary that never
  sends a record, or truncates the tail of its own file, is not caught by the chain. A checkpoint kept outside the
  boundary's reach is the fix.
- **Max staleness is off by default.** Unset, a boundary keeps enforcing through an outage, so rules revoked during the
  outage stay in force there. When `FABRIC_MAX_STALENESS_SECONDS` is set, data reads fail closed with 503. Writes are not
  gated by it.
- **Keys are dev keys.** `make trust-keys` writes the fabric, platform and domain keys to gitignored directories. Production
  puts them in KMS, with the anchors distributed to each boundary's read-only configuration.
- **The old Elasticsearch discovery does not exist.** Elasticsearch holds only the audit index. The path marked
  `fabric-before` is the in-memory YAML portal in `platform/discovery/backend`. It still runs for the human portal.

## Where to read next

- The brief's acceptance criteria are in the PR descriptions for F1 to F8.
- [Trust gaps](trust-gaps.md): the boundary, identity and grants this builds on.
- [Agent gaps](agent-gaps.md): agents as governed participants.
- [Architecture overview](../../architecture/00-overview.md): the fabric in the overall design.
