"""Which workload produces which product, and the key name for that workload.

This is the development mapping used by tools/dev-keys/. Production states the same mapping in the trust
configuration that the boundary reads, which is written and reviewed by the platform team, never by a producer.
"""

from shared.identity.spiffe import boundary_signer

# The products a boundary writes (direct writes, accepted proposals, subject consent) are signed by that domain's own
# boundary key (fabric F1). The boundary is the producer of record, and each statement names the service or the agent
# that wrote it (written_by). A risk-compliance boundary cannot produce a valid statement for an accounts product.
RISK = boundary_signer("risk-compliance")
ACCOUNTS = boundary_signer("accounts")

PRODUCERS = {
    "risk-compliance.risk-scores": RISK,
    "accounts.customer-intake": ACCOUNTS,
    "risk-compliance.score-freshness-summary": RISK,
    "accounts.account-master": ("nightly-batch", "spiffe://chakracommerce.com/ns/batch/sa/nightly"),
    # The governed write path. Only accepted proposals reach this product, so the boundary is its producer of record.
    "risk-compliance.risk-review-notes": RISK,
}
