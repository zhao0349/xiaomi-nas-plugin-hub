"""A single owner-only synthetic sample in the directory approved by the Hub."""
import os


def resolve_media(owner, asset_id):
    # For a real gallery, check the current owner's album ACL on every call.
    if owner and owner == os.environ.get("NAS_USER_ID") and asset_id == "sample":
        return {"path": "sample.mp4", "version": "1"}


def application(environ, start_response):
    start_response("404 Not Found", [("Content-Length", "0")])
    return []
