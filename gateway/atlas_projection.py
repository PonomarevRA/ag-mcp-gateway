"""Compact Atlas replies without changing the source record or hiding partial coverage."""

from .module_data import ModuleError, bounded_json

# Only drop known detail payloads. New failure/coverage fields survive upstream upgrades.
_DESCRIPTION_DETAILS = (
    "events", "analysisFacts", "typeContext", "attributeFacts",
    "parameterFacts", "codeProjectFacts", "callableFacts", "infrastructure",
    "incomingCallSites", "details",
)
_ITEM_DETAILS = (
    "lexicalCalls", "lexicalWrites", "memberFacts", "parameterList", "healthParameterList",
    "healthCallFacts", "healthBindingScope", "documentationHealth",
)
_SCORE_DETAILS = {
    "dependencies": ("callTargets", "writes", "implementationCandidates", "callSiteProvenance", "externalTargets"),
    "readability": ("penalties", "formula", "calibration", "halstead", "interpretation"),
    "organization": ("file", "folder", "metrics", "folderMetrics", "interpretation"),
}


def _omit(row: dict, keys: tuple[str, ...], omitted: set[str], prefix: str = "") -> dict:
    """Copy one level, recording the field patterns removed from the compact view."""
    result = row.copy()
    for key in keys:
        if key in result:
            del result[key]
            omitted.add(prefix + key)
    return result


def _health_item(item, omitted: set[str]):
    """Keep provenance, source location, metric scores and findings for each measured item."""
    if not isinstance(item, dict):
        return item
    result = _omit(item, _ITEM_DETAILS, omitted, "items[].")
    if isinstance(item.get("health"), dict):
        health = item["health"].copy()
        for key, fields in _SCORE_DETAILS.items():
            if isinstance(health.get(key), dict):
                health[key] = _omit(health[key], fields, omitted, f"items[].health.{key}.")
        result["health"] = health
    return result


def _comparison(source: dict, omitted: set[str]) -> dict:
    """Retain deltas, regressions, findings and paging information, even in a partial comparison."""
    result = source.copy()
    for key in ("beforeSummary", "afterSummary"):
        summary = source.get(key)
        if isinstance(summary, dict) and isinstance(summary.get("organization"), dict):
            organization = _omit(summary["organization"], ("files", "folders"), omitted, key + ".organization.")
            result[key] = {**summary, "organization": organization}
    return result


def project_atlas(source: dict, kind: str, *, full: bool) -> dict:
    """Report net UTF-8 bytes saved for this exact JSON payload, including our own metadata."""
    if "gatewayProjection" in source:
        raise ModuleError("Unexpected gateway projection in Atlas response")
    if full:
        return source
    omitted = set()
    if kind == "describe":
        result = _omit(source, _DESCRIPTION_DETAILS, omitted)
        # The flow objects also carry unsupported features, warnings and truncation.
        if isinstance(source.get("methodFlow"), dict):
            result["methodFlow"] = _omit(source["methodFlow"], ("steps",), omitted, "methodFlow.")
        if isinstance(source.get("controlFlow"), dict):
            result["controlFlow"] = _omit(source["controlFlow"], ("branches", "terminals"), omitted, "controlFlow.")
    elif kind == "health" and isinstance(source.get("items"), list):
        result = source.copy()
        result["items"] = [_health_item(item, omitted) for item in source["items"]]
    elif kind == "compare":
        result = _comparison(source, omitted)
    else:
        return source
    if not omitted:
        return source

    info = {"mode": "compact", "omitted": sorted(omitted), "fullAvailable": True, "savedBytes": 0}
    result["gatewayProjection"] = info
    original = len(bounded_json(source))
    try:
        estimate = original - len(bounded_json(result))
    except ModuleError:
        # A small omission can cost more metadata than the remaining size or node budget.
        return source
    if estimate <= 0:
        return source
    # Account for the digits of the savings field itself. At a power-of-ten
    # boundary there may be no exact integer solution. Never overstate savings.
    info["savedBytes"] = estimate - len(str(estimate)) + 1
    return result
