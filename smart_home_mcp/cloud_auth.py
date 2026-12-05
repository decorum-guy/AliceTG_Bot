"""Owner-only GitHub sign-in for the optional cloud MCP route."""
from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from key_value.aio.stores.filetree import FileTreeStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.provider import AuthorizeError, TokenError

CLOUD_PATH = "/cloud/mcp"
READ_SCOPE = "read:user"
UPDATE_SCOPE = "samsung:install"
_granted_scopes: ContextVar[tuple[str, ...]] = ContextVar("smart_home_oauth_grant", default=())
CALLBACK_PATH = "/auth/callback"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource" + CLOUD_PATH
CLIENT_CALLBACKS = (
    "https://chatgpt.com/connector/oauth/*",
    "https://chatgpt.com/connector_platform_oauth_redirect",
)
CONFIG_KEYS = (
    "SMART_HOME_OAUTH_GITHUB_CLIENT_ID", "SMART_HOME_OAUTH_GITHUB_CLIENT_SECRET",
    "SMART_HOME_OAUTH_GITHUB_OWNER_ID", "SMART_HOME_OAUTH_SIGNING_KEY",
    "SMART_HOME_OAUTH_STORAGE_KEY",
)


class OwnerGitHubVerifier(GitHubTokenVerifier):
    def __init__(self, owner_id: str):
        super().__init__(required_scopes=[READ_SCOPE], cache_ttl_seconds=30, max_cache_size=16)
        self.owner_id = owner_id

    async def verify_token(self, token: str):
        identified = await super().verify_token(token)
        if identified is None or (identified.claims or {}).get("sub") != self.owner_id:
            return None
        if set(identified.scopes) != {READ_SCOPE}:
            return None
        return identified


class CloudOAuth(OAuthProxy):
    def __init__(self, *, origin, client_id, client_secret, verifier, signing_key, storage, enable_update=False):
        self.allowed_scopes = {READ_SCOPE, UPDATE_SCOPE} if enable_update else {READ_SCOPE}
        super().__init__(
            upstream_authorization_endpoint="https://github.com/login/oauth/authorize",
            upstream_token_endpoint="https://github.com/login/oauth/access_token",
            upstream_client_id=client_id, upstream_client_secret=client_secret,
            token_endpoint_auth_method="client_secret_post",
            token_verifier=verifier, base_url=origin, redirect_path=CALLBACK_PATH,
            allowed_client_redirect_uris=list(CLIENT_CALLBACKS), valid_scopes=[READ_SCOPE],
            forward_pkce=True, forward_resource=False,
            extra_authorize_params={"allow_signup": "false", "scope": READ_SCOPE},
            client_storage=storage, jwt_signing_key=signing_key.encode("ascii"),
            fastmcp_access_token_expiry_seconds=7 * 86400, enable_cimd=False,
        )
        # DCR defaults to read-only even when the authorization server can
        # advertise and accept a separate, explicitly requested update scope.
        self.client_registration_options.valid_scopes = sorted(self.allowed_scopes)
        self.owner_verifier = verifier
        self.resource = origin + CLOUD_PATH
        self.challenge = f'Bearer resource_metadata="{origin}{RESOURCE_METADATA_PATH}", scope="{READ_SCOPE}"'

    async def authorize(self, client, params):
        if params.resource is not None and str(params.resource) != self.resource:
            raise AuthorizeError("invalid_request", "Resource does not match the MCP endpoint.")
        scopes = set(params.scopes or ())
        if READ_SCOPE not in scopes or not scopes.issubset(self.allowed_scopes):
            raise AuthorizeError("invalid_scope", "Request the read scope and any explicitly enabled capability.")
        return await super().authorize(client, params)

    async def exchange_authorization_code(self, client, authorization_code):
        scopes = tuple(authorization_code.scopes)
        if READ_SCOPE not in scopes or not set(scopes).issubset(self.allowed_scopes):
            raise TokenError("invalid_scope", "This grant has an unavailable scope.")
        reset = _granted_scopes.set(scopes)
        try:
            return await super().exchange_authorization_code(client, authorization_code)
        finally:
            _granted_scopes.reset(reset)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        if READ_SCOPE not in scopes or not set(scopes).issubset(self.allowed_scopes & set(refresh_token.scopes)):
            raise TokenError("invalid_scope", "A refresh cannot add an update capability.")
        reset = _granted_scopes.set(tuple(scopes))
        try:
            return await super().exchange_refresh_token(client, refresh_token, scopes)
        finally:
            _granted_scopes.reset(reset)

    def _prepare_scopes_for_token_exchange(self, scopes):
        return [READ_SCOPE]

    def _prepare_scopes_for_upstream_refresh(self, scopes):
        return [READ_SCOPE]

    def _translate_scopes_from_idp(self, scopes):
        owner_grant = _granted_scopes.get() or (READ_SCOPE,)
        # The provider grants its identity scope. MCP capability comes only from
        # the authenticated client's consent-bound grant, never from GitHub.
        if set(scopes) not in ({READ_SCOPE}, set(owner_grant)):
            raise TokenError("invalid_scope", "The identity provider did not grant the required scope.")
        return list(owner_grant)

    async def _extract_upstream_claims(self, idp_tokens):
        owner = await self.owner_verifier.verify_token(idp_tokens["access_token"])
        if owner is None:
            raise TokenError("invalid_grant", "This connection is restricted to the configured owner.")
        return {"sub": self.owner_verifier.owner_id}

    async def identity(self, token: bytes) -> str:
        try:
            wire_token = token.decode("ascii")
            claims = self.jwt_issuer.verify_token(wire_token)
        except Exception:
            return "none"
        # Both the grant issued for this resource and the current GitHub identity
        # must authorize the read. The proxy also checks the stored, revocable JTI.
        scopes = set(claims.get("scope", "").split())
        if READ_SCOPE not in scopes or not scopes.issubset(self.allowed_scopes):
            return "none"
        if (claims.get("upstream_claims") or {}).get("sub") != self.owner_verifier.owner_id:
            return "none"
        if await self.verify_token(wire_token) is None:
            return "none"
        return "samsung_update" if UPDATE_SCOPE in scopes else "cloud"


def load_cloud_oauth(runtime, *, enable_update=False):
    values = tuple(runtime.environment.get(key, "") for key in CONFIG_KEYS)
    if not any(values):
        return None
    client_id, secret, owner_id, signing_key, storage_key = values
    if (
        not all(value and value.isascii() and not any(char.isspace() for char in value) for value in values)
        or not owner_id.isdecimal() or int(owner_id) < 1
        or len(signing_key) < 43 or len(set((secret, signing_key, storage_key))) != 3
        or not runtime.public_url or runtime.config.enable_actions
    ):
        raise ValueError("Cloud MCP requires complete owner OAuth configuration and a read-only gateway")
    parsed = urlsplit(runtime.public_url)
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    state_dir = Path(runtime.state_dir) / "oauth"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    storage = FernetEncryptionWrapper(FileTreeStore(data_directory=state_dir), fernet=Fernet(storage_key.encode("ascii")))
    return CloudOAuth(
        origin=origin, client_id=client_id, client_secret=secret,
        verifier=OwnerGitHubVerifier(owner_id), signing_key=signing_key, storage=storage,
        enable_update=enable_update,
    )
