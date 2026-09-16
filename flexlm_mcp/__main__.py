"""
Command-line front end, for people who want the findings without an MCP client.

    python -m flexlm_mcp status  27000@licsrv01
    python -m flexlm_mcp waste   27000@licsrv01
    python -m flexlm_mcp features 27000@licsrv01 --filter NX93100
    python -m flexlm_mcp parse   capture.txt
    python -m flexlm_mcp serve                      # start the MCP server (stdio)

`serve` is what the `flexlm-mcp` console script runs.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from . import analysis
from .parser import parse_lmstat
from .runner import LmutilError, run_lmstat


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _human_findings(findings) -> None:
    if not findings:
        print("No findings. Utilization is healthy and linger is short.")
        return
    for f in findings:
        print(f"[{f.severity.upper():6}] {f.kind}  {f.feature or ''}")
        print(f"         {f.summary}")
        print(f"         {f.detail}")
        print(f"         → {f.action}\n")


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; findings contain accented vendor text.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="flexlm-mcp", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="server summary")
    p.add_argument("server", nargs="?")

    p = sub.add_parser("features", help="features and utilization")
    p.add_argument("server", nargs="?")
    p.add_argument("--filter")
    p.add_argument("--in-use", action="store_true")

    p = sub.add_parser("waste", help="wasted-capacity findings")
    p.add_argument("server", nargs="?")
    p.add_argument("--json", action="store_true")
    p.add_argument("--linger-days", type=float, default=analysis.LONG_LINGER_DAYS)

    p = sub.add_parser("parse", help="analyze a saved lmstat capture")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")

    sub.add_parser("serve", help="run the MCP server over stdio")

    a = ap.parse_args(argv)

    if a.cmd == "serve":
        from .server import main as serve
        serve()
        return 0

    try:
        if a.cmd == "parse":
            with open(a.file, encoding="utf-8", errors="replace") as fh:
                report = parse_lmstat(fh.read())
            findings = analysis.all_findings(report)
            if a.json:
                _print({"summary": analysis.summarize(report), "findings": [asdict(x) for x in findings]})
            else:
                _print(analysis.summarize(report))
                print()
                _human_findings(findings)
            return 0

        report = run_lmstat(a.server).report

        if a.cmd == "status":
            _print(analysis.summarize(report))
        elif a.cmd == "features":
            feats = report.features
            if a.filter:
                feats = [f for f in feats if a.filter.lower() in f.name.lower()]
            if a.in_use:
                feats = [f for f in feats if f.in_use > 0]
            for f in sorted(feats, key=lambda f: (-f.utilization, f.name)):
                print(f"{f.utilization:6.0%}  {f.in_use:4}/{f.issued:<4}  {f.name}")
        elif a.cmd == "waste":
            findings = (
                analysis.server_health(report)
                + analysis.saturated_features(report)
                + analysis.long_linger(report, a.linger_days)
                + analysis.duplicate_seats(report)
                + analysis.idle_bundles(report)
            )
            if a.json:
                _print([asdict(x) for x in findings])
            else:
                _human_findings(findings)
        return 0
    except LmutilError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
