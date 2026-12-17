"""Verify a governance bundle before anything uses it: the fabric signature, then every file's digest and size.

Used by the boundaries (F4) and by the tests. Any problem raises BundleError, and nothing from the bundle is trusted.
"""

import base64
import binascii
import json
from pathlib import Path
from typing import Dict, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .bundle import BUNDLE_FORMAT, _sha256


class BundleError(Exception):
    """The bundle is missing, unsigned, tampered, or not the format this code reads."""


def _safe_relative(path: str) -> bool:
    parts = Path(path).parts
    return bool(path) and not Path(path).is_absolute() and ".." not in parts and "\\" not in path


def load_bundle(bundle_dir: Path, public_key: Ed25519PublicKey) -> Tuple[dict, Dict[str, bytes]]:
    """Return (manifest, {path: bytes}) only if the signature and every digest verify and no file is unlisted."""
    bundle_dir = Path(bundle_dir)
    try:
        manifest_bytes = (bundle_dir / "manifest.json").read_bytes()
        signature = base64.b64decode((bundle_dir / "manifest.sig").read_text().strip(), validate=True)
    except (OSError, ValueError, binascii.Error) as exc:
        raise BundleError("bundle is missing its manifest or signature") from exc

    try:
        public_key.verify(signature, manifest_bytes)
    except InvalidSignature as exc:
        raise BundleError("the fabric signature does not verify") from exc

    try:
        manifest = json.loads(manifest_bytes)
    except ValueError as exc:
        raise BundleError("manifest is not JSON") from exc
    if manifest.get("format") != BUNDLE_FORMAT:
        raise BundleError("unknown bundle format")

    listed = manifest.get("files", {})
    contents: Dict[str, bytes] = {}
    for path, meta in listed.items():
        if not _safe_relative(path):
            raise BundleError(f"unsafe path in manifest: {path}")
        try:
            data = (bundle_dir / "files" / path).read_bytes()
        except OSError as exc:
            raise BundleError(f"listed file is missing: {path}") from exc
        if len(data) != meta.get("size") or _sha256(data) != meta.get("sha256"):
            raise BundleError(f"file does not match its digest: {path}")
        contents[path] = data

    on_disk = {str(p.relative_to(bundle_dir / "files")) for p in (bundle_dir / "files").rglob("*") if p.is_file()}
    unlisted = on_disk - set(listed)
    if unlisted:
        raise BundleError(f"file not in the manifest: {sorted(unlisted)[0]}")
    return manifest, contents
