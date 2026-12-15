"""Thin HTTP client for the Preqt staging deal-creation API."""
from __future__ import annotations

import logging
from typing import Any, Optional

from .http import RateLimitedClient

log = logging.getLogger(__name__)


class PreqtApiError(RuntimeError):
    def __init__(self, message: str, status_code: int, body: str):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


_STEP_PATHS = {
    1: "/admin/api/deals/create-deal",
    2: "/admin/api/deals/create-deal-overview",
    3: "/admin/api/deals/create-product-service-and-client",
    4: "/admin/api/deals/create-financial-highlights",
    5: "/admin/api/deals/create-fundrais-future-plans",
}


def login(http: RateLimitedClient, base_url: str, email: str, password: str) -> str:
    """Authenticate against Preqt admin API (POST /admin/api/admin/login) and return JWT."""
    url = f"{base_url.rstrip('/')}/admin/api/admin/login"
    resp = http.post(url, json={"email": email, "password": password})
    if resp.status_code >= 400:
        raise PreqtApiError(f"login failed with {resp.status_code}", resp.status_code, resp.text[:1000])
    data = resp.json()
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    nested = inner.get("data") if isinstance(inner.get("data"), dict) else {}
    token = (
        nested.get("accessToken")
        or inner.get("accessToken")
        or inner.get("token")
        or inner.get("access_token")
        or data.get("accessToken")
        or data.get("token")
    )
    if not token:
        raise PreqtApiError("login response missing accessToken", resp.status_code, resp.text[:1000])
    return str(token)


def post_step(
    http: RateLimitedClient,
    base_url: str,
    token: str,
    step: int,
    payload: dict,
) -> dict:
    if step not in _STEP_PATHS:
        raise ValueError(f"unknown step {step}")
    url = f"{base_url.rstrip('/')}{_STEP_PATHS[step]}"
    resp = http.post(
        url,
        json=payload,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    if resp.status_code >= 400:
        raise PreqtApiError(
            f"step {step} failed with {resp.status_code}",
            resp.status_code,
            resp.text[:2000],
        )
    return resp.json()


def create_merchant_banker(
    http: RateLimitedClient,
    base_url: str,
    token: str,
    *,
    name: str,
    sebi_registration_no: str,
    website: Optional[str] = None,
    category: Optional[str] = None,
    headquarters: Optional[str] = None,
) -> dict:
    """Create a merchant banker via POST /admin/api/merchant-bankers."""
    url = f"{base_url.rstrip('/')}/admin/api/merchant-bankers"
    payload = {
        "name": name,
        "category": category,
        "sebi_registered": True,
        "sebi_registration_no": sebi_registration_no,
        "headquarters": headquarters,
        "website": website,
        "about": None,
        "established_year": None,
        "logo": [],
    }
    resp = http.post(
        url,
        json=payload,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    if resp.status_code >= 400:
        raise PreqtApiError(
            f"create-merchant-banker failed with {resp.status_code}",
            resp.status_code,
            resp.text[:2000],
        )
    return resp.json()


def _norm_mb(name: str) -> str:
    s = (name or "").lower().strip()
    for suffix in (" private limited", " pvt. ltd.", " pvt ltd", " limited", " ltd.", " ltd"):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return " ".join(s.split())


def _extract_mb_items(obj: Any) -> list[dict]:
    """Recursively find the first list of merchant-banker dicts in API JSON."""
    if isinstance(obj, list):
        if obj and isinstance(obj[0], dict):
            return obj
        return []
    if isinstance(obj, dict):
        for v in obj.values():
            found = _extract_mb_items(v)
            if found:
                return found
    return []


def find_merchant_banker_name(
    http: RateLimitedClient,
    base_url: str,
    token: str,
    *,
    sebi_registration_no: Optional[str] = None,
    candidate_names: Optional[list[str]] = None,
) -> Optional[str]:
    """Look up an existing merchant banker's exact name on Staging."""
    url = f"{base_url.rstrip('/')}/admin/api/merchant-bankers"
    try:
        resp = http.get(
            url,
            params={"limit": 500},
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code >= 400:
            return None
        items = _extract_mb_items(resp.json())
    except Exception:  # noqa: BLE001
        return None

    if sebi_registration_no:
        target_reg = sebi_registration_no.strip().upper()
        for item in items:
            if isinstance(item, dict) and (item.get("sebi_registration_no") or "").strip().upper() == target_reg:
                if item.get("name"):
                    return str(item["name"])

    if candidate_names:
        norm_to_real = {
            _norm_mb(item.get("name", "")): str(item["name"])
            for item in items
            if isinstance(item, dict) and item.get("name")
        }
        for cname in candidate_names:
            hit = norm_to_real.get(_norm_mb(cname))
            if hit:
                return hit
    return None


def extract_deal_id(step1_response: dict) -> Optional[str]:
    """Extract deal id from Step 1 response (``data.data.id`` or ``data.id``)."""
    try:
        return step1_response["data"]["data"]["id"]
    except (KeyError, TypeError):
        data = step1_response.get("data")
        return data.get("id") if isinstance(data, dict) else None
