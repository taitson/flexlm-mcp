"""
Run `lmutil lmstat` and hand the text to the parser.

Only two things live here: finding `lmutil`, and running it with a timeout. Everything
that interprets the output is in `parser.py` / `analysis.py`, so it can be tested without
a license server.

Configuration (environment):
    LMUTIL_PATH            full path to lmutil / lmutil.exe. If unset, `lmutil` on PATH.
    FLEXLM_DEFAULT_SERVER  default `port@host` used when a tool call does not specify one.
    FLEXLM_TIMEOUT_S       seconds before giving up on lmstat (default 60). Servers with
                           thousands of checkouts can take a while to answer `-a`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional

from .parser import LmstatReport, parse_lmstat

_RE_SERVER_SPEC = re.compile(r"^\d{2,5}@[A-Za-z0-9._-]+$")


class LmutilError(RuntimeError):
    """lmutil could not run. The message already says what to do."""


@dataclass
class RunResult:
    server: str
    command: list[str]
    raw: str
    report: LmstatReport


def find_lmutil() -> str:
    """
    Locate lmutil. Order: LMUTIL_PATH, PATH, then the usual Siemens NX install folder on
    Windows, because that is where most people who need this tool already have a copy.
    """
    explicit = os.environ.get("LMUTIL_PATH")
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise LmutilError(
            f"LMUTIL_PATH points to '{explicit}' but there is no file there. Fix the variable or unset "
            "it to search PATH."
        )
    on_path = shutil.which("lmutil") or shutil.which("lmutil.exe")
    if on_path:
        return on_path
    for candidate in (
        os.path.join(os.environ.get("UGII_BASE_DIR", ""), "UGFLEXLM", "lmutil.exe"),
        r"C:\Program Files\Siemens\PLMLicenseServer\lmutil.exe",
        r"C:\Program Files (x86)\Siemens\PLMLicenseServer\lmutil.exe",
    ):
        if candidate and os.path.isfile(candidate):
            return candidate
    raise LmutilError(
        "lmutil not found. Set LMUTIL_PATH to the executable (it ships with the vendor's license "
        "server tools — for Siemens, <NX install>\\UGFLEXLM\\lmutil.exe) or add it to PATH."
    )


def resolve_server(server: Optional[str]) -> str:
    spec = (server or os.environ.get("FLEXLM_DEFAULT_SERVER") or "").strip()
    if not spec:
        raise LmutilError(
            "No license server given. Pass server='port@host' (e.g. '28000@licsrv01') or set "
            "FLEXLM_DEFAULT_SERVER."
        )
    if not _RE_SERVER_SPEC.match(spec):
        raise LmutilError(
            f"'{spec}' is not a valid server spec. Expected 'port@host', e.g. '27000@licsrv01' or "
            "'28000@10.0.0.5'."
        )
    return spec


def run_lmstat(server: Optional[str] = None, feature: Optional[str] = None) -> RunResult:
    """Run `lmutil lmstat -c <server> -a` (or `-f <feature>`) and parse it."""
    spec = resolve_server(server)
    exe = find_lmutil()
    cmd = [exe, "lmstat", "-c", spec]
    cmd += ["-f", feature] if feature else ["-a"]
    timeout = float(os.environ.get("FLEXLM_TIMEOUT_S", "60"))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise LmutilError(
            f"lmstat did not answer within {timeout:.0f}s for {spec}. Either the server is unreachable "
            "(check DNS and firewall) or it has a very large checkout list — raise FLEXLM_TIMEOUT_S."
        )
    raw = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    report = parse_lmstat(raw)
    return RunResult(server=spec, command=cmd, raw=raw, report=report)
