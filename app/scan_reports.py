"""Scan tool reports on jobs: the LAUNCH scan tool's emailed report lands on the right job by VIN.

The scan tool (LAUNCH X-431) emails each report to the shop mailbox from diagnostic_report@cnlaunch.com,
with the VIN in the subject (MAKE_VIN_TYPE_YYYYMMDDHHMMSS.pdf) and a link to the PDF, no attachment.

1. Intake. When the inbox stores a scan tool email (app/mail_sync.store_message), a row is saved here
   as "waiting". After the mailbox check, process_waiting() downloads the PDF from the scan tool's own
   site (only those hosts), reads the VIN, codes and Pre or Post from it, and files it.
2. Matching. One open job on that VIN: it goes there by itself. Two or more open jobs on that VIN: the
   one whose car is marked here; if neither or both, it asks. VIN only on a closed job, or on no vehicle:
   it asks once in Questions for you, with the jobs it could be as answer buttons. The answer files it
   (and saves the VIN on the vehicle when the picked job's vehicle had none).
3. Pre or post. Taken from the report when it says so ("Pre-Repair" / "Post-Repair"); otherwise the
   first scan on a job is the pre-scan and the next is the post-scan. One tap swaps them.
4. Job card. Pre and post show side by side; each post-scan code is matched to the pre-scan.
5. Customer link. The codes show in plain words, before and after, unless the scan is hidden or the
   office turned "Computer scan codes" off. Nothing is texted to anyone, ever, from here.
6. History. import_mail() runs the same filing on scan emails already in the inbox (last 90 days) and
   asks Gmail for older ones it doesn't have yet. Upload scan on the job card adds one by hand. A scan
   waiting for a job files itself once its VIN shows up on exactly one open job (VIN sync).

Reports live in their own table (scan_reports). The app does not create tables on start: until
migrations/20261207_scan_reports.sql is applied, the job page leaves the card out and every other page
works as before.
"""
import base64
import hashlib
import json
import logging
import re
import time
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, LargeBinary, String, Text, inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, deferred

from app.database import Base

log = logging.getLogger("uvicorn.error")

OFFICE = ("owner", "admin", "office")
STAFF = OFFICE + ("tech",)
SENDERS = ("diagnostic_report@cnlaunch.com",)
SENDER_DOMAINS = ("cnlaunch.com",)
# Only the scan tool's own file hosts are ever fetched.
DOWNLOAD_HOSTS = ("dbscar.com", "cnlaunch.com", "x431.com")
MAX_BYTES = 15 * 1024 * 1024
MAX_TRIES = 6
RETRY_AFTER = timedelta(minutes=5)
IMPORT_DAYS = 90
VIN_RE = re.compile(r"\b([A-HJ-NPR-Z0-9]{17})\b")
QUESTION_PREFIX = "scan:"
KEEP_OUT = "Not a customer car"
NEW_JOB = "Start a new job"


class ScanReport(Base):
    __tablename__ = "scan_reports"
    id = Column(Integer, primary_key=True)
    repair_order_id = Column(Integer, ForeignKey("repair_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    # waiting (email in, PDF not read yet), needs_job (asked in Questions for you), filed, kept_out, failed
    status = Column(String(16), nullable=False, default="waiting", index=True)
    source = Column(String(16), nullable=False, default="email")  # email, import, upload
    mail_message_id = Column(Integer, nullable=True, unique=True)  # no FK: the mail inbox rollback drops mail_messages
    source_url = Column(Text)
    subject = Column(String(255))
    vin = Column(String(17), index=True)
    year = Column(Integer)
    make = Column(String(64))
    model = Column(String(128))
    odometer = Column(Integer)
    tested_at = Column(DateTime(timezone=True))
    tool = Column(String(32), default="LAUNCH")
    report_type = Column(String(32))  # all-system, codes
    kind = Column(String(8))           # pre, post
    kind_from = Column(String(8))      # report, order, staff
    codes = Column(Text)               # JSON list of {system, code, text, state}
    ok_systems = Column(Text)          # JSON list of system names with no codes
    hidden = Column(Boolean, nullable=False, default=False)  # True: the customer link leaves it out
    fingerprint = Column(String(64), unique=True)
    filename = Column(String(200))
    content_type = Column(String(64))
    size = Column(Integer)
    data = deferred(Column(LargeBinary))
    tries = Column(Integer, nullable=False, default=0)
    next_try_at = Column(DateTime(timezone=True))
    last_error = Column(String(255))
    question_id = Column(Integer)
    filed_by = Column(String(64))
    filed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    def code_list(self) -> list[dict]:
        try:
            value = json.loads(self.codes or "[]")
        except ValueError:
            return []
        return value if isinstance(value, list) else []

    def ok_list(self) -> list[str]:
        try:
            value = json.loads(self.ok_systems or "[]")
        except ValueError:
            return []
        return value if isinstance(value, list) else []

    @property
    def is_pdf(self) -> bool:
        return (self.content_type or "") == "application/pdf"

    @property
    def vehicle_words(self) -> str:
        return " ".join(str(p) for p in (self.year, self.make, self.model) if p) or "Vehicle"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value):
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


_ready: dict = {}


def ready(db: Session) -> bool:
    """True once the scan_reports table exists. A missing table is checked again a minute later."""
    bind = db.get_bind()
    at, ok = _ready.get(id(bind), (0.0, False))
    if ok or (at and time.monotonic() - at < 60):
        return ok
    try:
        # The session's own connection: the mail check calls this mid-transaction, and checking through the
        # engine could hand a shared connection back to the pool and roll the mail back.
        ok = inspect(db.connection()).has_table("scan_reports")
    except SQLAlchemyError:
        ok = False
    _ready[id(bind)] = (time.monotonic(), ok)
    return ok


# ---------------------------------------------------------------------------------------------------
# Reading the PDF. LAUNCH reports draw text in a font whose bytes are glyph numbers, so the text is
# read through each font's ToUnicode map, one line per text block or line move.
# ---------------------------------------------------------------------------------------------------

_OBJ = re.compile(rb"(\d+)\s+(\d+)\s+obj\b(.*?)\bendobj", re.S)
_MAX_INFLATED = 8 * 1024 * 1024


def _objects(data: bytes) -> dict[int, bytes]:
    out = {}
    for m in _OBJ.finditer(data):
        out[int(m.group(1))] = m.group(3)
    return out


def _stream_of(body: bytes, objs: dict) -> bytes | None:
    """The (inflated) stream of an object body, or None."""
    at = body.find(b"stream")
    if at < 0:
        return None
    head = body[:at]
    start = at + len(b"stream")
    if body[start:start + 2] == b"\r\n":
        start += 2
    elif body[start:start + 1] in (b"\n", b"\r"):
        start += 1
    raw = None
    m = re.search(rb"/Length\s+(\d+)(\s+(\d+)\s+R)?", head)
    if m:
        if m.group(2):
            ref = objs.get(int(m.group(1)), b"").strip()
            length = int(ref) if ref.isdigit() else None
        else:
            length = int(m.group(1))
        if length is not None and start + length <= len(body):
            raw = body[start:start + length]
    if raw is None:
        end = body.rfind(b"endstream")
        raw = body[start:end if end > 0 else len(body)].rstrip(b"\r\n")
    fm = re.search(rb"/Filter\s*(\[[^\]]*\]|/\w+)", head)
    for name in re.findall(rb"/(\w+)", fm.group(1)) if fm else []:
        try:
            if name in (b"ASCII85Decode", b"A85"):
                text = raw.strip()
                text = text[:-2] if text.endswith(b"~>") else text
                raw = base64.a85decode(text.replace(b"\n", b"").replace(b"\r", b"").replace(b" ", b""))
            elif name in (b"FlateDecode", b"Fl"):
                raw = zlib.decompressobj().decompress(raw, _MAX_INFLATED)
            else:
                return None  # a filter we don't read: leave this stream out
        except (zlib.error, ValueError):
            return None
    return raw


def _cmap(text: bytes) -> dict[int, str]:
    """A ToUnicode CMap as {code: text}."""
    out: dict[int, str] = {}

    def uni(hexs: bytes) -> str:
        h = hexs.decode("ascii", "ignore")
        try:
            return bytes.fromhex(h).decode("utf-16-be", "ignore")
        except ValueError:
            return ""

    for block in re.findall(rb"beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            out[int(src, 16)] = uni(dst)
    for block in re.findall(rb"beginbfrange(.*?)endbfrange", text, re.S):
        for m in re.finditer(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])", block):
            lo, hi, dst = int(m.group(1), 16), int(m.group(2), 16), m.group(3)
            if hi - lo > 65535:
                continue
            if dst.startswith(b"["):
                for i, item in enumerate(re.findall(rb"<([0-9A-Fa-f]*)>", dst)):
                    out[lo + i] = uni(item)
            else:
                base = dst.strip(b"<>")
                start = int(base, 16) if base else 0
                width = max(len(base), 4)
                for i in range(hi - lo + 1):
                    out[lo + i] = uni(format(start + i, f"0{width}x").encode())
    return out


def _literal(data: bytes, i: int) -> tuple[bytes, int]:
    """Reads a PDF literal string starting after '(' at i. Returns (bytes, index after ')')."""
    out = bytearray()
    depth = 1
    n = len(data)
    while i < n:
        c = data[i]
        if c == 0x5C:  # backslash
            i += 1
            if i >= n:
                break
            e = data[i]
            mapping = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12}
            if e in mapping:
                out.append(mapping[e])
                i += 1
            elif 0x30 <= e <= 0x37:
                digits = bytes([e])
                i += 1
                while i < n and len(digits) < 3 and 0x30 <= data[i] <= 0x37:
                    digits += bytes([data[i]])
                    i += 1
                out.append(int(digits, 8) & 0xFF)
            elif e in (0x0D, 0x0A):
                i += 1
                if e == 0x0D and i < n and data[i] == 0x0A:
                    i += 1
            else:
                out.append(e)
                i += 1
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return bytes(out), i + 1
        out.append(c)
        i += 1
    return bytes(out), i


