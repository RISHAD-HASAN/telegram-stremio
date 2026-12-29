"""Catalog sort helper.

The auto-sync / virtual-library engine that used to live here was removed
during cleanup (nothing calls it any more). Only catalog_sort_key remains,
used by stremio_routes.get_catalog to order items by release date.
"""


def catalog_sort_key(item: dict) -> str:
    return str(item.get("release_date") or item.get("updated_on") or item.get("added_at") or "")


