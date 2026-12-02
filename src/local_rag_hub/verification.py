"""Provenance verification: where did this document come from and can it be trusted as a *source*.

This is NOT a fact check. A verified document is one whose origin, accessibility, metadata and integrity checks passed
under the chosen policy; its content may still be wrong, outdated or biased.
"""
from typing import Optional

SCOPE = ("Provenance verification checks the origin (URL/path), accessibility, metadata and integrity hash of a source. "
         "It does not establish that the content is factually true.")

PRIVATE_ORIGINS = ("local", "email", "sql", "ftp", "webdav", "drive", "private_web")


def _is_https(loc: str) -> bool:
    return (loc or "").lower().startswith("https://")


def evaluate(prov: dict, meta: dict) -> dict:
    trust = prov.get("trust_level", "general")
    policy = prov.get("verification_policy", "basic")
    exclude_failed = bool(prov.get("exclude_failed"))
    origin = meta.get("origin", "web")
    reasons = []
    status = "unverified"

    status_code = meta.get("http_status")
    checks = {
        "has_location": bool(meta.get("location")),
        "has_hash": bool(meta.get("content_hash")),
        "accessible": None if status_code is None else 200 <= int(status_code) < 300,
        "tls": (_is_https(meta.get("location", "")) and meta.get("tls_verified") is True) if origin == "web" else None,
        "has_publisher_or_author": bool(meta.get("publisher") or meta.get("author")),
        "has_date": bool(meta.get("modified_at") or meta.get("published_at")),
        "duplicate": bool(meta.get("duplicate")),
        "corroborating_sources": int(meta.get("corroborating_sources") or 0),
    }
    if checks["duplicate"]:
        reasons.append("content hash matches another document: this is a copy/duplicate")

    def done(st: str) -> dict:
        excluded = (st == "failed" and exclude_failed) or trust == "blocked"
        return {"status": st, "checks": checks, "reasons": reasons, "excluded": excluded, "policy": policy,
                "trust_level": trust, "scope": SCOPE}

    if trust == "blocked":
        reasons.append("source trust level is 'blocked'")
        return done("failed")
    if policy == "off":
        reasons.append("verification policy is off: no checks applied")
        return done("unverified")

    if origin != "web":
        if policy == "corroborated" and checks["corroborating_sources"] >= 2:
            reasons.append("same content found in %d sources" % checks["corroborating_sources"])
            return done("verified")
        if policy == "internal" and trust in ("official", "approved"):
            reasons.append("internal source with trust level %s" % trust)
            return done("verified")
        reasons.append("private/internal origin: cannot be verified publicly")
        return done("private")

    # public web
    base_ok = checks["has_location"] and checks["has_hash"] and checks["accessible"] is not False
    if not checks["has_location"]:
        reasons.append("original location missing")
    if not checks["has_hash"]:
        reasons.append("content hash missing")
    if checks["accessible"] is False:
        reasons.append("HTTP status %s: source is not accessible" % status_code)
    if not base_ok:
        return done("failed")

    if policy == "strict":
        if not _is_https(meta.get("location", "")):
            reasons.append("strict policy requires https")
            return done("failed")
        if meta.get("tls_verified") is not True:
            reasons.append("TLS certificate was not verified")
            return done("failed")
        allowed = [p.lower() for p in (prov.get("allowed_publishers") or [])]
        publisher = (meta.get("publisher") or "").strip()
        if allowed:
            if publisher.lower() not in allowed:
                reasons.append("publisher %r is not in the allowed publishers" % publisher)
                return done("failed")
        elif not publisher:
            reasons.append("no publisher to verify")
            return done("partial")
        return done("verified")

    complete = checks["has_publisher_or_author"] and checks["has_date"]
    if policy == "corroborated":
        if checks["corroborating_sources"] >= 2:
            reasons.append("same content found in %d sources" % checks["corroborating_sources"])
            return done("verified")
        reasons.append("fewer than 2 independent sources confirm this content")
        return done("partial")
    if not complete:
        reasons.append("publisher/author or date metadata missing")
        return done("partial")
    return done("verified")