_DELIM = b"()<>[]{}/%"


def _tokens(stream: bytes):
    """Yields ('str', bytes) | ('hex', bytes) | ('arr', [items]) | ('num', float) | ('name', str) | ('op', str)."""
    i, n = 0, len(stream)
    stack: list[list] = []

    def emit(tok):
        if stack:
            stack[-1].append(tok)
            return None
        return tok

    while i < n:
        c = stream[i]
        if c in b" \t\r\n\x0c\x00":
            i += 1
            continue
        if c == 0x25:  # comment
            j = stream.find(b"\n", i)
            i = n if j < 0 else j + 1
            continue
        tok = None
        if c == 0x28:
            s, i = _literal(stream, i + 1)
            tok = ("str", s)
        elif c == 0x3C and stream[i + 1:i + 2] != b"<":
            j = stream.find(b">", i)
            j = n if j < 0 else j
            h = re.sub(rb"\s", b"", stream[i + 1:j])
            if len(h) % 2:
                h += b"0"
            try:
                tok = ("hex", bytes.fromhex(h.decode("ascii")))
            except ValueError:
                tok = ("hex", b"")
            i = j + 1
        elif c == 0x5B:
            stack.append([])
            i += 1
            continue
        elif c == 0x5D:
            items = stack.pop() if stack else []
            tok = ("arr", items)
            i += 1
        elif c == 0x2F:
            j = i + 1
            while j < n and stream[j] not in b" \t\r\n\x0c" and stream[j] not in _DELIM:
                j += 1
            tok = ("name", stream[i + 1:j].decode("latin-1"))
            i = j
        elif c in b"<>{}":
            i += 2 if stream[i:i + 2] in (b"<<", b">>") else 1
            continue
        else:
            j = i
            while j < n and stream[j] not in b" \t\r\n\x0c" and stream[j] not in _DELIM:
                j += 1
            word = stream[i:j]
            i = j if j > i else i + 1
            try:
                tok = ("num", float(word))
            except ValueError:
                tok = ("op", word.decode("latin-1"))
        out = emit(tok)
        if out is not None:
            yield out


def _fonts(page: bytes, objs: dict) -> dict[str, tuple[dict | None, bool]]:
    """{font resource name: (ToUnicode map or None, two-byte codes)} for a page."""
    res = page
    m = re.search(rb"/Resources\s+(\d+)\s+\d+\s+R", page)
    if m:
        res = objs.get(int(m.group(1)), b"")
    fm = re.search(rb"/Font\s*<<(.*?)>>", res, re.S)
    if not fm:
        fm2 = re.search(rb"/Font\s+(\d+)\s+\d+\s+R", res)
        fdict = objs.get(int(fm2.group(1)), b"") if fm2 else b""
    else:
        fdict = fm.group(1)
    out = {}
    for name, num in re.findall(rb"/([^\s/<>\[\]()]+)\s+(\d+)\s+\d+\s+R", fdict):
        body = objs.get(int(num), b"")
        two_byte = b"/Type0" in body or b"Identity-H" in body
        tu = re.search(rb"/ToUnicode\s+(\d+)\s+\d+\s+R", body)
        cmap = None
        if tu:
            stream = _stream_of(objs.get(int(tu.group(1)), b""), objs)
            if stream:
                cmap = _cmap(stream)
        out[name.decode("latin-1")] = (cmap, two_byte)
    return out


