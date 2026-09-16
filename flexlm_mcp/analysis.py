"""
Turn a parsed lmstat report into findings a license manager can act on.

Everything here is arithmetic over the report — no I/O, no vendor knowledge beyond the
naming convention `BUNDLE_feature` that Siemens (and several others) use for bundled seats.

The findings are deliberately opinionated. Each one names the mechanism, the money-shaped
number, and what to do about it, because "utilization 100%" on a dashboard has never made
anyone reconfigure a license server.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Optional

from .parser import Checkout, Feature, LmstatReport, normalize_host


@dataclass
class Finding:
    kind: str
    """One of: saturated, long_linger, duplicate_seat, idle_bundle, expiring, server_down."""
    severity: str
    """'high' | 'medium' | 'low'"""
    feature: Optional[str]
    summary: str
    detail: str
    action: str
    data: dict = field(default_factory=dict)


# ─── thresholds ──────────────────────────────────────────────────────────────

SATURATION_RATIO = 0.90
"""Features at or above this share of issued seats are reported as saturated."""

LONG_LINGER_DAYS = 7.0
"""
Linger above this is treated as a configuration smell. FlexLM's linger keeps a seat reserved
after the application exits, so a user can reconnect without losing it. Minutes make sense;
days turn a floating pool into de-facto named licenses. We have measured sites at 100–120 days.
"""

IDLE_BUNDLE_RATIO = 0.50
"""A bundle with more than this share of seats free, while a sibling bundle is saturated, is a
re-allocation candidate rather than a purchase."""


# ─── bundles ─────────────────────────────────────────────────────────────────


def bundle_of(feature_name: str) -> Optional[str]:
    """`NX93100_ug_checkmate` → `NX93100`; `NX93100` → `NX93100`; `visview_pro` → None."""
    head = feature_name.split("_", 1)[0]
    # Bundle codes are letters+digits with at least one digit (NX93100, NX91110, ADSK2025...).
    if any(ch.isdigit() for ch in head) and head.isalnum() and head.upper() == head:
        return head
    return None


def bundles(report: LmstatReport) -> dict[str, list[Feature]]:
    out: dict[str, list[Feature]] = defaultdict(list)
    for f in report.features:
        b = bundle_of(f.name)
        if b:
            out[b].append(f)
    return dict(out)


def bundle_root(report: LmstatReport, bundle: str) -> Optional[Feature]:
    """The feature whose name IS the bundle code — the seat counter for the whole bundle."""
    return report.feature(bundle)


# ─── findings ────────────────────────────────────────────────────────────────


def saturated_features(report: LmstatReport, ratio: float = SATURATION_RATIO) -> list[Finding]:
    out: list[Finding] = []
    for f in report.features:
        if f.issued == 0 or f.utilization < ratio:
            continue
        sev = "high" if f.in_use >= f.issued else "medium"
        out.append(
            Finding(
                kind="saturated",
                severity=sev,
                feature=f.name,
                summary=f"{f.name}: {f.in_use}/{f.issued} seats in use ({f.utilization:.0%})",
                detail=(
                    "Every seat is taken." if f.in_use >= f.issued else "Almost every seat is taken."
                )
                + " Before buying more, check whether the seats are held by people who are actually "
                "working — see long_linger and duplicate_seat findings for the same feature.",
                action="Review who holds the seats and whether linger is releasing them.",
                data={"issued": f.issued, "in_use": f.in_use, "free": f.free, "utilization": f.utilization},
            )
        )
    return out


def long_linger(report: LmstatReport, threshold_days: float = LONG_LINGER_DAYS) -> list[Finding]:
    """
    Seats that FlexLM will keep reserved for days after the user closed the application.

    The number that matters is `linger_total_s`: it is the server-side configuration for that
    feature (LINGER in the options file, or the vendor default). `held_for_s` tells you how
    long ago the checkout happened; a seat with 89 days of linger remaining out of 101 has been
    held for 12 days — and nobody knows whether the application is still open.
    """
    out: list[Finding] = []
    for f in report.features:
        held = [c for c in f.checkouts if c.linger_total_days and c.linger_total_days >= threshold_days]
        if not held:
            continue
        total_days = max(c.linger_total_days or 0 for c in held)
        out.append(
            Finding(
                kind="long_linger",
                severity="high" if f.utilization >= SATURATION_RATIO else "medium",
                feature=f.name,
                summary=f"{f.name}: {len(held)} of {f.in_use} seats have linger of up to {total_days:.0f} days",
                detail=(
                    f"Linger keeps a seat reserved after the application exits. At {total_days:.0f} days, "
                    "anyone who opened the application once holds a seat for months whether they use it "
                    "or not — the floating pool behaves like named licenses. "
                    + ("With the feature saturated, this is capacity you already paid for and cannot use."
                       if f.utilization >= SATURATION_RATIO else "")
                ).strip(),
                action=(
                    "Ask the license administrator to set LINGER for this feature to minutes (e.g. "
                    "LINGER <feature> 900 in the options file) or the vendor default, then restart the "
                    "vendor daemon. Recheck utilization a day later."
                ),
                data={
                    "linger_total_days_max": total_days,
                    "seats_affected": len(held),
                    "holders": [
                        {
                            "user": c.user,
                            "host": c.host,
                            "start": c.start,
                            "held_days": round((c.held_for_s or 0) / 86400, 1),
                            "linger_remaining_days": c.linger_remaining_days,
                        }
                        for c in held
                    ],
                },
            )
        )
    return out


def duplicate_seats(report: LmstatReport) -> list[Finding]:
    """
    The same user holding two seats of the same feature — usually the same machine under two
    hostname spellings, or a second session that was never released.
    """
    out: list[Finding] = []
    for f in report.features:
        by_user: dict[str, list[Checkout]] = defaultdict(list)
        for c in f.checkouts:
            by_user[c.user.lower()].append(c)
        for user, seats in by_user.items():
            if len(seats) < 2:
                continue
            hosts = {c.host for c in seats}
            norm = {normalize_host(c.host) for c in seats}
            same_machine = len(norm) < len(hosts)
            out.append(
                Finding(
                    kind="duplicate_seat",
                    severity="high" if f.utilization >= SATURATION_RATIO else "low",
                    feature=f.name,
                    summary=f"{f.name}: {seats[0].user} holds {len(seats)} seats ({', '.join(sorted(hosts))})",
                    detail=(
                        "Same machine under two hostname spellings (leading zero, case or domain suffix). "
                        "FlexLM counts them as two users."
                        if same_machine
                        else "Two sessions for one person. Either two machines, or a session that never "
                        "released its seat."
                    ),
                    action=(
                        "Normalize the hostname on the machine and let the stale seat linger out, or "
                        "have the administrator run lmremove for the stale handle."
                        if same_machine
                        else "Confirm whether both sessions are live; lmremove the one that is not."
                    ),
                    data={
                        "user": seats[0].user,
                        "hosts": sorted(hosts),
                        "same_machine_suspected": same_machine,
                        "handles": [c.handle for c in seats],
                    },
                )
            )
    return out


def idle_bundles(report: LmstatReport, ratio: float = IDLE_BUNDLE_RATIO) -> list[Finding]:
    """
    Bundles with most seats free while another bundle is saturated.

    Vendors sell capability bundles (NX93100 vs NX91110). The saturated one is where people are
    waiting; the idle one is where the money went. Sometimes a user only needs a feature the
    idle bundle also has; sometimes the contract allows moving seats. Either way it is a
    conversation before a purchase.
    """
    groups = bundles(report)
    if len(groups) < 2:
        return []
    roots = {b: bundle_root(report, b) for b in groups}
    saturated = [b for b, r in roots.items() if r and r.issued and r.utilization >= SATURATION_RATIO]
    if not saturated:
        return []
    out: list[Finding] = []
    for b, r in roots.items():
        if not r or r.issued == 0 or b in saturated:
            continue
        free_ratio = r.free / r.issued
        if free_ratio < ratio:
            continue
        out.append(
            Finding(
                kind="idle_bundle",
                severity="medium",
                feature=b,
                summary=f"{b}: {r.free}/{r.issued} seats free while {', '.join(saturated)} is saturated",
                detail=(
                    f"{free_ratio:.0%} of {b} is idle. If some users of the saturated bundle only need "
                    f"features {b} also carries, moving them frees seats without a purchase. Compare the "
                    "feature lists of both bundles (flexlm_list_features with the bundle prefix)."
                ),
                action="Compare bundle feature sets; ask the vendor about re-allocating seats between bundles.",
                data={"issued": r.issued, "in_use": r.in_use, "free": r.free, "saturated_bundles": saturated},
            )
        )
    return out


def server_health(report: LmstatReport) -> list[Finding]:
    if report.server_status == "UP":
        return []
    return [
        Finding(
            kind="server_down",
            severity="high",
            feature=None,
            summary=f"License server not reachable: {report.server_status}",
            detail=(
                "lmstat could not get status from lmgrd. Common causes: wrong port@host, firewall, or the "
                "client cannot resolve the server's hostname — lmgrd answers with its hostname, not its "
                "IP, so a machine on VPN without corporate DNS connects to the port and then fails with "
                "HOST_NOT_FOUND."
            ),
            action="Check DNS resolution of the server hostname from this machine, then port reachability.",
            data={"status": report.server_status, "host": report.server_host, "port": report.server_port},
        )
    ]


def all_findings(report: LmstatReport) -> list[Finding]:
    findings = (
        server_health(report)
        + saturated_features(report)
        + long_linger(report)
        + duplicate_seats(report)
        + idle_bundles(report)
    )
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda x: (order[x.severity], x.kind, x.feature or ""))
    return findings


def summarize(report: LmstatReport) -> dict:
    """Compact numbers for a first look — what a manager asks before anything else."""
    counted = [f for f in report.features if f.issued > 0]
    issued = sum(f.issued for f in counted)
    in_use = sum(f.in_use for f in counted)
    return {
        "server": f"{report.server_port}@{report.server_host}" if report.server_host else None,
        "status": report.server_status,
        "lmgrd_version": report.lmgrd_version,
        "daemons": [asdict(d) for d in report.daemons],
        "features_total": len(report.features),
        "features_counted": len(counted),
        "seats_issued": issued,
        "seats_in_use": in_use,
        "utilization": round(in_use / issued, 4) if issued else 0.0,
        "saturated_features": [f.name for f in counted if f.utilization >= SATURATION_RATIO],
        "bundles": {b: {"root_issued": (bundle_root(report, b).issued if bundle_root(report, b) else None),
                        "root_in_use": (bundle_root(report, b).in_use if bundle_root(report, b) else None),
                        "features": len(fs)} for b, fs in bundles(report).items()},
        "generated_at": report.generated_at,
    }
