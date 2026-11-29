"""Part pictures on estimate lines and parts orders, so the shop can see what it is adding and picking up.

A part line can carry a link the office pasted (a supplier product page or a picture) in `part_link`, and
the picture found from it in `part_image_url`. A product page is read once, on save, for its og:image /
twitter:image / image_src. Shop only: nothing here shows on a customer page.

Fetching is guarded against reaching the shop's own network: https only, port 443, every resolved address
must be public, the connection is pinned to the address that was checked, redirects are followed by hand
(at most 3, each re-checked), 5 second timeout, at most 1 MB read. Any failure returns None and the line
still saves.
"""
import ipaddress
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

MAX_URL = 2000
MAX_BYTES = 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT = 5.0
DEADLINE = 12.0  # all hops together
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
SHOWABLE = ("image/jpeg", "image/png", "image/webp", "image/gif")  # attachment types a browser shows inline
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36")
_transport = None  # tests put an httpx.MockTransport here; never the network in tests


def clean_image_url(url) -> str | None:
    """The URL if it is a plain https link a page can show or open, else None."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url or len(url) > MAX_URL:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.hostname or "@" in parts.netloc:
        return None
    if parts.username or parts.password or port == 0:
        return None
    return url


def _looks_like_image(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(IMAGE_EXTS)


def _public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified or not ip.is_global)


def _resolve(host: str) -> list[str]:
    """Every address the host resolves to (tests replace this)."""
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _safe_address(url: str) -> tuple[str, str] | None:
    """(host, pinned address) when the https URL points only at public addresses on port 443, else None."""
    if clean_image_url(url) is None:
        return None
    parts = urlsplit(url)
    if parts.port not in (None, 443):
        return None
    host = parts.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".internal") or host.endswith(".local"):
        return None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return (host, host) if _public(literal) else None
    try:
        addresses = _resolve(host)
    except (OSError, UnicodeError):
        return None
    ips = []
    for raw in addresses:
        try:
            ips.append(ipaddress.ip_address(raw.split("%")[0]))
        except ValueError:
            return None
    if not ips or not all(_public(ip) for ip in ips):
        return None
    return host, str(ips[0])


def _fetch(url: str) -> tuple[str, str, bytes] | None:
    """GET a public https URL. Returns (final url, content type, first 1 MB of body) or None."""
    started = time.monotonic()
    client = httpx.Client(timeout=TIMEOUT, follow_redirects=False, trust_env=False, transport=_transport)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if time.monotonic() - started > DEADLINE:
                return None
            target = _safe_address(url)
            if target is None:
                return None
            host, address = target
            parts = urlsplit(url)
            netloc = f"[{address}]" if ":" in address else address
            pinned = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
            request = client.build_request(
                "GET", pinned,
                headers={"Host": host, "User-Agent": USER_AGENT,
                         "Accept": "text/html,application/xhtml+xml,image/*;q=0.9,*/*;q=0.5"},
                extensions={"sni_hostname": host})
            response = client.send(request, stream=True)
            try:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        return None
                    url = urljoin(url, location.strip())
                    continue
                if response.status_code != 200:
                    return None
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) >= MAX_BYTES or time.monotonic() - started > DEADLINE:
                        break
                kind = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
                return url, kind, bytes(body[:MAX_BYTES])
            finally:
                response.close()
        return None
    finally:
        client.close()


class _MetaImage(HTMLParser):
    """Reads og:image, twitter:image and the first <link rel="image_src"> from a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs if k}
        if tag == "meta":
            name = (a.get("property") or a.get("name") or "").strip().lower()
            if name in ("og:image", "og:image:secure_url", "og:image:url", "twitter:image", "twitter:image:src"):
                key = "og" if name.startswith("og:") else "twitter"
                if a.get("content", "").strip():
                    self.found.setdefault(key, a["content"].strip())
        elif tag == "link" and "image_src" in a.get("rel", "").lower().split():
            if a.get("href", "").strip():
                self.found.setdefault("link", a["href"].strip())


