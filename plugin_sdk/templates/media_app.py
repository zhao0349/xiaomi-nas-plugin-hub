"""Fixed synthetic samples in the directory approved by the Hub."""
import os

SAMPLES = {"sample": "sample.mp4", "sample-mov": "sample.mov"}


def resolve_media(owner, asset_id):
    # For a real gallery, check the current owner's album ACL on every call.
    if owner and owner == os.environ.get("NAS_USER_ID") and asset_id in SAMPLES:
        return {"path": SAMPLES[asset_id], "version": "1"}


def application(environ, start_response):
    start_response("404 Not Found", [("Content-Length", "0")])
    return []
