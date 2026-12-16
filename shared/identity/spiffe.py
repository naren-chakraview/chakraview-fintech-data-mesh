"""Read the SPIFFE ID from a client certificate's URI SAN."""

import urllib.parse

from cryptography import x509
from cryptography.x509.oid import ExtensionOID

TRUST_DOMAIN = "chakracommerce.com"


def boundary_spiffe_id(domain: str) -> str:
    """The SPIFFE ID of one domain's boundary (fabric F1): spiffe://<trust domain>/ns/<domain>/sa/boundary."""
    return f"spiffe://{TRUST_DOMAIN}/ns/{domain}/sa/boundary"


def boundary_signer(domain: str) -> tuple:
    """(key name, SPIFFE ID) of the key a domain's boundary signs its accepted writes with. The key is that domain's
    alone: no other boundary holds it, so no boundary can produce a valid statement for another domain's product."""
    return f"{domain}-boundary", boundary_spiffe_id(domain)


class IdentityError(Exception):
    """The certificate does not carry exactly one SPIFFE ID."""


def spiffe_id_from_pem(pem: str) -> str:
    """Return the single spiffe:// URI SAN of a PEM certificate. Accepts a URL-escaped PEM (as nginx forwards it)."""
    if not pem:
        raise IdentityError("no client certificate")
    text = urllib.parse.unquote(pem)
    try:
        certificate = x509.load_pem_x509_certificate(text.encode())
    except ValueError as exc:
        raise IdentityError("client certificate is not valid PEM") from exc

    try:
        san = certificate.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    except x509.ExtensionNotFound as exc:
        raise IdentityError("client certificate has no SAN") from exc

    ids = [uri for uri in san.get_values_for_type(x509.UniformResourceIdentifier)
           if uri.startswith("spiffe://")]
    if len(ids) != 1:
        raise IdentityError(f"expected exactly one SPIFFE ID, found {len(ids)}")
    return ids[0]