def image_in_page(html: str, base_url: str) -> str | None:
    """The page's own picture of itself, resolved against base_url, or None."""
    parser = _MetaImage()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # a broken page just has no picture
        pass
    for key in ("og", "twitter", "link"):
        if key in parser.found:
            found = clean_image_url(urljoin(base_url, parser.found[key]))
            if found:
                return found
    return None


def image_from_link(url) -> str | None:
    """A picture URL for a pasted link: the link itself when it is a picture, else the product page's
    og:image / twitter:image / image_src. None on any problem."""
    url = clean_image_url(url)
    if url is None:
        return None
    if _looks_like_image(url):
        return url
    try:
        fetched = _fetch(url)
    except Exception:  # timeouts, TLS, bad responses: no picture, the line still saves
        return None
    if fetched is None:
        return None
    final_url, kind, body = fetched
    if kind.startswith("image/"):
        return clean_image_url(final_url)
    if kind not in ("text/html", "application/xhtml+xml", ""):
        return None
    return image_in_page(body.decode("utf-8", errors="replace"), final_url)


# ---------------------------------------------------------------- showing pictures (shop pages only)

def _key(description) -> str:
    from app.owner_sheet import part_key
    return part_key(description)


def _line_photos(db, ro_id: int) -> dict[int, int]:
    """Line id -> id of the first showable photo tied to that line."""
    from sqlalchemy.orm import load_only
    from app.models import RoAttachment
    rows = (db.query(RoAttachment)
            .options(load_only(RoAttachment.id, RoAttachment.line_item_id, RoAttachment.content_type))
            .filter(RoAttachment.repair_order_id == ro_id, RoAttachment.line_item_id.isnot(None),
                    RoAttachment.content_type.in_(SHOWABLE))
            .order_by(RoAttachment.id).all())
    out: dict[int, int] = {}
    for att in rows:
        out.setdefault(att.line_item_id, att.id)
    return out


def for_job(db, ro, parts=None) -> dict[int, dict]:
    """Part line id -> {"src", "href"} for the job's part lines that have a picture or a link.

    The picture is the line's own, else a photo tied to the line, else the newest parts order for the
    same part. Tapping opens the product link when there is one, else the picture."""
    from app.models import PartsOrder
    lines = [li for li in ro.line_items if li.item_type == "part"]
    if not lines:
        return {}
    photos = _line_photos(db, ro.id)
    if parts is None:
        parts = db.query(PartsOrder).filter(PartsOrder.repair_order_id == ro.id).order_by(PartsOrder.id.desc()).all()
    part_pics: dict[str, str] = {}
    for p in sorted(parts, key=lambda x: x.id or 0, reverse=True):
        src = clean_image_url(p.image_url)
        if src:
            part_pics.setdefault(_key(p.description), src)
    out = {}
    for li in lines:
        src = clean_image_url(li.part_image_url)
        if not src and li.id in photos:
            src = f"/ro/{ro.id}/attachments/{photos[li.id]}"
        if not src:
            src = part_pics.get(_key(li.description))
        href = clean_image_url(li.part_link) or src
        if src or href:
            out[li.id] = {"src": src, "href": href}
    return out


def for_parts(parts, ro, line_pics: dict[int, dict]) -> dict[int, dict]:
    """Parts order id -> {"src", "href"}: the order's own picture, else its matching part line's."""
    by_key: dict[str, dict] = {}
    for li in ro.line_items:
        if li.id in line_pics:
            by_key.setdefault(_key(li.description), line_pics[li.id])
    out = {}
    for p in parts:
        src = clean_image_url(p.image_url)
        link = clean_image_url(getattr(p, "part_link", None))
        pic = {"src": src, "href": link or src} if src else by_key.get(_key(p.description))
        if not pic and link:
            pic = {"src": None, "href": link}  # no picture from the store's page: the link still opens
        if pic:
            out[p.id] = pic
    return out
