"""
flexlm_mcp — an MCP server that lets an agent read a FlexLM / FlexNet license server.

Tools answer the questions a license manager actually asks:
    - is the server up, what does it serve, how full is it?          flexlm_status
    - which features exist and how used are they?                    flexlm_list_features
    - who is holding this feature, since when, for how long?         flexlm_feature_checkouts
    - what is one user holding right now?                            flexlm_user_sessions
    - where is capacity being wasted, and what do I do about it?     flexlm_find_waste
    - I only have the text of an lmstat someone sent me:             flexlm_parse_lmstat

All tools are read-only. This server never runs lmremove, lmreread or lmdown.

Transport: stdio (local). Configure with:
    LMUTIL_PATH, FLEXLM_DEFAULT_SERVER, FLEXLM_TIMEOUT_S  (see runner.py)
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Optional

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from . import analysis
from .parser import Checkout, Feature, LmstatReport, parse_lmstat
from .runner import LmutilError, run_lmstat

mcp = FastMCP("flexlm_mcp")

READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,  # talks to a network license server
}


# ─── serialization ───────────────────────────────────────────────────────────


def _checkout_dict(c: Checkout) -> dict:
    d = asdict(c)
    d["linger_total_days"] = c.linger_total_days
    d["linger_remaining_days"] = c.linger_remaining_days
    d["held_days"] = None if c.held_for_s is None else round(c.held_for_s / 86400, 1)
    return d


def _feature_dict(f: Feature, with_checkouts: bool) -> dict:
    d = {
        "name": f.name,
        "issued": f.issued,
        "in_use": f.in_use,
        "free": f.free,
        "utilization": f.utilization,
        "version": f.version,
        "vendor": f.vendor,
        "expiry": f.expiry,
        "license_type": f.license_type,
        "bundle": analysis.bundle_of(f.name),
    }
    if with_checkouts:
        d["checkouts"] = [_checkout_dict(c) for c in f.checkouts]
    return d


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def _error(exc: Exception) -> str:
    return _dump({"error": str(exc)})


def _load(server: Optional[str], feature: Optional[str] = None) -> tuple[LmstatReport, str]:
    result = run_lmstat(server, feature)
    return result.report, result.server


# ─── inputs ──────────────────────────────────────────────────────────────────


class ServerInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    server: Optional[str] = Field(
        default=None,
        description="License server as 'port@host', e.g. '27000@licsrv01'. Omit to use FLEXLM_DEFAULT_SERVER.",
    )


class ListFeaturesInput(ServerInput):
    filter: Optional[str] = Field(
        default=None,
        description="Case-insensitive substring to match feature names, e.g. 'NX93100' for one bundle or 'checkmate'.",
        max_length=100,
    )
    only_in_use: bool = Field(default=False, description="Return only features with at least one seat checked out.")
    min_utilization: Optional[float] = Field(
        default=None, ge=0.0, le=1.0, description="Return only features at or above this utilization (0–1)."
    )
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum features to return.")


class FeatureInput(ServerInput):
    feature: str = Field(..., description="Exact feature name, e.g. 'NX93100' or 'ug_checkmate'.", min_length=1, max_length=120)


class UserInput(ServerInput):
    user: str = Field(..., description="Login as it appears in lmstat (case-insensitive substring match).", min_length=1, max_length=120)


class WasteInput(ServerInput):
    linger_threshold_days: float = Field(
        default=analysis.LONG_LINGER_DAYS,
        ge=0.0,
        description="Report linger at or above this many days. Default 7. Minutes are normal; days are a smell.",
    )
    saturation_ratio: float = Field(
        default=analysis.SATURATION_RATIO, ge=0.0, le=1.0, description="Utilization at or above which a feature counts as saturated."
    )


class ParseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(..., description="Raw text of `lmutil lmstat -a` output, pasted as-is.", min_length=10)
    include_checkouts: bool = Field(default=False, description="Include every checkout line in the result (can be large).")


# ─── tools ───────────────────────────────────────────────────────────────────


@mcp.tool(name="flexlm_status", annotations={"title": "License server status", **READ_ONLY})
async def flexlm_status(params: ServerInput) -> str:
    """Check whether the FlexLM server is up and summarize it: daemons, features, seats issued vs in use,
    saturated features and bundle occupancy. Start here before any other tool.

    Returns JSON: {server, status, lmgrd_version, daemons[], features_total, seats_issued, seats_in_use,
    utilization, saturated_features[], bundles{code: {root_issued, root_in_use, features}}, generated_at}.
    """
    try:
        report, spec = _load(params.server)
    except LmutilError as e:
        return _error(e)
    return _dump(analysis.summarize(report))


@mcp.tool(name="flexlm_list_features", annotations={"title": "List features and utilization", **READ_ONLY})
async def flexlm_list_features(params: ListFeaturesInput) -> str:
    """List licensed features with issued/in-use/free counts and utilization, optionally filtered by
    name substring (use a bundle code like 'NX93100' to see one bundle), by in-use only, or by minimum
    utilization. Sorted by utilization descending.

    Returns JSON: {server, count, features: [{name, issued, in_use, free, utilization, version, vendor,
    expiry, license_type, bundle}]}.
    """
    try:
        report, spec = _load(params.server)
    except LmutilError as e:
        return _error(e)
    feats = report.features
    if params.filter:
        needle = params.filter.lower()
        feats = [f for f in feats if needle in f.name.lower()]
    if params.only_in_use:
        feats = [f for f in feats if f.in_use > 0]
    if params.min_utilization is not None:
        feats = [f for f in feats if f.utilization >= params.min_utilization]
    feats = sorted(feats, key=lambda f: (-f.utilization, f.name))[: params.limit]
    return _dump({"server": spec, "count": len(feats), "features": [_feature_dict(f, False) for f in feats]})


@mcp.tool(name="flexlm_feature_checkouts", annotations={"title": "Who holds a feature", **READ_ONLY})
async def flexlm_feature_checkouts(params: FeatureInput) -> str:
    """List every seat of one feature currently checked out: user, host, start time, linger total and
    remaining (days), and how long the seat has been held. Use it to see who is occupying a saturated
    feature and whether linger is keeping seats reserved after people closed the application.

    Returns JSON: {server, feature: {name, issued, in_use, free, utilization, ..., checkouts: [{user, host,
    display, version, start, linger_total_days, linger_remaining_days, held_days, handle, borrowed}]}}.
    """
    try:
        report, spec = _load(params.server, params.feature)
    except LmutilError as e:
        return _error(e)
    f = report.feature(params.feature)
    if f is None:
        names = sorted(x.name for x in report.features)
        hint = [n for n in names if params.feature.lower() in n.lower()][:10]
        return _dump(
            {
                "error": f"Feature '{params.feature}' not found on {spec}.",
                "did_you_mean": hint,
                "hint": "Use flexlm_list_features with a filter to discover exact names.",
            }
        )
    return _dump({"server": spec, "feature": _feature_dict(f, True)})


@mcp.tool(name="flexlm_user_sessions", annotations={"title": "What a user holds", **READ_ONLY})
async def flexlm_user_sessions(params: UserInput) -> str:
    """List every feature a given user currently holds, across the whole server, with host and linger.
    Useful to answer 'why does this person hold two seats' or 'what will be freed if this session ends'.

    Returns JSON: {server, user, seats: [{feature, bundle, host, start, linger_total_days, held_days, handle}]}.
    """
    try:
        report, spec = _load(params.server)
    except LmutilError as e:
        return _error(e)
    needle = params.user.lower()
    seats = []
    for f in report.features:
        for c in f.checkouts:
            if needle in c.user.lower():
                seats.append(
                    {
                        "feature": f.name,
                        "bundle": analysis.bundle_of(f.name),
                        "user": c.user,
                        "host": c.host,
                        "start": c.start,
                        "linger_total_days": c.linger_total_days,
                        "held_days": None if c.held_for_s is None else round(c.held_for_s / 86400, 1),
                        "handle": c.handle,
                    }
                )
    return _dump({"server": spec, "user": params.user, "count": len(seats), "seats": seats})


@mcp.tool(name="flexlm_find_waste", annotations={"title": "Find wasted capacity", **READ_ONLY})
async def flexlm_find_waste(params: WasteInput) -> str:
    """Analyze the server for capacity you already paid for and cannot use: saturated features, linger
    measured in days (a floating pool behaving like named licenses), the same user holding duplicate
    seats (often one machine under two hostname spellings), and idle bundles next to saturated ones.
    Each finding says what is happening, why it matters, and the concrete next action.

    Returns JSON: {server, summary, findings: [{kind, severity, feature, summary, detail, action, data}]}.
    """
    try:
        report, spec = _load(params.server)
    except LmutilError as e:
        return _error(e)
    findings = (
        analysis.server_health(report)
        + analysis.saturated_features(report, params.saturation_ratio)
        + analysis.long_linger(report, params.linger_threshold_days)
        + analysis.duplicate_seats(report)
        + analysis.idle_bundles(report)
    )
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda x: (order[x.severity], x.kind, x.feature or ""))
    return _dump({"server": spec, "summary": analysis.summarize(report), "findings": [asdict(x) for x in findings]})


@mcp.tool(name="flexlm_parse_lmstat", annotations={"title": "Parse pasted lmstat output", **READ_ONLY, "openWorldHint": False})
async def flexlm_parse_lmstat(params: ParseInput) -> str:
    """Parse the raw text of an `lmstat -a` someone pasted or emailed — no server access needed — and
    return the same summary and waste findings the live tools produce. Use this when you have the text
    but not the network path to the server.

    Returns JSON: {summary, findings[], features[] (with checkouts if include_checkouts), unparsed_lines}.
    """
    report = parse_lmstat(params.text)
    return _dump(
        {
            "summary": analysis.summarize(report),
            "findings": [asdict(x) for x in analysis.all_findings(report)],
            "features": [_feature_dict(f, params.include_checkouts) for f in report.features],
            "unparsed_lines": report.unparsed[:50],
        }
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
