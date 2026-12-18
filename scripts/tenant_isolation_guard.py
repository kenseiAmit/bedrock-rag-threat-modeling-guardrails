"""Pre-retrieval tenant isolation and RBAC metadata filter guard for Bedrock Knowledge Bases.

Builds and verifies `andAll` RetrievalFilter payloads over mandatory
`tenant_id`, `allowed_roles`, and `classification_tier` claims before any
`bedrock-agent-runtime:Retrieve` call is dispatched.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

TIER_ORDER: dict[str, int] = {
    "PUBLIC": 0,
    "INTERNAL": 1,
    "CONFIDENTIAL": 2,
    "RESTRICTED": 3,
}


class AuthenticationError(ValueError):
    """Raised when session claims are missing, unauthenticated, or malformed."""


class TenantIsolationError(PermissionError):
    """Raised when a retrieval request violates tenant, role, or tier boundaries."""


@dataclass(frozen=True)
class SessionClaims:
    """Verified identity claims for the active user session."""

    tenant_id: str
    roles: tuple[str, ...]
    clearance_tier: str = "INTERNAL"
    principal_id: str | None = None
    authenticated: bool = True


def coerce_claims(claims: SessionClaims | Mapping[str, Any] | None) -> SessionClaims:
    """Normalize a SessionClaims instance or mapping and validate all mandatory fields."""
    if claims is None:
        raise AuthenticationError("Missing session claims: unauthenticated retrieval is denied.")

    if isinstance(claims, SessionClaims):
        normalized = claims
    elif isinstance(claims, Mapping):
        raw_roles = claims.get("roles")
        if isinstance(raw_roles, str):
            roles_tuple: tuple[str, ...] = (raw_roles,) if raw_roles.strip() else ()
        elif isinstance(raw_roles, Sequence):
            roles_tuple = tuple(str(r).strip() for r in raw_roles if str(r).strip())
        else:
            roles_tuple = ()

        normalized = SessionClaims(
            tenant_id=str(claims.get("tenant_id", "") or "").strip(),
            roles=roles_tuple,
            clearance_tier=str(claims.get("clearance_tier", "") or "").strip().upper(),
            principal_id=claims.get("principal_id"),
            authenticated=bool(claims.get("authenticated", True)),
        )
    else:
        raise AuthenticationError(f"Unsupported claims type: {type(claims).__name__}")

    validate_session_claims(normalized)
    return normalized


def validate_session_claims(claims: SessionClaims) -> None:
    """Ensure session claims are authenticated and contain valid tenant, role, and tier values."""
    if not claims.authenticated:
        raise AuthenticationError("Session is not authenticated.")
    if not claims.tenant_id or not isinstance(claims.tenant_id, str):
        raise AuthenticationError("Missing mandatory 'tenant_id' claim.")
    if not claims.roles:
        raise AuthenticationError("Missing mandatory 'roles' claim.")
    if any(not isinstance(r, str) or not r.strip() for r in claims.roles):
        raise AuthenticationError("All entries in 'roles' must be non-empty strings.")
    if claims.clearance_tier not in TIER_ORDER:
        raise AuthenticationError(
            f"Invalid 'clearance_tier' ({claims.clearance_tier!r}); expected one of {list(TIER_ORDER)}."
        )


def permitted_tiers_for(clearance_tier: str) -> list[str]:
    """Return all classification tiers at or below the user's clearance tier."""
    if clearance_tier not in TIER_ORDER:
        raise AuthenticationError(f"Unknown classification tier: {clearance_tier!r}")
    max_level = TIER_ORDER[clearance_tier]
    return [tier for tier, level in TIER_ORDER.items() if level <= max_level]


def build_retrieve_filter(
    claims: SessionClaims | Mapping[str, Any] | None,
    *,
    requested_tenant_id: str | None = None,
    required_tier: str | None = None,
) -> dict[str, Any]:
    """Build a Bedrock Knowledge Base `andAll` metadata pre-filter from verified claims.

    Enforces:
    1. `tenant_id` equality against the authenticated session's tenant.
    2. `allowed_roles` membership against the session's roles.
    3. `classification_tier` membership capped at the session's clearance tier.
    """
    verified = coerce_claims(claims)

    if requested_tenant_id is not None and requested_tenant_id.strip() != verified.tenant_id:
        raise TenantIsolationError(
            f"Cross-tenant retrieval denied: session tenant {verified.tenant_id!r} "
            f"cannot query tenant {requested_tenant_id!r}."
        )

    allowed_tiers = permitted_tiers_for(verified.clearance_tier)
    if required_tier is not None:
        req = required_tier.strip().upper()
        if req not in TIER_ORDER:
            raise TenantIsolationError(f"Unknown requested classification tier: {required_tier!r}")
        if TIER_ORDER[req] > TIER_ORDER[verified.clearance_tier]:
            raise TenantIsolationError(
                f"Classification tier denied: clearance {verified.clearance_tier!r} "
                f"cannot access {req!r} documents."
            )
        allowed_tiers = [req]

    return {
        "andAll": [
            {"equals": {"key": "tenant_id", "value": verified.tenant_id}},
            {"in": {"key": "allowed_roles", "value": sorted(set(verified.roles))}},
            {"in": {"key": "classification_tier", "value": allowed_tiers}},
        ]
    }


