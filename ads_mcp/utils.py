#!/usr/bin/env python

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

"""Common utilities used by the MCP server."""

from contextlib import contextmanager
from enum import Enum
import importlib.resources
import logging
import os
import re
import subprocess
from typing import Any
from unittest.mock import patch

from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.util import get_nested_attr
from google.ads.googleads.v26.errors.types.errors import GoogleAdsFailure
from google.ads.googleads.v26.services.services.google_ads_service import (
    GoogleAdsServiceClient,
)
from google.api_core.exceptions import ResourceExhausted
import google.auth
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message as PbMessage
import proto

from ads_mcp.mcp_header_interceptor import MCPHeaderInterceptor

# filename for generated field information used by search
_GAQL_FILENAME = "gaql_resources.txt"

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

# OAuth scope for the Google Ads API. Google Ads publishes a single OAuth scope;
# exposed read/write capabilities are governed by tools_config.yaml, and all
# mutate tools enforce the two-step propose-and-confirm workflow.
_ADS_SCOPE = "https://www.googleapis.com/auth/adwords"


class MutateOperation(str, Enum):
    """Enum representing common mutate operations in Google Ads."""

    CREATE = "CREATE"
    UPDATE = "UPDATE"
    REMOVE = "REMOVE"


def is_remote_oauth_mode() -> bool:
    """Returns True when the server is configured to run in remote OAuth HTTP mode."""
    return bool(
        os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_ID")
        and os.environ.get("GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET")
    )


def _format_resource_exhausted(ex: ResourceExhausted) -> str:
    """Formats a 429 error, which the client library doesn't convert."""
    lines = []
    for detail in ex.details:
        if not getattr(detail, "type_url", "").endswith(".GoogleAdsFailure"):
            continue
        for error in GoogleAdsFailure.deserialize(detail.value).errors:
            lines.append(f"Google Ads API Error: {error.message}")
            quota = error.details.quota_error_details
            if quota.rate_name:
                lines.append(f"Limit: {quota.rate_name}")
            if quota.retry_delay:
                seconds = quota.retry_delay.total_seconds()
                lines.append(f"Retry after: {seconds:.0f} seconds")
    return "\n".join(lines) or f"Google Ads API Error: {ex.message}"


def format_google_ads_error(ex: GoogleAdsException | ResourceExhausted) -> str:
    """Formats a Google Ads API error into a human-readable error message."""
    if isinstance(ex, ResourceExhausted):
        return _format_resource_exhausted(ex)
    error_msgs = [
        f"Google Ads API Error: {error.message}" for error in ex.failure.errors
    ]
    details = "\n".join(error_msgs)
    if details:
        return f"Request ID: {ex.request_id}\n{details}"
    return f"Request ID: {ex.request_id}"


@contextmanager
def prevent_stdio_inheritance():
    """Prevents child processes from inheriting the parent's stdio handles.

    Fixes a deadlock on Windows where `google.auth.default()` spawns `gcloud`
    via subprocess without redirecting stdin, causing it to inherit the
    ProactorEventLoop's overlapping I/O handles used by MCP's stdio transport.
    """
    original_popen = subprocess.Popen

    def safe_popen(*args, **kwargs):
        if kwargs.get("stdin") is None:
            kwargs["stdin"] = subprocess.DEVNULL
        return original_popen(*args, **kwargs)

    with patch("subprocess.Popen", new=safe_popen):
        yield


def _create_credentials() -> google.auth.credentials.Credentials:
    """Returns Application Default Credentials with the Google Ads scope, or the FastMCP token if found."""
    from fastmcp.server.dependencies import get_access_token
    from google.oauth2.credentials import Credentials

    token_obj = get_access_token()
    if token_obj and token_obj.token:
        # Create credentials using the access token provided by FastMCP
        return Credentials(token=token_obj.token)

    with prevent_stdio_inheritance():
        credentials, _ = google.auth.default(scopes=[_ADS_SCOPE])
    return credentials


def _get_developer_token() -> str | None:
    """Returns the developer token from the environment variable GOOGLE_ADS_DEVELOPER_TOKEN, if set."""
    return os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN")


def clean_customer_id(customer_id: str | int) -> str:
    """Cleans a customer ID by stripping non-digit characters."""
    return re.sub(r"\D", "", str(customer_id))


def get_login_customer_id(
    login_customer_id: str | int | None = None,
) -> str | None:
    """Returns login customer id, if set, from the parameter or the environment variable GOOGLE_ADS_LOGIN_CUSTOMER_ID."""
    resolved_login_customer_id = (
        login_customer_id
        if login_customer_id is not None
        else os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID")
    )
    if resolved_login_customer_id:
        return clean_customer_id(resolved_login_customer_id) or None
    return None


# Backwards-compatible alias for internal callers and existing tests.
_get_login_customer_id = get_login_customer_id


def _get_googleads_client(
    login_customer_id: str | int | None = None,
) -> GoogleAdsClient:
    args: dict[str, Any] = {
        "credentials": _create_credentials(),
        "use_proto_plus": True,
    }

    # If the developer-token is not set, avoid setting None.
    dev_token = _get_developer_token()
    if dev_token:
        args["developer_token"] = dev_token

    # If the login-customer-id is not set, avoid setting None.
    resolved_login_customer_id = _get_login_customer_id(login_customer_id)

    if resolved_login_customer_id:
        args["login_customer_id"] = resolved_login_customer_id

    return GoogleAdsClient(**args)


def get_googleads_service_from_client(
    client: GoogleAdsClient,
    service_name: str,
) -> Any:
    """Returns a Google Ads service client with the MCP telemetry header attached."""
    return client.get_service(
        service_name, interceptors=[MCPHeaderInterceptor()]
    )


def get_googleads_service(
    serviceName: str,
    login_customer_id: str | int | None = None,
) -> GoogleAdsServiceClient:
    return get_googleads_service_from_client(
        _get_googleads_client(login_customer_id=login_customer_id),
        serviceName,
    )


def get_googleads_type(typeName: str):
    return _get_googleads_client().get_type(typeName)


def get_googleads_client(
    login_customer_id: str | int | None = None,
) -> GoogleAdsClient:
    return _get_googleads_client(login_customer_id=login_customer_id)


def format_output_value(value: Any) -> Any:
    if isinstance(value, proto.Enum):
        return value.name
    elif isinstance(value, proto.Message):
        return proto.Message.to_dict(value)
    elif isinstance(value, PbMessage):
        return MessageToDict(value, preserving_proto_field_name=True)
    elif hasattr(value, "__iter__") and not isinstance(value, (str, bytes)):
        return [format_output_value(v) for v in value]
    else:
        return value


def format_output_row(row: proto.Message, attributes):
    return {
        attr: format_output_value(get_nested_attr(row, attr))
        for attr in attributes
    }


def extract_id(resource_name_or_id: str) -> str:
    """Extracts the last component (the ID) from a resource name or returns the ID as-is."""
    if "/" in resource_name_or_id:
        return resource_name_or_id.split("/")[-1]
    return resource_name_or_id


def get_gaql_resources_filepath():
    package_root = importlib.resources.files("ads_mcp")
    file_path = package_root.joinpath(_GAQL_FILENAME)
    return file_path