def _decode(raw: bytes, font) -> str:
    cmap, two = font if font else (None, False)
    if two:
        codes = [int.from_bytes(raw[k:k + 2], "big") for k in range(0, len(raw) - 1, 2)]
    else:
        codes = list(raw)
    if cmap:
        return "".join(cmap.get(c, "") for c in codes)
    return "".join(chr(c) for c in codes if 32 <= c < 127 or c in (9,))


def _page_lines(stream: bytes, fonts: dict) -> list[str]:
    lines: list[str] = []
    current: list[str] = []
    font = None
    args: list = []
    y = None

    def flush():
        text = "".join(current).strip()
        if text:
            lines.append(" ".join(text.split()))
        current.clear()

    for tok in _tokens(stream):
        kind, val = tok
        if kind != "op":
            args.append(tok)
            continue
        op = val
        if op == "BT":
            flush()
            y = None
        elif op == "ET":
            flush()
        elif op == "Tf" and len(args) >= 2 and args[-2][0] == "name":
            font = fonts.get(args[-2][1])
        elif op in ("Td", "TD") and len(args) >= 2 and args[-1][0] == "num":
            if abs(args[-1][1]) > 0.5:
                flush()
        elif op == "Tm" and len(args) >= 6 and args[-1][0] == "num":
            new_y = args[-1][1]
            if y is not None and abs(new_y - y) > 0.5:
                flush()
            y = new_y
        elif op == "T*":
            flush()
        elif op in ("Tj", "'", '"'):
            if op != "Tj":
                flush()
            for a in reversed(args):
                if a[0] in ("str", "hex"):
                    current.append(_decode(a[1], font))
                    break
        elif op == "TJ":
            for a in args:
                if a[0] == "arr":
                    for item in a[1]:
                        if item[0] in ("str", "hex"):
                            current.append(_decode(item[1], font))
                        elif item[0] == "num" and item[1] < -200:
                            current.append(" ")
        args = []
    flush()
    return lines


def pdf_lines(data: bytes) -> list[str]:
    """The text lines of a PDF, page by page. Empty for anything that isn't a readable PDF."""
    if not data or not data.startswith(b"%PDF-"):
        return []
    try:
        objs = _objects(data)
        pages = [(num, body) for num, body in objs.items()
                 if re.search(rb"/Type\s*/Page\b(?!s)", body)]
        pages.sort()
        lines: list[str] = []
        for _num, body in pages:
            fonts = _fonts(body, objs)
            refs = []
            cm = re.search(rb"/Contents\s*\[([^\]]*)\]", body)
            if cm:
                refs = [int(r) for r in re.findall(rb"(\d+)\s+\d+\s+R", cm.group(1))]
            else:
                cm = re.search(rb"/Contents\s+(\d+)\s+\d+\s+R", body)
                refs = [int(cm.group(1))] if cm else []
            for ref in refs:
                stream = _stream_of(objs.get(ref, b""), objs)
                if stream:
                    lines.extend(_page_lines(stream, fonts))
        return lines
    except (ValueError, IndexError, RecursionError):
        log.warning("scan_reports: couldn't read a PDF", exc_info=True)
        return []


# ---------------------------------------------------------------------------------------------------
# Reading a report's lines.
# ---------------------------------------------------------------------------------------------------

STATES = {
    "permanent", "intermittent", "active/static", "passive/sporadic", "active", "passive", "static",
    "sporadic", "current", "history", "historic", "pending", "stored", "confirmed", "present", "past",
    "permanent/active", "temporary", "not present", "active/current", "inactive",
}
_CODE_LINE = re.compile(r"^(\d{1,3})\s*[.)]\s*([A-Z0-9]{4,8}(?:-[0-9A-Z]{2,3})?)\b\s*(.*)$")
_BARE_CODE = re.compile(r"^(?=[A-Z0-9-]*\d)[PBCU0-9][A-Z0-9]{3,7}(?:-[0-9A-Z]{2,3})?$")
_DTC_HEAD = re.compile(r"^DTC\s*\((\d+)\)$", re.I)
_STOP = re.compile(r"^(disclaimer|the following systems|system fault code|technician|【|page \d)", re.I)


def _field(lines: list[str], name: str) -> str:
    pat = re.compile(rf"^{name}\s*[:：]\s*(.*)$", re.I)
    for line in lines[:60]:
        m = pat.match(line)
        if m:
            return m.group(1).strip()
    return ""


def _is_state(line: str) -> bool:
    return line.strip().casefold() in STATES


def _tested_at(text: str):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
    return None


def parse_lines(lines: list[str]) -> dict:
    """What a LAUNCH report says: VIN, vehicle, odometer, test time, pre or post, codes and OK systems."""
    joined = "\n".join(lines)
    vin = _field(lines, "VIN").upper().replace(" ", "")
    if not VIN_RE.fullmatch(vin or ""):
        m = VIN_RE.search(joined.upper())
        vin = m.group(1) if m else ""
    kind = None
    for line in lines[:80]:
        low = line.casefold().strip("【】[] ")
        if low in ("pre-repair", "pre repair", "pre-scan", "pre scan"):
            kind = "pre"
            break
        if low in ("post-repair", "post repair", "post-scan", "post scan"):
            kind = "post"
            break
    odo = re.sub(r"[^\d]", "", _field(lines, "Odometer").split(" ")[0] if _field(lines, "Odometer") else "")
    year = _field(lines, "Year")
    codes: list[dict] = []
    ok: list[str] = []
    mode = None
    system = ""
    prev = ""
    current = None
    table_wait = 0
    report_type = "codes"
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        low = line.casefold()
        if low.startswith("the following systems") and ("abnormal" in low or "fault" in low):
            mode, current, report_type = "abnormal", None, "all-system"
        elif low.startswith("the following systems") and ("ok" in low or "normal" in low):
            mode, current = "ok", None
        elif low.startswith("disclaimer"):
            mode, current = None, None
        elif low == "dtc" and i + 2 < len(lines) and lines[i + 1].strip().casefold() == "description":
            mode, current = "table", None
            i += 2
            if i + 1 < len(lines) and lines[i + 1].strip().casefold() == "state":
                i += 1
            i += 1
            continue
        elif mode == "abnormal":
            head = _DTC_HEAD.match(line)
            cl = _CODE_LINE.match(line)
            if head:
                system, current = prev, None
            elif cl:
                current = {"system": system, "code": cl.group(2), "text": cl.group(3).strip(), "state": ""}
                codes.append(current)
            elif current is not None and _is_state(line):
                current["state"] = line
                current = None
            elif current is not None and not current["state"] and not _STOP.match(line):
                nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
                if not _DTC_HEAD.match(nxt):
                    current["text"] = f"{current['text']} {line}".strip()
        elif mode == "ok":
            m = re.match(r"^\d{1,3}\s*[.)]\s*(.+)$", line)
            if m:
                ok.append(m.group(1).strip())
        elif mode == "table":
            if _BARE_CODE.match(line) and not _is_state(line):
                current = {"system": system, "code": line, "text": "", "state": ""}
                codes.append(current)
            elif current is not None and _is_state(line):
                current["state"] = line
                current = None
            elif current is not None and not current["state"]:
                current["text"] = f"{current['text']} {line}".strip()
        prev = line
        i += 1
    for c in codes:
        c["text"] = " ".join(c["text"].split())[:300]
        c["system"] = " ".join((c["system"] or "").split())[:120]
    tested = _tested_at(_field(lines, "Test Time"))
    return {"vin": vin if VIN_RE.fullmatch(vin or "") else "", "make": _field(lines, "Make")[:64],
            "model": _field(lines, "Model")[:128], "year": int(year[:4]) if year[:4].isdigit() else None,  # LAUNCH can write "2015.07"
            "odometer": int(odo) if odo.isdigit() and len(odo) < 8 else None, "tested_at": tested, "kind": kind,
            "codes": codes, "ok_systems": ok[:80], "report_type": report_type,
            "readable": bool(lines) and any("diagnostic report" in ln.casefold() for ln in lines[:20])}