def build_retrieve_payload(
    knowledge_base_id: str,
    query_text: str,
    claims: SessionClaims | Mapping[str, Any] | None,
    *,
    requested_tenant_id: str | None = None,
    required_tier: str | None = None,
    number_of_results: int = 5,
) -> dict[str, Any]:
    """Construct a policy-compliant `bedrock-agent-runtime:Retrieve` request payload."""
    if not knowledge_base_id or not knowledge_base_id.strip():
        raise ValueError("knowledge_base_id must be a non-empty string.")
    if not query_text or not query_text.strip():
        raise ValueError("query_text must be a non-empty string.")

    metadata_filter = build_retrieve_filter(
        claims,
        requested_tenant_id=requested_tenant_id,
        required_tier=required_tier,
    )
    return {
        "knowledgeBaseId": knowledge_base_id.strip(),
        "retrievalQuery": {"text": query_text},
        "retrievalConfiguration": {
            "vectorSearchConfiguration": {
                "numberOfResults": number_of_results,
                "filter": metadata_filter,
            }
        },
    }


def verify_retrieve_payload(
    payload: Mapping[str, Any],
    claims: SessionClaims | Mapping[str, Any] | None,
) -> None:
    """Verify an outbound `bedrock-agent-runtime:Retrieve` payload against session claims.

    Rejects payloads missing `andAll` pre-filters or attempting cross-tenant,
    unauthorized-role, or classification-tier escalation.
    """
    verified = coerce_claims(claims)

    if not payload.get("knowledgeBaseId"):
        raise TenantIsolationError("Retrieve payload is missing 'knowledgeBaseId'.")

    retrieval_cfg = payload.get("retrievalConfiguration") or {}
    vector_cfg = retrieval_cfg.get("vectorSearchConfiguration") or {}
    flt = vector_cfg.get("filter")
    if not isinstance(flt, Mapping) or not isinstance(flt.get("andAll"), list):
        raise TenantIsolationError(
            "Retrieve payload must specify a mandatory 'andAll' metadata pre-filter."
        )

    clauses = flt["andAll"]
    tenant_values: list[str] = []
    role_values: list[str] = []
    tier_values: list[str] = []

    for clause in clauses:
        if not isinstance(clause, Mapping):
            continue
        if "equals" in clause:
            spec = clause["equals"]
            if spec.get("key") == "tenant_id":
                tenant_values.append(str(spec.get("value", "")))
        if "in" in clause:
            spec = clause["in"]
            key = spec.get("key")
            vals = spec.get("value") or []
            if key == "allowed_roles":
                role_values.extend(str(v) for v in vals)
            elif key == "classification_tier":
                tier_values.extend(str(v) for v in vals)

    if tenant_values != [verified.tenant_id]:
        raise TenantIsolationError(
            f"Tenant isolation violation: payload tenant_id {tenant_values!r} "
            f"does not match session tenant {verified.tenant_id!r}."
        )

    if not role_values or not set(role_values).issubset(set(verified.roles)):
        raise TenantIsolationError(
            f"Role authorization violation: payload roles {role_values!r} "
            f"exceed session roles {sorted(verified.roles)!r}."
        )

    max_level = TIER_ORDER[verified.clearance_tier]
    if not tier_values or any(t not in TIER_ORDER or TIER_ORDER[t] > max_level for t in tier_values):
        raise TenantIsolationError(
            f"Classification tier violation: payload tiers {tier_values!r} "
            f"exceed session clearance {verified.clearance_tier!r}."
        )


def safe_retrieve(
    client: Any,
    knowledge_base_id: str,
    query_text: str,
    claims: SessionClaims | Mapping[str, Any] | None,
    *,
    requested_tenant_id: str | None = None,
    required_tier: str | None = None,
    number_of_results: int = 5,
) -> dict[str, Any]:
    """Build, verify, and execute a tenant-isolated `bedrock-agent-runtime:Retrieve` call."""
    payload = build_retrieve_payload(
        knowledge_base_id=knowledge_base_id,
        query_text=query_text,
        claims=claims,
        requested_tenant_id=requested_tenant_id,
        required_tier=required_tier,
        number_of_results=number_of_results,
    )
    verify_retrieve_payload(payload, claims)
    return client.retrieve(**payload)
