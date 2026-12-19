"""Tests for pre-retrieval Bedrock Knowledge Base tenant isolation guard."""
from __future__ import annotations

import pathlib
import sys
from unittest.mock import MagicMock

import pytest

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from tenant_isolation_guard import (
    AuthenticationError,
    SessionClaims,
    TenantIsolationError,
    build_retrieve_filter,
    build_retrieve_payload,
    safe_retrieve,
    verify_retrieve_payload,
)


def test_valid_tenant_role_and_tier_filter() -> None:
    claims = SessionClaims(
        tenant_id="tenant-vanguard-east",
        roles=("employee", "engineering"),
        clearance_tier="INTERNAL",
        principal_id="arn:aws:iam::123456789012:role/VanguardEngineer",
    )
    flt = build_retrieve_filter(claims)
    assert "andAll" in flt
    clauses = flt["andAll"]
    assert {"equals": {"key": "tenant_id", "value": "tenant-vanguard-east"}} in clauses
    assert {"in": {"key": "allowed_roles", "value": ["employee", "engineering"]}} in clauses
    assert {"in": {"key": "classification_tier", "value": ["PUBLIC", "INTERNAL"]}} in clauses


def test_cross_tenant_request_denied() -> None:
    claims = SessionClaims(
        tenant_id="tenant-alpha",
        roles=("employee",),
        clearance_tier="INTERNAL",
    )
    with pytest.raises(TenantIsolationError, match="Cross-tenant retrieval denied"):
        build_retrieve_filter(claims, requested_tenant_id="tenant-beta")


def test_cross_tenant_payload_tampering_rejected() -> None:
    claims = SessionClaims(
        tenant_id="tenant-alpha",
        roles=("employee",),
        clearance_tier="INTERNAL",
    )
    tampered_payload = build_retrieve_payload(
        knowledge_base_id="KB12345",
        query_text="Q3 revenue forecast",
        claims=SessionClaims(tenant_id="tenant-beta", roles=("employee",), clearance_tier="INTERNAL"),
    )
    with pytest.raises(TenantIsolationError, match="Tenant isolation violation"):
        verify_retrieve_payload(tampered_payload, claims)


@pytest.mark.parametrize(
    "bad_claims",
    [
        None,
        {"tenant_id": "tenant-alpha", "roles": ["employee"], "clearance_tier": "INTERNAL", "authenticated": False},
        {"tenant_id": "", "roles": ["employee"], "clearance_tier": "INTERNAL"},
        {"tenant_id": "tenant-alpha", "roles": [], "clearance_tier": "INTERNAL"},
        {"tenant_id": "tenant-alpha", "roles": ["employee"], "clearance_tier": "TOP_SECRET"},
    ],
)
def test_missing_or_unauthenticated_claims_rejected(bad_claims) -> None:
    with pytest.raises(AuthenticationError):
        build_retrieve_filter(bad_claims)


def test_classification_tier_enforcement() -> None:
    internal_claims = SessionClaims(
        tenant_id="tenant-alpha",
        roles=("hr_analyst",),
        clearance_tier="INTERNAL",
    )
    with pytest.raises(TenantIsolationError, match="Classification tier denied"):
        build_retrieve_filter(internal_claims, required_tier="CONFIDENTIAL")

    confidential_claims = SessionClaims(
        tenant_id="tenant-alpha",
        roles=("hr_director",),
        clearance_tier="CONFIDENTIAL",
    )
    flt = build_retrieve_filter(confidential_claims, required_tier="CONFIDENTIAL")
    assert {"in": {"key": "classification_tier", "value": ["CONFIDENTIAL"]}} in flt["andAll"]


def test_verify_rejects_unfiltered_or_role_escalated_payload() -> None:
    claims = SessionClaims(
        tenant_id="tenant-alpha",
        roles=("employee",),
        clearance_tier="INTERNAL",
    )
    unfiltered = {
        "knowledgeBaseId": "KB12345",
        "retrievalQuery": {"text": "salary bands"},
    }
    with pytest.raises(TenantIsolationError, match="mandatory 'andAll'"):
        verify_retrieve_payload(unfiltered, claims)

    escalated = build_retrieve_payload(
        knowledge_base_id="KB12345",
        query_text="salary bands",
        claims=SessionClaims(tenant_id="tenant-alpha", roles=("admin",), clearance_tier="INTERNAL"),
    )
    with pytest.raises(TenantIsolationError, match="Role authorization violation"):
        verify_retrieve_payload(escalated, claims)


def test_safe_retrieve_blocks_before_calling_boto3_client() -> None:
    mock_client = MagicMock()
    mock_client.retrieve.return_value = {"retrievalResults": [{"content": {"text": "Policy OK"}}]}

    valid_claims = SessionClaims(
        tenant_id="tenant-vanguard",
        roles=("employee",),
        clearance_tier="INTERNAL",
    )
    res = safe_retrieve(mock_client, "KB999", "What is the travel policy?", valid_claims)
    assert res["retrievalResults"][0]["content"]["text"] == "Policy OK"
    mock_client.retrieve.assert_called_once()

    mock_client.reset_mock()
    with pytest.raises(TenantIsolationError):
        safe_retrieve(
            mock_client,
            "KB999",
            "Executive comp",
            valid_claims,
            requested_tenant_id="tenant-other",
        )
    mock_client.retrieve.assert_not_called()