def parse_pdf(data: bytes) -> dict:
    return parse_lines(pdf_lines(data))


_SUBJECT = re.compile(r"^(?P<make>[A-Za-z][A-Za-z0-9 -]*?)_(?P<vin>[A-HJ-NPR-Z0-9]{17})_(?P<type>[A-Za-z]+)_(?P<ts>\d{14})", re.I)


def parse_subject(subject: str) -> dict:
    """MAKE_VIN_TYPE_YYYYMMDDHHMMSS.pdf -> {make, vin, type, tested_at}."""
    m = _SUBJECT.match((subject or "").strip())
    if not m:
        v = VIN_RE.search((subject or "").upper())
        return {"vin": v.group(1) if v else "", "make": "", "type": "", "tested_at": None}
    try:
        ts = datetime.strptime(m.group("ts"), "%Y%m%d%H%M%S")
    except ValueError:
        ts = None
    return {"vin": m.group("vin").upper(), "make": m.group("make").strip(), "type": m.group("type"), "tested_at": ts}


_LINK = re.compile(r"https://[^\s\"'<>]+?\.pdf\b", re.I)


def report_link(text: str) -> str:
    """The scan tool's own PDF link in an email body, or ""."""
    for m in _LINK.finditer(text or ""):
        url = m.group(0)
        if _allowed_host(url):
            return url
    return ""


def _allowed_host(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in DOWNLOAD_HOSTS)


def from_scan_tool(address: str | None) -> bool:
    address = (address or "").strip().lower()
    return address in SENDERS or any(address.endswith("@" + d) or address.endswith("." + d) for d in SENDER_DOMAINS)


# ---------------------------------------------------------------------------------------------------
# Plain words for the customer.
# ---------------------------------------------------------------------------------------------------

_MODULES = [
    (("dme", "dde", "engine", "motor electronic", "ecm", "pcm", "powertrain"), "Engine"),
    (("transmission", "gearbox", "egs", "tcm", "shift"), "Transmission"),
    (("transfer case", "transfer box", "vtg", "lmv", "differential", "awd", "4wd", "all wheel", "all-wheel"), "Drivetrain"),
    (("abs", "dsc", "brake", "stability", "esp", "dynamic stability", "icm", "chassis"), "Brakes and stability control"),
    (("steering", "eps"), "Power steering"),
    (("airbag", "srs", "acsm", "restraint", "crash safety"), "Airbags"),
    (("climate", "heating", "air condition", "ihka", "hvac", "a/c"), "A/C and heat"),
    (("instrument", "kombi", "cluster"), "Dash gauges"),
    (("radio", "head unit", "headunit", "audio", "infotainment", "nbt", "cic", "multimedia", "navigation",
      "amp", "amplifier", "information electronics"), "Radio and screen"),
    (("park", "pdc", "camera", "kafas", "trsvc", "driver assist", "lane", "radar", "acc", "cruise",
      "distance regulation"), "Driver assist and parking"),
    (("frm", "footwell"), "Lights and doors"),
    (("light", "headlamp", "headlight"), "Lights"),
    (("tire", "tyre", "rdc", "tpms"), "Tire pressure"),
    (("seat",), "Seats"),
    (("door",), "Doors"),
    (("telematic", "tcb", "ecall", "emergency call", "atm", "combox"), "Emergency call"),
    (("gateway", "zgm", "network"), "Network"),
    (("fuel",), "Fuel system"),
    (("battery", "ibs", "power distribution", "energy"), "Battery and charging"),
    (("key", "cas", "immobil", "comfort access", "access"), "Keys and locks"),
    (("body", "fem", "bdc", "central", "jbe", "bcm", "comfort"), "Body electrics"),
]
_PHRASES = [
    (r"\bopen circuit\s*/\s*short circuit to (battery|b\+|plus|positive)(?!\w)", "open wire or wire shorted to power"),
    (r"\bshort circuit to ground\s*/\s*open circuit\b", "wire shorted to ground or open wire"),
    (r"\bshort circuit to ground\b", "wire shorted to ground"),
    (r"\bshort circuit to (battery|b\+|plus|positive)(?!\w)", "wire shorted to power"),
    (r"\bshort circuit\b", "short in the wiring"),
    (r"\bopen circuit\b|\bline break\b|\bopen load\b", "open wire or loose connection"),
    (r"\bsignal implausible\b|\bimplausible signal\b", "reading doesn't make sense"),
    (r"\bimplausible\s+([a-z]+)", lambda m: "invalid " + m.group(1).lower()),
    (r"\bimplausible\b", "reading doesn't make sense"),
    (r"\bover-?\s*/\s*under-?voltage\b", "voltage too high or too low"),
    (r"\b(supply )?voltage too low\b|\bundervoltage\b|\blow voltage\b", "voltage too low"),
    (r"\b(supply )?voltage too high\b|\bovervoltage\b", "voltage too high"),
    (r"\bno communication\b|\blost communication\b|\bcommunication fault\b|\bno message\b", "lost contact"),
    (r"\bwindscreen\b", "windshield"),
    (r"\bmalfunction\b", "problem"),
]
# Words a translation can leave Title Case in the middle of a sentence.
_SMALL_WORDS = re.compile(r"(?<=\S )(Or|And|To|In|At|Of|Due|For|With|By|On)(?= )")
_STATE_WORDS = {"permanent": "Happening now", "active/static": "Happening now", "active": "Happening now",
                "current": "Happening now", "present": "Happening now", "confirmed": "Happening now",
                "static": "Happening now", "permanent/active": "Happening now", "active/current": "Happening now"}


