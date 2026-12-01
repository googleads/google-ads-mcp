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
import os
from typing import Any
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

_CLIENT_ID = os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_ID")
_CLIENT_SECRET = os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET")
_BASE_URL = os.environ.get("GOOGLE_ADS_MCP_BASE_URL", "http://localhost:8080")
_JWT_SIGNING_KEY = os.environ.get("GOOGLE_ADS_MCP_JWT_SIGNING_KEY")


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
