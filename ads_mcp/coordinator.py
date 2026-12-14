# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Module declaring the singleton MCP instance.

The singleton allows other modules to register their tools with the same MCP
server using `@mcp.tool` annotations, thereby 'coordinating' the bootstrapping
of the server.
"""

from contextlib import contextmanager
import logging
import os
from typing import Any
from urllib.parse import unquote, urlparse
import fastmcp
from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider
from fastmcp_tasks import TasksExtension
from ads_mcp.audit import AuditMiddleware
from ads_mcp.auth_storage import (
    create_audit_storage,
    create_client_storage,
    get_audit_storage_ttl,
)

logger = logging.getLogger(__name__)

ALLOWED_REDIRECT_URIS_ENV_VAR = "GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"
ALLOW_ALL_REDIRECT_URIS_WILDCARD = "*"
DEFAULT_ALLOWED_REDIRECT_URIS: tuple[str, ...] = (
    "http://localhost:*",
    "http://127.0.0.1:*",
    "http://[::1]:*",
)
_UNSAFE_REDIRECT_URI_SCHEMES = frozenset(
    {"javascript", "data", "file", "vbscript"}
)

_CLIENT_ID = os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_ID")
_CLIENT_SECRET = os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET")
_BASE_URL = os.environ.get("GOOGLE_ADS_MCP_BASE_URL", "http://localhost:8080")
_JWT_SIGNING_KEY = os.environ.get("GOOGLE_ADS_MCP_JWT_SIGNING_KEY")


def _validate_redirect_uri_pattern(pattern: str) -> None:
    """Validates a single client redirect URI pattern at startup."""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in pattern):
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: patterns must not contain "
            "whitespace or control characters (separate multiple patterns "
            "with commas)."
        )

    if "#" in pattern:
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: redirect URIs must not contain "
            "a fragment ('#')."
        )

    try:
        parsed = urlparse(pattern)
    except ValueError as exc:
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: {exc}"
        ) from exc

    scheme = parsed.scheme.lower()
    if not scheme:
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: scheme is required "
            "(for example, 'https://client.example/callback' or "
            "'http://localhost:*')."
        )

    if scheme in _UNSAFE_REDIRECT_URI_SCHEMES:
        raise ValueError(
            f"Unsafe redirect URI scheme {scheme!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: {pattern!r}."
        )

    if scheme in ("http", "https"):
        if not pattern.lower().startswith(f"{scheme}://") or not parsed.netloc:
            raise ValueError(
                f"Invalid redirect URI pattern {pattern!r} in "
                f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: '{scheme}' patterns must "
                "include a host (for example, "
                f"'{scheme}://example.com/callback')."
            )
    elif not parsed.netloc and not parsed.path.startswith("/"):
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: pattern must include a full "
            "URI scheme and authority or absolute path."
        )

    for candidate_path in (parsed.path, unquote(parsed.path)):
        if any(seg in (".", "..") for seg in candidate_path.split("/")):
            raise ValueError(
                f"Invalid redirect URI pattern {pattern!r} in "
                f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: dot-segments ('.' or '..') "
                "are not permitted in redirect URI paths."
            )

    netloc = parsed.netloc
    if not netloc:
        return

    if "@" in netloc:
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: userinfo ('@') is not permitted."
        )

    if "\\" in netloc:
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: backslashes are not permitted "
            "in the authority."
        )

    port: str | None = None
    if netloc.startswith("["):
        bracket_end = netloc.find("]")
        if bracket_end == -1:
            raise ValueError(
                f"Invalid redirect URI pattern {pattern!r} in "
                f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: unclosed IPv6 bracket."
            )
        host = netloc[1:bracket_end]
        rest = netloc[bracket_end + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise ValueError(
                    f"Invalid redirect URI pattern {pattern!r} in "
                    f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: invalid authority "
                    f"{netloc!r}."
                )
            port = rest[1:]
    elif ":" in netloc:
        host, port = netloc.rsplit(":", 1)
        if ":" in host:
            raise ValueError(
                f"Invalid redirect URI pattern {pattern!r} in "
                f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: IPv6 hosts must be enclosed "
                "in brackets (for example, 'http://[::1]:*')."
            )
    else:
        host = netloc

    if not host:
        raise ValueError(
            f"Invalid redirect URI pattern {pattern!r} in "
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: host must not be empty."
        )

    if "*" in host:
        suffix = host[2:] if host.startswith("*.") else ""
        if (
            not host.startswith("*.")
            or not suffix
            or "*" in suffix
            or suffix.startswith(".")
            or suffix.endswith(".")
        ):
            raise ValueError(
                f"Invalid wildcard host {host!r} in "
                f"{ALLOWED_REDIRECT_URIS_ENV_VAR}: only leading subdomain "
                "wildcards ('*.example.com') are supported; use '*' alone to "
                "explicitly allow any redirect URI."
            )

    if port is not None and port != "*":
        if (
            not port.isascii()
            or not port.isdigit()
            or not (1 <= int(port) <= 65535)
        ):
            raise ValueError(
                f"Invalid port {port!r} in redirect URI pattern {pattern!r} "
                f"in {ALLOWED_REDIRECT_URIS_ENV_VAR}: port must be '*' or an "
                "integer between 1 and 65535."
            )


def get_allowed_client_redirect_uris() -> list[str] | None:
    """Resolves allowed OAuth client redirect URI patterns from the environment.

    Reads ``GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS`` as a comma-separated list of
    redirect URI patterns for FastMCP's ``GoogleProvider``.

    - When unset or blank, defaults to loopback-only patterns
      (``http://localhost:*``, ``http://127.0.0.1:*``, ``http://[::1]:*``) so
      unconfigured deployments fail closed against external redirect URIs.
    - When set to ``*``, explicitly disables redirect URI allowlist filtering
      (returning ``None``) and logs a security warning.
    - Otherwise validates each pattern and returns the deduplicated list.
    """
    raw_value = os.environ.get(ALLOWED_REDIRECT_URIS_ENV_VAR)
    if raw_value is None or not raw_value.strip():
        logger.info(
            "%s is not set; restricting OAuth client redirect URIs to "
            "loopback addresses (%s). Set %s to allow remote or "
            "custom-scheme MCP clients.",
            ALLOWED_REDIRECT_URIS_ENV_VAR,
            ", ".join(DEFAULT_ALLOWED_REDIRECT_URIS),
            ALLOWED_REDIRECT_URIS_ENV_VAR,
        )
        return list(DEFAULT_ALLOWED_REDIRECT_URIS)

    patterns = list(
        dict.fromkeys(
            entry.strip() for entry in raw_value.split(",") if entry.strip()
        )
    )
    if not patterns:
        raise ValueError(
            f"{ALLOWED_REDIRECT_URIS_ENV_VAR} must contain at least one "
            "redirect URI pattern or '*'."
        )

    if ALLOW_ALL_REDIRECT_URIS_WILDCARD in patterns:
        if len(patterns) > 1:
            raise ValueError(
                f"Wildcard '{ALLOW_ALL_REDIRECT_URIS_WILDCARD}' in "
                f"{ALLOWED_REDIRECT_URIS_ENV_VAR} cannot be combined with "
                "other patterns; use '*' alone to explicitly allow any client "
                "redirect URI."
            )
        logger.warning(
            "%s is set to '%s'; accepting any client redirect URI during "
            "OAuth registration and authorization. This weakens protection "
            "against redirect-URI phishing and is not recommended for "
            "production deployments.",
            ALLOWED_REDIRECT_URIS_ENV_VAR,
            ALLOW_ALL_REDIRECT_URIS_WILDCARD,
        )
        return None

    for pattern in patterns:
        _validate_redirect_uri_pattern(pattern)

    logger.info(
        "Configured %d allowed OAuth client redirect URI pattern(s) from %s.",
        len(patterns),
        ALLOWED_REDIRECT_URIS_ENV_VAR,
    )
    return patterns


@contextmanager
def _default_subscriptions_listen_disabled():
    """Disables FastMCP's subscriptions/listen unless explicitly configured.

    Google Ads MCP exposes a static tool and resource catalog and never
    publishes change notifications, so holding open `subscriptions/listen`
    streams is unnecessary and keeps request-billed serverless instances
    (such as Cloud Run) active until timeout. Callers that need
    `subscriptions/listen` can opt in via FastMCP's native
    `FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN=true` environment variable or
    `fastmcp.settings.enable_subscriptions_listen`.
    """
    settings = fastmcp.settings
    previous_value = settings.enable_subscriptions_listen
    if "enable_subscriptions_listen" in settings.model_fields_set:
        yield
        return

    env_settings = type(settings)()
    effective_value = (
        env_settings.enable_subscriptions_listen
        if "enable_subscriptions_listen" in env_settings.model_fields_set
        else False
    )
    settings.enable_subscriptions_listen = effective_value
    try:
        yield
    finally:
        settings.enable_subscriptions_listen = previous_value
        settings.model_fields_set.discard("enable_subscriptions_listen")


with _default_subscriptions_listen_disabled():
    if _CLIENT_ID and _CLIENT_SECRET:
        client_storage = create_client_storage()
        allowed_redirect_uris = get_allowed_client_redirect_uris()
        provider_kwargs: dict[str, Any] = {
            "client_id": _CLIENT_ID,
            "client_secret": _CLIENT_SECRET,
            "base_url": _BASE_URL,
            "required_scopes": [
                "openid",
                "https://www.googleapis.com/auth/userinfo.email",
                "https://www.googleapis.com/auth/userinfo.profile",
                "https://www.googleapis.com/auth/adwords",
            ],
            "allowed_client_redirect_uris": allowed_redirect_uris,
        }
        if _JWT_SIGNING_KEY:
            provider_kwargs["jwt_signing_key"] = _JWT_SIGNING_KEY
        if client_storage is not None:
            provider_kwargs["client_storage"] = client_storage

        auth = GoogleProvider(**provider_kwargs)
        mcp = FastMCP("Google Ads Server", auth=auth)
    else:
        mcp = FastMCP("Google Ads Server")

mcp.add_extension(TasksExtension())
mcp.add_middleware(
    AuditMiddleware(
        storage=create_audit_storage(),
        ttl=get_audit_storage_ttl(),
        server=mcp,
    )
)


def initialize_and_mount_tools(parent_mcp: FastMCP) -> None:
    """Loads the tools configuration and dynamically mounts the tools sub-servers."""
    from ads_mcp.config import ToolsConfig
    import importlib
    import pkgutil
    import ads_mcp.tools as tools_pkg

    # Map of category name -> FastMCP sub-server
    sub_servers = {}

    # Discover and dynamically load all tool modules
    for _, module_name, _ in pkgutil.iter_modules(tools_pkg.__path__):
        full_module_name = f"ads_mcp.tools.{module_name}"
        module = importlib.import_module(full_module_name)

        # Find any FastMCP instances defined in the module
        for attr_name in dir(module):
            attr_val = getattr(module, attr_name)
            if isinstance(attr_val, FastMCP):
                category = attr_val.name
                if (
                    category in sub_servers
                    and sub_servers[category] is not attr_val
                ):
                    raise ValueError(
                        f"Conflicting FastMCP sub-servers registered for category '{category}'."
                    )
                sub_servers[category] = attr_val

    config = ToolsConfig.load()

    for category, sub_mcp in sub_servers.items():
        if not config.is_namespace_enabled(category):
            continue

        # Filter disabled tools inside the sub-server before mounting
        tool_names = []
        for key, val in sub_mcp.local_provider._components.items():
            if key.startswith("tool:"):
                tool_names.append(val.name)

        for name in tool_names:
            if not config.is_tool_enabled(category, name):
                sub_mcp.local_provider.remove_tool(name)

        # Determine prefix/namespace
        namespace_prefix = config.get_namespace_prefix(category)

        # Instrument background-task tools on this sub-server for worker auditing
        for mw in parent_mcp.middleware:
            if isinstance(mw, AuditMiddleware):
                mw.instrument_server(sub_mcp, namespace=namespace_prefix)

        # Mount the sub-server
        parent_mcp.mount(sub_mcp, namespace=namespace_prefix or None)


# Automatically initialize and mount tools upon import
with _default_subscriptions_listen_disabled():
    initialize_and_mount_tools(mcp)
