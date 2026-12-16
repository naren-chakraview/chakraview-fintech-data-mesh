"""Publish the governance bundle: `python -m fabric.publish --out <dir>` (with platform/ on the path).

The fabric key signs it. Its revision is one more than the revision already in <dir>. Development keys come from
`make trust-keys` and are gitignored; production uses KMS.
"""

import argparse
import sys
from pathlib import Path

from .bundle import collect, load_private_key, write_bundle

REPO = Path(__file__).resolve().parents[2]
DEFAULT_KEY = Path(__file__).resolve().parent / "keys/fabric.key"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="directory the bundle is written to")
    parser.add_argument("--key", default=DEFAULT_KEY, type=Path, help="the fabric's Ed25519 private key (PEM)")
    parser.add_argument("--repo", default=REPO, type=Path, help="repository the sources are read from")
    args = parser.parse_args(argv)
    if not args.key.exists():
        sys.exit(f"no fabric key at {args.key}: run `make trust-keys` first")
    manifest = write_bundle(args.out, collect(args.repo), load_private_key(args.key.read_bytes()))
    print(f"published revision {manifest['revision']} with {len(manifest['files'])} files to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
