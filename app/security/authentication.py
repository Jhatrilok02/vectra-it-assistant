"""Identity for employees (/ask) and administrators (/ingest, /evaluate, /status, /metrics).

AUTH_MODE=none  : development only. Every caller is "anonymous"; rate limits fall back
                  to the client IP. Refused at startup when ENVIRONMENT=production.
AUTH_MODE=oidc  : the SSO token (e.g. Azure AD / Entra ID access token) is required as
                  `Authorization: Bearer <jwt>`. Signature (JWKS or a static public key),
                  issuer, audience, expiry and not-before are verified. The employee id
                  comes from EMPLOYEE_ID_CLAIM (default `oid`, falling back to `sub`) and is
                  used for per-employee rate limiting and audit.

Admin access: a valid SSO token whose `roles` claim contains ADMIN_ROLE, or the static
ADMIN_API_TOKEN (meant for local use; leave it unset in production). With neither
configured, admin endpoints are disabled (fail closed).
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import ipaddress
from dataclasses import dataclass, field
from functools import lru_cache

import jwt
from fastapi import HTTPException, Request, status

from app.config import Settings, get_settings


@dataclass(frozen=True)
class Principal:
    subject: str
    method: str  # anonymous | oidc | admin_token
    roles: tuple[str, ...] = field(default_factory=tuple)


class OIDCVerifier:
    def __init__(self, s: Settings):
        if not (s.oidc_issuer and s.oidc_audience and (s.oidc_jwks_url or s.oidc_public_key_pem)):
            raise RuntimeError("AUTH_MODE=oidc needs OIDC_ISSUER, OIDC_AUDIENCE and OIDC_JWKS_URL or OIDC_PUBLIC_KEY_PEM")
        self.s = s
        self._jwks = jwt.PyJWKClient(s.oidc_jwks_url, cache_keys=True, lifespan=3600) if s.oidc_jwks_url else None

    def verify(self, token: str) -> dict:
        key = self._jwks.get_signing_key_from_jwt(token).key if self._jwks else self.s.oidc_public_key_pem
        return jwt.decode(
            token, key,
            algorithms=self.s.oidc_algorithms,
            audience=self.s.oidc_audience,
            issuer=self.s.oidc_issuer,
            leeway=30,
            options={"require": ["exp", "iss", "aud"]},
        )


@lru_cache
def get_verifier() -> OIDCVerifier:
    return OIDCVerifier(get_settings())


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header[:7].lower() == "bearer " else None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"})


def _principal_from_token(token: str, s: Settings) -> Principal:
    try:
        claims = get_verifier().verify(token)
    except (jwt.PyJWTError, jwt.exceptions.PyJWKClientError) as exc:
        raise _unauthorized(f"Invalid or expired sign-in token ({type(exc).__name__}).") from exc
    subject = claims.get(s.employee_id_claim) or claims.get("sub")
    if not subject:
        raise _unauthorized("Sign-in token has no employee identifier.")
    roles = claims.get("roles") or []
    return Principal(subject=str(subject), method="oidc", roles=tuple(r for r in roles if isinstance(r, str)))


def get_principal(request: Request) -> Principal:
    """FastAPI dependency for employee endpoints."""
    s = get_settings()
    if s.auth_mode == "none":
        p = Principal(subject="anonymous", method="anonymous")
    elif s.auth_mode == "oidc":
        token = _bearer(request)
        if not token:
            raise _unauthorized("Sign-in required.")
        p = _principal_from_token(token, s)
    else:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Authentication is misconfigured.")
    request.state.principal = p
    return p


def require_admin(request: Request) -> Principal:
    s = get_settings()
    token = _bearer(request)
    static = s.admin_api_token.get_secret_value() if s.admin_api_token else ""
    if not static and s.auth_mode != "oidc":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin endpoints are disabled (no admin authentication configured).")
    if not token:
        raise _unauthorized("Admin authentication required.")
    if static and hmac.compare_digest(token.encode(), static.encode()):
        return Principal(subject="admin-token", method="admin_token", roles=(s.admin_role,))
    if s.auth_mode == "oidc" and token.count(".") == 2:
        p = _principal_from_token(token, s)
        if s.admin_role in p.roles:
            return p
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your account does not have the IT KB admin role.")
    raise _unauthorized("Invalid admin token.")


def client_ip(request: Request, trusted_proxies: list[str]) -> str:
    """Client address. X-Forwarded-For is honoured only when the direct peer is a trusted
    proxy; then the right-most address that is not itself a trusted proxy is the client."""
    peer = request.client.host if request.client else "unknown"
    nets = [ipaddress.ip_network(p, strict=False) for p in trusted_proxies]

    def trusted(addr: str) -> bool:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        return any(ip in n for n in nets)

    if not nets or not trusted(peer):
        return peer
    chain = [a.strip() for a in request.headers.get("x-forwarded-for", "").split(",") if a.strip()]
    for addr in reversed(chain):
        if not trusted(addr):
            return addr
    return peer


# ---- pseudonymous requester id for the audit trail -------------------------------------

# Set per request by the API; read by the pipeline when it writes the audit row.
# run_in_threadpool copies the context, so the value reaches the worker thread.
current_requester: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_requester", default=None)


def requester_hash(principal: Principal | None, s: Settings | None = None) -> str | None:
    """HMAC-SHA256(key, subject) for SSO users only. Without a key nothing is stored: a
    bare hash of an enumerable employee id is not pseudonymous."""
    s = s or get_settings()
    if principal is None or principal.method != "oidc" or not s.audit_hmac_key:
        return None
    key = s.audit_hmac_key.get_secret_value().encode()
    return hmac.new(key, principal.subject.encode(), hashlib.sha256).hexdigest()

