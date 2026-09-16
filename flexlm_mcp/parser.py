"""
Parser for FlexLM / FlexNet `lmstat -a` output.

`lmstat` is the only universal window into a FlexLM license server, and its output was
designed for humans in the 1990s: free text, indentation-driven, vendor-specific quirks.
This module turns it into plain data structures so an agent (or a script) can reason about
utilization, saturation and wasted seats without regular-expression archaeology every time.

Pure functions, no I/O: feed it the text, get structures back. Running `lmutil` lives in
`runner.py`; interpreting the numbers lives in `analysis.py`.

Tested against Siemens (`ugslmd`) output; the grammar is FlexNet's, so other vendors
(`adskflex`, `ansyslmd`, `ptc_d`, `MLM`) parse the same way. Where a vendor prints something
unusual, the parser keeps the raw line in `unparsed` instead of guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


# ─── data model ──────────────────────────────────────────────────────────────


@dataclass
class Checkout:
    """One seat in use: who, where, since when, and how long FlexLM will keep it reserved."""

    user: str
    host: str
    display: Optional[str]
    version: Optional[str]
    server: Optional[str]
    handle: Optional[int]
    start: Optional[str]
    """Start timestamp as printed (e.g. 'Wed 8/5 15:52'). lmstat omits the year."""
    linger_remaining_s: Optional[int] = None
    linger_total_s: Optional[int] = None
    borrowed: bool = False

    @property
    def linger_total_days(self) -> Optional[float]:
        return None if self.linger_total_s is None else round(self.linger_total_s / 86400, 1)

    @property
    def linger_remaining_days(self) -> Optional[float]:
        return None if self.linger_remaining_s is None else round(self.linger_remaining_s / 86400, 1)

    @property
    def held_for_s(self) -> Optional[int]:
        """Seconds since checkout, derived from linger (total − remaining). Independent of clocks."""
        if self.linger_total_s is None or self.linger_remaining_s is None:
            return None
        return self.linger_total_s - self.linger_remaining_s


@dataclass
class Feature:
    name: str
    issued: int
    in_use: int
    version: Optional[str] = None
    vendor: Optional[str] = None
    expiry: Optional[str] = None
    license_type: Optional[str] = None
    """'floating license', 'nodelocked license', ... as printed."""
    checkouts: list[Checkout] = field(default_factory=list)

    @property
    def utilization(self) -> float:
        return 0.0 if self.issued == 0 else round(self.in_use / self.issued, 4)

    @property
    def free(self) -> int:
        return max(self.issued - self.in_use, 0)


@dataclass
class VendorDaemon:
    name: str
    status: str
    version: Optional[str] = None


@dataclass
class LmstatReport:
    server_host: Optional[str]
    server_port: Optional[int]
    server_status: str
    """'UP', 'DOWN', or the raw error text lmstat printed."""
    license_files: list[str]
    lmgrd_version: Optional[str]
    daemons: list[VendorDaemon]
    features: list[Feature]
    generated_at: Optional[str]
    unparsed: list[str] = field(default_factory=list)

    def feature(self, name: str) -> Optional[Feature]:
        target = name.lower()
        return next((f for f in self.features if f.name.lower() == target), None)


# ─── regexes ─────────────────────────────────────────────────────────────────

_RE_STATUS_LINE = re.compile(r"Flexible License Manager status on (.+)$")
_RE_SERVER_STATUS = re.compile(r"License server status:\s*(\d+)@(\S+)")
_RE_LICENSE_FILE = re.compile(r"License file\(s\) on (\S+):\s*(.+?):?\s*$")
_RE_SERVER_UP = re.compile(r"^\s*(\S+):\s+license server (UP|DOWN)\b.*?(?:v([\d.]+))?\s*$")
_RE_DAEMON = re.compile(r"^\s*(\S+):\s+(UP|DOWN)\s*(?:v([\d.]+))?")
_RE_FEATURE = re.compile(
    r"^Users of (\S+):\s+\(Total of (\d+) licenses? issued;\s+Total of (\d+) licenses? in use\)"
)
_RE_FEATURE_NO_LICENSES = re.compile(r"^Users of (\S+):\s+\(Uncounted, node-locked\)")
_RE_FEATURE_DETAIL = re.compile(
    r'^\s*"(?P<name>[^"]+)"\s+v(?P<version>[\d.]+),\s+vendor:\s*(?P<vendor>\S+)'
    r"(?:,\s+expiry:\s*(?P<expiry>[^\n]+?))?\s*$"
)
_RE_LICENSE_TYPE = re.compile(r"^\s*(floating license|nodelocked license|uncounted nodelocked license)\s*$", re.I)
# user host display (version) (server/port handle), start <date>  [(linger: rem / total)]
_RE_CHECKOUT = re.compile(
    r"^\s*(?P<user>\S+)\s+(?P<host>\S+)\s+(?P<display>\S+)\s+"
    r"(?:\((?P<version>v[\d.]+)\)\s+)?"
    r"\((?P<server>[^/)]+)/(?P<port>\d+)\s+(?P<handle>\d+)\),\s+start\s+(?P<start>[A-Za-z]{3}\s+\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2})"
    r"(?P<rest>.*)$"
)
_RE_LINGER = re.compile(r"\(linger:\s*(\d+)\s*/\s*(\d+)\)")
_RE_BORROW = re.compile(r"\(linger:\s*\d+\s*/\s*\d+\)|borrowed", re.I)
_RE_ERROR = re.compile(
    r"(Cannot connect to license server system|lmgrd is not running|License server machine is down|Error getting status)",
    re.I,
)


# ─── parser ──────────────────────────────────────────────────────────────────


def parse_lmstat(text: str) -> LmstatReport:
    """Parse the full text of `lmutil lmstat -a` (or `-f feature`) into an LmstatReport."""
    lines = text.splitlines()

    server_host: Optional[str] = None
    server_port: Optional[int] = None
    server_status = "UNKNOWN"
    license_files: list[str] = []
    lmgrd_version: Optional[str] = None
    daemons: list[VendorDaemon] = []
    features: list[Feature] = []
    generated_at: Optional[str] = None
    unparsed: list[str] = []

    current: Optional[Feature] = None
    in_daemon_block = False

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            continue

        m = _RE_STATUS_LINE.search(line)
        if m:
            generated_at = m.group(1).strip()
            continue

        m = _RE_SERVER_STATUS.search(line)
        if m:
            server_port = int(m.group(1))
            server_host = m.group(2)
            continue

        m = _RE_LICENSE_FILE.search(line)
        if m:
            license_files.append(m.group(2).strip())
            continue

        if _RE_ERROR.search(line):
            server_status = line.strip()
            continue

        if line.strip().startswith("Vendor daemon status"):
            in_daemon_block = True
            continue

        if line.strip().startswith("Feature usage info"):
            in_daemon_block = False
            continue

        m = _RE_SERVER_UP.match(line)
        if m and "license server" in line:
            server_status = m.group(2)
            lmgrd_version = m.group(3)
            continue

        if in_daemon_block:
            m = _RE_DAEMON.match(line)
            if m:
                daemons.append(VendorDaemon(name=m.group(1), status=m.group(2), version=m.group(3)))
                continue

        m = _RE_FEATURE.match(line)
        if m:
            current = Feature(name=m.group(1), issued=int(m.group(2)), in_use=int(m.group(3)))
            features.append(current)
            continue

        m = _RE_FEATURE_NO_LICENSES.match(line)
        if m:
            current = Feature(name=m.group(1), issued=0, in_use=0, license_type="uncounted node-locked")
            features.append(current)
            continue

        if current is None:
            # Preamble lines we do not model (copyright, "[Detecting lmgrd processes...]").
            continue

        m = _RE_FEATURE_DETAIL.match(line)
        if m:
            current.version = m.group("version")
            current.vendor = m.group("vendor")
            current.expiry = (m.group("expiry") or "").strip() or None
            continue

        m = _RE_LICENSE_TYPE.match(line)
        if m:
            current.license_type = m.group(1).lower()
            continue

        m = _RE_CHECKOUT.match(line)
        if m:
            rest = m.group("rest") or ""
            linger = _RE_LINGER.search(rest)
            current.checkouts.append(
                Checkout(
                    user=m.group("user"),
                    host=m.group("host"),
                    display=m.group("display"),
                    version=m.group("version"),
                    server=f"{m.group('server')}/{m.group('port')}",
                    handle=int(m.group("handle")),
                    start=m.group("start"),
                    linger_remaining_s=int(linger.group(1)) if linger else None,
                    linger_total_s=int(linger.group(2)) if linger else None,
                    borrowed="borrow" in rest.lower(),
                )
            )
            continue

        # Vendor-specific sub-lines (e.g. "ACTIVATED LICENSE(S) ...", "Users of X: ... reservations")
        unparsed.append(line.strip())

    return LmstatReport(
        server_host=server_host,
        server_port=server_port,
        server_status=server_status,
        license_files=license_files,
        lmgrd_version=lmgrd_version,
        daemons=daemons,
        features=features,
        generated_at=generated_at,
        unparsed=unparsed,
    )


# ─── helpers shared with analysis ────────────────────────────────────────────


def normalize_host(host: str) -> str:
    """
    Collapse cosmetic hostname variants so the same machine counts once.

    Real-world example: `STAR-475-DELTA` and `STAR-0475-DELTA` were the same laptop holding two
    seats of a 13-seat bundle because someone renamed it with a leading zero. Upper-case, drop
    a trailing `.0` / domain suffix, and strip leading zeros from purely numeric segments.
    """
    h = host.upper().split(".")[0]
    parts = h.split("-")
    return "-".join(p.lstrip("0") or "0" if p.isdigit() else p for p in parts)


def parse_lmstat_timestamp(text: Optional[str]) -> Optional[datetime]:
    """`Mon 8/17/2026 11:29` → datetime. Returns None on anything else."""
    if not text:
        return None
    for fmt in ("%a %m/%d/%Y %H:%M", "%a %m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
    return None
