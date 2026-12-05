"""/static files: browser caching and cache-busting.

Links that carry ?v=<content hash> (see static_v) can be kept by browsers for a week, because a
changed file gets a new link. Links without ?v= (gallery photos, scripts not yet versioned) are
kept five minutes and then rechecked with the ETag, so a deploy is never stale for long.
"""
import hashlib
import os

from fastapi.staticfiles import StaticFiles

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
VERSIONED_CACHE = "public, max-age=604800, immutable"  # 7 days; the ?v= changes with the file
UNVERSIONED_CACHE = "public, max-age=300"  # 5 minutes, then a quick 304 check

_hashes: dict[tuple[str, int, int], str] = {}


def static_v(name: str) -> str:
    """Short hash of app/static/<name>'s contents, for /static/<name>?v=... in templates."""
    path = os.path.realpath(os.path.join(STATIC_DIR, name))
    if not path.startswith(os.path.realpath(STATIC_DIR) + os.sep):
        return ""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _hashes:
        with open(path, "rb") as f:
            _hashes[key] = hashlib.sha256(f.read()).hexdigest()[:10]
    return _hashes[key]


class CachedStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            query = (scope.get("query_string") or b"").split(b"&")
            versioned = any(part.startswith(b"v=") and len(part) > 2 for part in query)
            response.headers["Cache-Control"] = VERSIONED_CACHE if versioned else UNVERSIONED_CACHE
        return response
