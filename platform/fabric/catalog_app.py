"""The fabric's discovery endpoint (fabric F6). Agents ask here what exists and which boundary to ask.

It answers only from the verified governance bundle, read at startup, and it never reads rows or calls a boundary. Every
route returns catalog metadata. The app refuses to start without a bundle that verifies.

    uvicorn fabric.catalog_app:get_app --factory --app-dir platform     (FABRIC_BUNDLE_DIR, FABRIC_ANCHORS_DIR)
"""

import json
import os
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, HTTPException, Query

from .catalog import CatalogError, check_against_contracts, route_for, search
from .packages import anchors_from_dir, load_anchor, verify_packages
from .verify import BundleError, load_bundle


def create_catalog_app(catalog: dict, *, inferred: Optional[Dict[str, float]] = None) -> FastAPI:
    """An app over one verified catalog. `inferred` (popularity and the like) only orders search results."""
    app = FastAPI(title="Fabric discovery", description="What products exist and which boundary to ask. No rows.")
    products = catalog["products"]

    @app.get("/health")
    async def health():
        return {"status": "healthy", "products": len(products)}

    @app.get("/catalog/products")
    async def list_products(query: Optional[str] = Query(None), domain: Optional[str] = Query(None)):
        return search(catalog, query=query, domain=domain, inferred=inferred)

    @app.get("/catalog/products/{product_id}")
    async def product(product_id: str):
        if product_id not in products:
            raise HTTPException(status_code=404, detail="no such product in the catalog")
        return products[product_id]

    @app.get("/catalog/products/{product_id}/route")
    async def route(product_id: str):
        """Which boundary owns the product, the path to ask, and the signed access and write fields."""
        if product_id not in products:
            raise HTTPException(status_code=404, detail="no such product in the catalog")
        return route_for(products[product_id])

    return app


def load_verified_catalog(bundle_dir: Path, anchors_dir: Path) -> dict:
    """The catalog from a bundle that verifies: the fabric signature, every package, and the catalog's own digest."""
    fabric_key = load_anchor(Path(anchors_dir) / "fabric.pub")
    pinned = {name: key for name, key in anchors_from_dir(anchors_dir).items() if name != "fabric"}
    try:
        _, contents = load_bundle(Path(bundle_dir), fabric_key)
        verify_packages(contents, pinned)
    except BundleError as exc:
        raise RuntimeError(f"the catalog refuses to start: {exc}") from exc
    if "catalog/products.json" not in contents:
        raise RuntimeError("the catalog refuses to start: the bundle has no catalog")
    catalog = json.loads(contents["catalog/products.json"])
    contracts = {}
    for domain in {entry["domain"] for entry in catalog["products"].values()}:
        contracts[domain] = json.loads(contents[f"domains/{domain}/contracts.json"])
    try:
        check_against_contracts(catalog, contracts)
    except CatalogError as exc:
        raise RuntimeError(f"the catalog refuses to start: {exc}") from exc
    return catalog


def get_app() -> FastAPI:
    bundle = os.getenv("FABRIC_BUNDLE_DIR")
    if not bundle:
        raise RuntimeError("FABRIC_BUNDLE_DIR is required: the catalog serves only a verified bundle")
    catalog = load_verified_catalog(Path(bundle), Path(os.getenv("FABRIC_ANCHORS_DIR", "/fabric/anchors")))
    return create_catalog_app(catalog)