def _has(key: str, low: str) -> bool:
    # A short key (abs, cas, vtg) must be a whole word, so "case" isn't CAS; a longer one may start a word (light, lights).
    tail = r"(?![a-z0-9])" if len(key) <= 4 else ""
    return re.search(r"(?<![a-z0-9])" + re.escape(key) + tail, low) is not None


def plain_module(system: str) -> str:
    low = (system or "").casefold()
    for keys, word in _MODULES:
        if any(_has(k, low) for k in keys):
            return word
    text = (system or "").strip()
    m = re.search(r"\(([^)]{3,60})\)", text)
    return (m.group(1) if m else text)[:60] or "Vehicle computer"


def plain_text(text: str) -> str:
    out = " ".join((text or "").split())
    changed = False
    for pat, word in _PHRASES:
        out, n = re.subn(pat, word, out, flags=re.I)
        changed = changed or n > 0
    if changed:
        out = _SMALL_WORDS.sub(lambda m: m.group(1).lower(), out)
    out = out.strip(" .:-")
    return (out[:1].upper() + out[1:]) if out else "Code stored"


def plain_state(state: str) -> str:
    low = (state or "").strip().casefold()
    if not low:
        return ""
    return _STATE_WORDS.get(low, "Logged earlier")


def _norm(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def compare(pre: ScanReport | None, post: ScanReport | None) -> dict:
    """{code: Cleared | Still there} for the pre-scan codes, and the post-scan codes that are New."""
    pre_codes = {_norm(c["code"]) for c in (pre.code_list() if pre else [])}
    post_codes = {_norm(c["code"]) for c in (post.code_list() if post else [])}
    if not post:
        return {"pre": {}, "post": {}}
    return {"pre": {c: ("Still there" if c in post_codes else "Cleared") for c in pre_codes},
            "post": {c: ("Still there" if c in pre_codes else "New") for c in post_codes}}


def customer_rows(scan: ScanReport) -> list[dict]:
    rows, seen = [], set()
    for c in scan.code_list():
        row = {"code": c.get("code", ""), "module": plain_module(c.get("system", "")),
               "text": plain_text(c.get("text", "")), "state": plain_state(c.get("state", "")), "key": _norm(c.get("code", ""))}
        same = (row["key"], " ".join(str(c.get("system", "")).split()).casefold(), row["text"])  # LAUNCH can list one code twice for one module
        if same in seen:
            continue
        seen.add(same)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------------------------------
# Saving and filing.
# ---------------------------------------------------------------------------------------------------

def _apply_parsed(scan: ScanReport, parsed: dict, subject_info: dict | None = None) -> None:
    subject_info = subject_info or {}
    scan.vin = (parsed.get("vin") or subject_info.get("vin") or scan.vin or "")[:17] or None
    scan.make = (parsed.get("make") or subject_info.get("make") or scan.make or "")[:64] or None
    scan.model = (parsed.get("model") or scan.model or "")[:128] or None
    scan.year = parsed.get("year") or scan.year
    scan.odometer = parsed.get("odometer") or scan.odometer
    tested = parsed.get("tested_at") or subject_info.get("tested_at")
    if tested is not None:
        scan.tested_at = _shop_time(tested)
    scan.codes = json.dumps(parsed.get("codes") or [])
    scan.ok_systems = json.dumps(parsed.get("ok_systems") or [])
    scan.report_type = parsed.get("report_type") or ("all-system" if "allsystem" in (subject_info.get("type") or "").lower() else "codes")
    if parsed.get("kind"):
        scan.kind, scan.kind_from = parsed["kind"], "report"


def _shop_time(naive: datetime) -> datetime:
    """The scan tool prints local shop time (Phoenix, no DST)."""
    if naive.tzinfo:
        return naive
    return naive.replace(tzinfo=timezone(timedelta(hours=-7)))


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def same_report(db: Session, fp: str) -> ScanReport | None:
    return db.query(ScanReport).filter(ScanReport.fingerprint == fp).first()


def candidates(db: Session, vin: str) -> dict:
    """The jobs a VIN could belong to: {open: [...], closed: [...], here: [...]}"""
    from app import shop_board
    from app.models import RepairOrder, Vehicle
    from app.ro_status_policy import is_open
    vin = (vin or "").upper()
    if not vin:
        return {"open": [], "closed": [], "here": []}
    from sqlalchemy import func
    rows = (db.query(RepairOrder).join(Vehicle, Vehicle.id == RepairOrder.vehicle_id)
            .filter(func.upper(Vehicle.vin) == vin).order_by(RepairOrder.id.desc()).all())
    open_rows = [r for r in rows if is_open(r)]
    # Read on this session only: lot_marks() falls back to the settings cache, which opens its own session,
    # and a rollback here would throw away the scan being filed.
    from app import business_settings
    try:
        saved = db.get(business_settings.BusinessSetting, shop_board.LOT_KEY)
    except SQLAlchemyError:
        log.warning("scan_reports: couldn't read which cars are here", exc_info=True)
        saved = None
    marks = shop_board.lot_marks(db) if saved is not None else {"here": {}, "away": set()}
    here = [r for r in open_rows if shop_board.car_here(r, marks)]
    return {"open": open_rows, "closed": [r for r in rows if not is_open(r)], "here": here}


def _no_vin_jobs(db: Session, scan: ScanReport, limit: int = 2) -> list:
    """Open jobs whose vehicle has no VIN yet, the same make first, newest first."""
    from app.models import RepairOrder, Vehicle
    from app.ro_status_policy import CLOSED_STATUSES
    rows = (db.query(RepairOrder).join(Vehicle, Vehicle.id == RepairOrder.vehicle_id)
            .filter(RepairOrder.status.notin_(CLOSED_STATUSES), (Vehicle.vin.is_(None)) | (Vehicle.vin == ""))
            .order_by(RepairOrder.id.desc()).limit(40).all())
    make = (scan.make or "").casefold()
    rows.sort(key=lambda r: (0 if make and (r.vehicle.make or "").casefold() == make else 1, -r.id))
    return rows[:limit]


def first_name(customer) -> str:
    """The name a button can show: a fleet's name, else the first name; nothing for "Unknown"."""
    if customer is None:
        return ""
    name = ((customer.fleet_name if customer.customer_type == "fleet" else "") or customer.first_name or "").strip()
    return "" if name.casefold() in ("unknown", "none", "customer") else name.split(" ")[0]


def _job_label(ro) -> str:
    first = first_name(ro.customer)
    vehicle = " ".join(str(p) for p in (ro.vehicle.make, ro.vehicle.model) if p) if ro.vehicle else ""
    label = f"Job {ro.id} · {first} · {vehicle}".strip(" ·")
    return label[:40]


def kind_for(db: Session, ro_id: int, scan: ScanReport) -> tuple[str, str]:
    if scan.kind_from == "report" and scan.kind in ("pre", "post"):
        return scan.kind, "report"
    earlier = (db.query(ScanReport.id).filter(ScanReport.repair_order_id == ro_id, ScanReport.status == "filed",
                                               ScanReport.id != (scan.id or 0)).first())
    return ("post" if earlier else "pre"), "order"


def file_to(db: Session, scan: ScanReport, ro, actor: str, save_vin: bool = False) -> ScanReport:
    """Puts a scan on a job. Optionally saves the scan's VIN on that job's vehicle when it had none."""
    scan.repair_order_id = ro.id
    scan.status = "filed"
    scan.filed_by = actor[:64]
    scan.filed_at = utc_now()
    if scan.kind_from != "staff":
        scan.kind, scan.kind_from = kind_for(db, ro.id, scan)
    if save_vin and scan.vin and ro.vehicle is not None and not (ro.vehicle.vin or "").strip():
        ro.vehicle.vin = scan.vin
    if scan.odometer and not ro.mileage_in:
        ro.mileage_in = scan.odometer
    db.flush()
    return scan


def match(db: Session, scan: ScanReport, actor: str = "scan_tool") -> str:
    """Files a read scan by VIN, or asks once. Returns filed, asked or kept."""
    found = candidates(db, scan.vin or "")
    pick = None
    if len(found["open"]) == 1:
        pick = found["open"][0]
    elif len(found["open"]) > 1 and len(found["here"]) == 1:
        pick = found["here"][0]
    if pick is not None:
        file_to(db, scan, pick, actor)
        _withdraw(db, scan, actor, "It went to a job by its VIN.")
        return "filed"
    ask(db, scan, found, actor)
    return "asked"


def _question_text(scan: ScanReport, found: dict) -> str:
    vehicle = scan.vehicle_words
    when = _when(scan.tested_at)
    n = len(scan.code_list())
    what = f"{'Post' if scan.kind == 'post' else 'Pre' if scan.kind == 'pre' else 'A'}-scan" if scan.kind else "A scan"
    head = f"Which job is this scan for? {what} from the scan tool, {vehicle}, {when}, {n} code{'s' if n != 1 else ''}, VIN {scan.vin or 'not readable'}."
    if found["open"]:
        why = "Its VIN is on more than one open job and the car isn't marked here on just one."
    elif found["closed"]:
        why = "Its VIN is only on a closed job."
    else:
        why = "Its VIN isn't on any job yet. Picking a job saves the VIN on that vehicle."
    return f"{head} {why} You can also type a job number."


def _options(db: Session, scan: ScanReport, found: dict) -> tuple[list[str], dict]:
    options, actions = [], {}
    if found["open"]:
        for ro in found["open"][:3]:
            label = _job_label(ro)
            options.append(label)
            actions[label] = {"do": "file", "ro": ro.id}
    elif found["closed"]:
        ro = found["closed"][0]
        label = f"{NEW_JOB} for {first_name(ro.customer)}".strip().removesuffix(" for")[:40]
        options.append(label)
        actions[label] = {"do": "new_job", "from": ro.id}
        label = _job_label(ro)
        options.append(label)
        actions[label] = {"do": "file", "ro": ro.id}
    else:
        for ro in _no_vin_jobs(db, scan):
            label = _job_label(ro)
            options.append(label)
            actions[label] = {"do": "file", "ro": ro.id, "save_vin": True}
    options.append(KEEP_OUT)
    actions[KEEP_OUT] = {"do": "keep_out"}
    return options[:4], actions


def ask(db: Session, scan: ScanReport, found: dict, actor: str) -> None:
    from app import owner_questions
    options, actions = _options(db, scan, found)
    scan.status = "needs_job"
    db.flush()
    task, _ = owner_questions.ask(db, actor, _question_text(scan, found), about="Scan report",
                                  options=options, task_key=f"{QUESTION_PREFIX}{scan.id}")
    data = owner_questions.info(task)
    data["scan_actions"] = actions
    data["link"] = f"/scans/{scan.id}"
    owner_questions._save(task, data)
    scan.question_id = task.id
    db.flush()


def _withdraw(db: Session, scan: ScanReport, actor: str, reason: str) -> None:
    if not scan.question_id:
        return
    from app import owner_questions
    task = owner_questions.find(db, question_id=scan.question_id)
    if task is not None and task.status == owner_questions.WAITING:
        owner_questions.withdraw(db, task, actor, reason)


def _job_number(reply: str) -> int | None:
    m = re.search(r"(?:job|ro|#)\s*#?\s*(\d{1,7})\b", reply or "", re.I) or re.fullmatch(r"\s*#?(\d{1,7})\s*", reply or "")
    return int(m.group(1)) if m else None


def apply_answer(db: Session, task, actor: str) -> str | None:
    """Acts on the owner's answer to a scan question. Returns what was done, or None when it isn't one."""
    from app import owner_questions
    from app.models import RepairOrder
    key = task.project_key or ""
    if not key.startswith(QUESTION_PREFIX) or not ready(db):
        return None
    try:
        scan = db.get(ScanReport, int(key[len(QUESTION_PREFIX):]))
    except ValueError:
        return None
    if scan is None:
        return None
    data = owner_questions.info(task)
    reply = (data.get("answer") or "").strip()
    action = (data.get("scan_actions") or {}).get(reply)
    if action is None:
        low = reply.casefold()
        number = _job_number(reply)
        if number is not None:
            action = {"do": "file", "ro": number, "save_vin": True}
        elif "new job" in low or low.startswith("start"):
            closed = candidates(db, scan.vin or "")["closed"]
            action = {"do": "new_job", "from": closed[0].id} if closed else None
        elif any(w in low for w in ("not a customer", "keep", "email only", "ignore", "skip")):
            action = {"do": "keep_out"}
    if action is None:
        return None  # left answered for Claude to read
    done = None
    if action["do"] == "file":
        ro = db.get(RepairOrder, int(action["ro"]))
        if ro is None:
            return None
        file_to(db, scan, ro, actor, save_vin=bool(action.get("save_vin")))
        done = f"filed on job {ro.id}"
    elif action["do"] == "new_job":
        old = db.get(RepairOrder, int(action["from"]))
        if old is None:
            return None
        ro = new_job_from(db, scan, old)
        file_to(db, scan, ro, actor)
        done = f"new job {ro.id}"
    elif action["do"] == "keep_out":
        scan.status = "kept_out"
        scan.filed_by, scan.filed_at = actor[:64], utc_now()
        done = "kept in Email only"
    db.flush()
    owner_questions.pick_up(db, task, "scan_reports")
    return done


def new_job_from(db: Session, scan: ScanReport, old):
    import secrets
    from app.models import RepairOrder
    ro = RepairOrder(customer_id=old.customer_id, vehicle_id=old.vehicle_id, status="intake",
                     concern=f"Scan report came in from the scan tool ({_when(scan.tested_at)}).",
                     mileage_in=scan.odometer, public_token=secrets.token_urlsafe(32))
    db.add(ro)
    db.flush()
    return ro


def on_answer(db: Session, task, actor: str) -> None:
    """Called after any question is answered. Never lets a failure here undo the answer."""
    if not (getattr(task, "project_key", "") or "").startswith(QUESTION_PREFIX):
        return
    try:
        apply_answer(db, task, actor)
        db.commit()
    except (SQLAlchemyError, ValueError, KeyError):
        db.rollback()
        log.warning("scan_reports: couldn't act on answer %s", getattr(task, "id", None), exc_info=True)


def _when(value) -> str:
    value = _aware(value)
    if value is None:
        return "time unknown"
    local = value.astimezone(timezone(timedelta(hours=-7)))
    return local.strftime("%b %-d, %-I:%M %p")


def when(value) -> str:
    return _when(value)


# ---------------------------------------------------------------------------------------------------
# Email intake.
# ---------------------------------------------------------------------------------------------------

def note_mail(db: Session, msg, source: str = "email") -> ScanReport | None:
    """Saves a scan tool email as a waiting report. Cheap: nothing is downloaded here."""
    if msg is None or getattr(msg, "outgoing", False) or not from_scan_tool(msg.from_address):
        return None
    if not ready(db):
        return None
    try:
        with db.begin_nested():
            existing = db.query(ScanReport).filter(ScanReport.mail_message_id == msg.id).first()
            if existing is not None:
                return existing
            info = parse_subject(msg.subject or "")
            url = report_link(msg.body_text or "") or report_link(msg.body_html or "")
            scan = ScanReport(status="waiting", source=source, mail_message_id=msg.id, source_url=url or None,
                              subject=(msg.subject or "")[:255], vin=info["vin"] or None, make=(info["make"] or None),
                              tested_at=_shop_time(info["tested_at"]) if info["tested_at"] else _aware(msg.sent_at),
                              report_type="all-system" if "allsystem" in (info["type"] or "").lower() else "codes",
                              next_try_at=utc_now())
            db.add(scan)
            db.flush()
            return scan
    except SQLAlchemyError:
        log.warning("scan_reports: couldn't note email %s", getattr(msg, "gmail_message_id", None), exc_info=True)
        return None


def _download(url: str, fetch=None) -> bytes:
    if not _allowed_host(url):
        raise ValueError("That link isn't the scan tool's own site.")
    if fetch is not None:
        return fetch(url)
    import httpx
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        resp = client.get(url)
        hops = 0
        while resp.is_redirect and hops < 3:
            nxt = resp.headers.get("location", "")
            if not _allowed_host(nxt):
                raise ValueError("The scan tool's link sent us somewhere else.")
            resp = client.get(nxt)
            hops += 1
        resp.raise_for_status()
        data = resp.content
    if len(data) > MAX_BYTES:
        raise ValueError("The report file is too big.")
    return data


def _mail_attachment_pdf(db: Session, scan: ScanReport) -> bytes | None:
    """A PDF attached to the scan email itself (if a future scan tool sends one)."""
    from app.mail_model import MailAttachment, MailMessage, MailThread
    if not scan.mail_message_id:
        return None
    att = (db.query(MailAttachment).filter(MailAttachment.message_id == scan.mail_message_id,
                                           MailAttachment.mime_type == "application/pdf").first())
    if att is None:
        return None
    from app import mail_gmail
    from app.mail_model import MailAccount
    msg = db.get(MailMessage, scan.mail_message_id)
    thread = db.get(MailThread, msg.thread_id) if msg else None
    acct = db.get(MailAccount, thread.account_id) if thread else None
    if acct is None:
        return None
    return mail_gmail.client_for(acct).get_attachment(msg.gmail_message_id, att.gmail_attachment_id)


def read_file(db: Session, scan: ScanReport, data: bytes, filename: str, content_type: str) -> str:
    """Stores the report file on a scan and reads it. Returns "duplicate" if the same file is already here."""
    fp = fingerprint(data)
    other = same_report(db, fp)
    if other is not None and other.id != scan.id:
        return "duplicate"
    scan.fingerprint = fp
    scan.data = data
    scan.size = len(data)
    scan.filename = (filename or "scan-report.pdf")[:200]
    scan.content_type = content_type
    if content_type == "application/pdf":
        parsed = parse_pdf(data)
        _apply_parsed(scan, parsed, parse_subject(scan.subject or ""))
    db.flush()
    return "read"


def process(db: Session, scan: ScanReport, fetch=None) -> str:
    """Downloads and files one waiting scan. Returns filed, asked, duplicate, retry or failed."""
    scan.tries = (scan.tries or 0) + 1
    try:
        data = _mail_attachment_pdf(db, scan)
        if data is None:
            if not scan.source_url:
                raise ValueError("The email has no report link.")
            data = _download(scan.source_url, fetch)
    except Exception as exc:  # network, HTTP or Gmail errors: try again later
        scan.last_error = str(exc)[:255]
        if scan.tries >= MAX_TRIES:
            scan.status = "failed"
            return "failed"
        scan.next_try_at = utc_now() + RETRY_AFTER * scan.tries
        return "retry"
    if not data.startswith(b"%PDF-"):
        scan.last_error = "The link didn't give a PDF."
        scan.next_try_at = utc_now() + RETRY_AFTER * scan.tries
        if scan.tries >= MAX_TRIES:
            scan.status = "failed"
            return "failed"
        return "retry"
    name = (scan.subject or "scan-report.pdf").strip()
    name = name if name.lower().endswith(".pdf") else f"{name}.pdf"
    if read_file(db, scan, data, name, "application/pdf") == "duplicate":
        scan.status = "kept_out"
        scan.last_error = "Same report as one already here."
        return "duplicate"
    scan.last_error = None
    return match(db, scan)


def process_waiting(db: Session, fetch=None, limit: int = 10) -> dict:
    """After each mailbox check: read waiting scans, and file any asked-about scan whose VIN is now on
    exactly one open job (VIN sync). Commits nothing; the caller commits."""
    counts = {"filed": 0, "asked": 0, "duplicate": 0, "retry": 0, "failed": 0, "synced": 0}
    if not ready(db):
        return counts
    now = utc_now()
    rows = (db.query(ScanReport).filter(ScanReport.status == "waiting")
            .order_by(ScanReport.id.asc()).limit(limit).all())
    for scan in rows:
        if scan.next_try_at and _aware(scan.next_try_at) > now:
            continue
        try:
            outcome = process(db, scan, fetch)  # asking a question commits, so no savepoint here
            db.flush()
        except SQLAlchemyError:
            db.rollback()
            log.warning("scan_reports: couldn't file scan %s", scan.id, exc_info=True)
            continue
        except Exception as exc:  # a report it can't read stops only itself, never the import or the mail check
            log.warning("scan_reports: couldn't read scan %s", scan.id, exc_info=True)
            scan.status, scan.last_error = "failed", f"Couldn't read the report: {exc.__class__.__name__}"[:255]
            db.flush()
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
    for scan in db.query(ScanReport).filter(ScanReport.status == "needs_job", ScanReport.vin.isnot(None)).limit(50).all():
        found = candidates(db, scan.vin)
        pick = found["open"][0] if len(found["open"]) == 1 else (found["here"][0] if len(found["here"]) == 1 else None)
        if pick is not None:
            file_to(db, scan, pick, "vin_sync")
            _withdraw(db, scan, "scan_reports", "Its VIN is now on a job, so it went there.")
            counts["synced"] += 1
    db.flush()
    return counts


def import_mail(db: Session, days: int = IMPORT_DAYS, client=None, fetch=None) -> dict:
    """History import: scan tool emails already in the inbox from the last `days` days, plus older ones
    Gmail has that the inbox doesn't. Safe to run again: a report already here is skipped."""
    from app import mail_sync
    from app.mail_model import MailMessage
    counts = {"emails": 0, "new": 0, "already": 0}
    if not ready(db):
        return counts
    fresh: set[int] = set()  # emails this import fetched from Gmail (noted as they were stored)
    acct = mail_sync.account(db)
    if client is None and acct is not None and acct.status != "disconnected":
        try:
            from app import mail_gmail
            client = mail_gmail.client_for(acct)
        except Exception:  # noqa: BLE001 - mail not set up: use what's already stored
            client = None
    if client is not None and acct is not None:
        query = " OR ".join(f"from:{s}" for s in SENDERS)
        try:
            for mid in client.list_ids(f"({query}) newer_than:{days}d", 200):
                if db.query(MailMessage.id).filter_by(gmail_message_id=mid).first():
                    continue
                stored = mail_sync.store_message(db, acct, client.get_message(mid), alert=False)
                if stored is not None:
                    fresh.add(stored.id)
        except Exception:  # noqa: BLE001 - Gmail errors: carry on with what's stored
            log.warning("scan_reports: import couldn't list Gmail", exc_info=True)
    since = utc_now() - timedelta(days=days)
    rows = (db.query(MailMessage).filter(MailMessage.outgoing.is_(False), MailMessage.sent_at >= since.replace(tzinfo=None))
            .order_by(MailMessage.sent_at.asc()).all())
    for msg in rows:
        if not from_scan_tool(msg.from_address):
            continue
        counts["emails"] += 1
        before = db.query(ScanReport).filter(ScanReport.mail_message_id == msg.id).first()
        if before is not None and msg.id in fresh:
            before.source = "import"
            counts["new"] += 1
            continue
        if before is not None:
            counts["already"] += 1
            continue
        if note_mail(db, msg, source="import"):
            counts["new"] += 1
    db.flush()
    counts.update(process_waiting(db, fetch=fetch, limit=200))
    return counts


# ---------------------------------------------------------------------------------------------------
# What pages show.
# ---------------------------------------------------------------------------------------------------

def for_job(db: Session, ro_id: int) -> list[ScanReport]:
    if not ready(db):
        return []
    try:
        return (db.query(ScanReport).filter(ScanReport.repair_order_id == ro_id, ScanReport.status == "filed")
                .order_by(ScanReport.tested_at.asc().nullslast(), ScanReport.id.asc()).all())
    except SQLAlchemyError:
        db.rollback()
        return []


def pair(scans: list[ScanReport]) -> dict:
    """The latest pre-scan and latest post-scan, and the rest as earlier scans."""
    pre = [s for s in scans if s.kind != "post"]
    post = [s for s in scans if s.kind == "post"]
    show_pre = pre[-1] if pre else None
    show_post = post[-1] if post else None
    rest = [s for s in scans if s is not show_pre and s is not show_post]
    return {"pre": show_pre, "post": show_post, "earlier": rest, "compare": compare(show_pre, show_post)}


def card(db: Session, ro, role: str | None) -> dict | None:
    if role not in STAFF or not ready(db):
        return None
    scans = for_job(db, ro.id)
    out = pair(scans)
    out["on"] = True
    out["all"] = scans
    out["can_edit"] = role in STAFF
    out["can_manage"] = role in OFFICE
    return out


def customer_view(db: Session, ro) -> dict | None:
    """What the customer link shows: shown scans only, codes in plain words, before and after."""
    if not ready(db):
        return None
    scans = [s for s in for_job(db, ro.id) if not s.hidden]
    if not scans:
        return None
    p = pair(scans)
    return {"pre": p["pre"], "post": p["post"], "compare": p["compare"],
            "pre_rows": customer_rows(p["pre"]) if p["pre"] else [],
            "post_rows": customer_rows(p["post"]) if p["post"] else [],
            "pre_ok": len(p["pre"].ok_list()) if p["pre"] else 0,
            "post_ok": len(p["post"].ok_list()) if p["post"] else 0,
            "work_done": (ro.status or "") in ("complete", "delivered")}


def needing_job(db: Session) -> list[ScanReport]:
    if not ready(db):
        return []
    return db.query(ScanReport).filter(ScanReport.status == "needs_job").order_by(ScanReport.id.desc()).all()


def for_mail_message(db: Session, message_ids: list[int]) -> dict[int, ScanReport]:
    if not ready(db) or not message_ids:
        return {}
    try:
        rows = db.query(ScanReport).filter(ScanReport.mail_message_id.in_(message_ids)).all()
    except SQLAlchemyError:
        db.rollback()
        return {}
    return {r.mail_message_id: r for r in rows}
