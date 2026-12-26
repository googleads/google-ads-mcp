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

"""Tool for managing Shared Negative Sets and their campaign/account associations."""

from enum import Enum
import logging
from typing import Any

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException
from google.api_core.exceptions import ResourceExhausted
from mcp.types import ToolAnnotations

from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools import criteria_mcp
from ads_mcp.tools import _criteria_helpers as helpers
import ads_mcp.utils as utils

logger = logging.getLogger(__name__)

_MAX_PREVIEW_IDS = 25


class SharedNegativeSetOperation(str, Enum):
    """Supported operations for managing shared negative sets and associations."""

    CREATE = "CREATE"
    UPDATE = "UPDATE"
    REMOVE = "REMOVE"
    ATTACH_TO_CAMPAIGNS = "ATTACH_TO_CAMPAIGNS"
    DETACH_FROM_CAMPAIGNS = "DETACH_FROM_CAMPAIGNS"
    ATTACH_TO_ACCOUNT = "ATTACH_TO_ACCOUNT"
    DETACH_FROM_ACCOUNT = "DETACH_FROM_ACCOUNT"


class SharedNegativeSetType(str, Enum):
    """Supported negative exclusion SharedSet types."""

    NEGATIVE_KEYWORDS = "NEGATIVE_KEYWORDS"
    NEGATIVE_PLACEMENTS = "NEGATIVE_PLACEMENTS"
    ACCOUNT_LEVEL_NEGATIVE_KEYWORDS = "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS"


def _format_exception_detail(exc: Exception) -> str:
    if isinstance(exc, (GoogleAdsException, ResourceExhausted)):
        return utils.format_google_ads_error(exc)
    return str(exc)


def _account_criterion_type_for_shared_set(type_name: str) -> str:
    """Maps an account-attachable SharedSet type to its CustomerNegativeCriterion type."""
    if type_name == SharedNegativeSetType.ACCOUNT_LEVEL_NEGATIVE_KEYWORDS.value:
        return "NEGATIVE_KEYWORD_LIST"
    if type_name == SharedNegativeSetType.NEGATIVE_PLACEMENTS.value:
        return "PLACEMENT_LIST"
    raise ToolError(
        f"Error: Shared set type '{type_name}' cannot be attached at the account level."
    )


def _verify_shared_set_for_operation(
    ga_client: Any,
    customer_id: str,
    shared_set_id: str,
    op_upper: str,
) -> helpers.SharedSetInfo:
    """Fail-closed least-privilege check ensuring target SharedSet is an allowed negative type."""
    try:
        info = helpers.fetch_shared_set_info(
            ga_client, customer_id, shared_set_id
        )
    except Exception as exc:
        raise ToolError(
            f"Error: Unable to verify shared set '{shared_set_id}' before "
            f"{op_upper}: {_format_exception_detail(exc)}"
        ) from exc

    if info is None:
        raise ToolError(
            f"Error: Shared set '{shared_set_id}' was not found in customer '{customer_id}'."
        )

    if info.type_name not in helpers.NEGATIVE_SHARED_SET_TYPES:
        raise ToolError(
            f"Error: Refusing to {op_upper.lower()} shared set '{shared_set_id}' because "
            f"its type is '{info.type_name or 'UNKNOWN'}'. This tool only manages "
            "negative shared sets (NEGATIVE_KEYWORDS, NEGATIVE_PLACEMENTS, "
            "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS)."
        )

    if op_upper in (
        SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value,
        SharedNegativeSetOperation.DETACH_FROM_CAMPAIGNS.value,
    ):
        if (
            info.type_name
            not in helpers.CAMPAIGN_ATTACHABLE_NEGATIVE_SHARED_SET_TYPES
        ):
            suggested = (
                "ATTACH_TO_ACCOUNT"
                if op_upper
                == SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value
                else "DETACH_FROM_ACCOUNT"
            )
            raise ToolError(
                f"Error: Shared set '{shared_set_id}' has type '{info.type_name}', "
                f"which attaches at the account level rather than individual campaigns. "
                f"Use operation='{suggested}' instead."
            )

    if op_upper in (
        SharedNegativeSetOperation.ATTACH_TO_ACCOUNT.value,
        SharedNegativeSetOperation.DETACH_FROM_ACCOUNT.value,
    ):
        if (
            info.type_name
            not in helpers.ACCOUNT_ATTACHABLE_NEGATIVE_SHARED_SET_TYPES
        ):
            suggested = (
                "ATTACH_TO_CAMPAIGNS"
                if op_upper
                == SharedNegativeSetOperation.ATTACH_TO_ACCOUNT.value
                else "DETACH_FROM_CAMPAIGNS"
            )
            raise ToolError(
                f"Error: Shared set '{shared_set_id}' has type '{info.type_name}', "
                f"which attaches to individual campaigns rather than the account. "
                f"Use operation='{suggested}' (or create an "
                "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS shared set for account-wide exclusion)."
            )

    return info


def _append_existing_shared_set_blast_radius(
    change_items: list[pac.ChangeItem],
    *,
    ga_client: Any,
    customer_id: str,
    op_upper: str,
    entity_readable: str,
    primary_key: str,
    ss_info: helpers.SharedSetInfo,
) -> None:
    """Appends SharedSet metadata and affected ENABLED campaigns blast radius to change_items."""
    change_items.extend(
        pac.build_change_items(
            operation=op_upper,
            entity_readable=entity_readable,
            primary_key_readable=primary_key,
            fields={
                "Shared Set Name": (
                    ss_info.name
                    if op_upper != SharedNegativeSetOperation.UPDATE.value
                    else None
                ),
                "Shared Set Type": ss_info.type_name or None,
                "Member Count": ss_info.member_count,
            },
        )
    )

    try:
        if (
            ss_info.type_name
            == SharedNegativeSetType.ACCOUNT_LEVEL_NEGATIVE_KEYWORDS.value
        ):
            attached_rn = helpers.fetch_account_shared_set_criterion_rn(
                ga_client, customer_id, ss_info.id, "NEGATIVE_KEYWORD_LIST"
            )
            if attached_rn:
                enabled_campaigns = helpers.fetch_enabled_account_campaigns(
                    ga_client, customer_id
                )
                summary = helpers.format_blast_radius(
                    enabled_campaigns, account_wide=True
                )
            else:
                summary = (
                    "Not currently attached to the account "
                    "(0 ENABLED campaigns affected)"
                )
        else:
            attached_campaigns = helpers.fetch_shared_set_attached_campaigns(
                ga_client, customer_id, ss_info.id
            )
            enabled_campaigns = [
                c for c in attached_campaigns if c.status_name == "ENABLED"
            ]
            summary = helpers.format_blast_radius(
                enabled_campaigns, total_attached=len(attached_campaigns)
            )
            if (
                ss_info.type_name
                == SharedNegativeSetType.NEGATIVE_PLACEMENTS.value
            ):
                acct_rn = helpers.fetch_account_shared_set_criterion_rn(
                    ga_client, customer_id, ss_info.id, "PLACEMENT_LIST"
                )
                if acct_rn:
                    acct_enabled = helpers.fetch_enabled_account_campaigns(
                        ga_client, customer_id
                    )
                    summary = (
                        f"{summary}; also attached account-wide "
                        f"({helpers.format_blast_radius(acct_enabled, account_wide=True)})"
                    )

        change_items.append(
            pac.ChangeItem(
                operation=op_upper,
                entity_readable=entity_readable,
                primary_key_readable=primary_key,
                field_readable="Scope Blast Radius (Affected ENABLED Campaigns)",
                value_readable=summary,
            )
        )
    except Exception as exc:
        logger.warning(
            "Unable to compute shared set blast radius for %s: %s",
            ss_info.id,
            exc,
        )
        change_items.append(
            pac.ChangeItem(
                operation=op_upper,
                entity_readable=entity_readable,
                primary_key_readable=primary_key,
                field_readable="Warning: Blast Radius Check Unavailable",
                value_readable=(
                    f"Could not query affected ENABLED campaigns for shared set "
                    f"'{ss_info.id}': {_format_exception_detail(exc)}"
                ),
            )
        )


def _append_attach_keyword_conflicts(
    change_items: list[pac.ChangeItem],
    *,
    ga_client: Any,
    customer_id: str,
    op_upper: str,
    entity_readable: str,
    primary_key: str,
    shared_set_id: str,
    campaign_ids: list[str] | None = None,
    account_wide: bool = False,
) -> None:
    """Checks for active positive-keyword conflicts when attaching a negative keyword SharedSet."""
    try:
        ss_keywords = helpers.fetch_shared_set_keywords(
            ga_client, customer_id, shared_set_id
        )
        if not ss_keywords:
            return
        active_positives = helpers.fetch_active_positive_keywords(
            ga_client,
            customer_id,
            campaign_ids=campaign_ids,
            account_wide=account_wide,
        )
        conflicts = helpers.find_positive_keyword_conflicts(
            ss_keywords, active_positives
        )
        if conflicts:
            change_items.append(
                pac.ChangeItem(
                    operation=op_upper,
                    entity_readable=entity_readable,
                    primary_key_readable=primary_key,
                    field_readable="Warning: Positive Keyword Conflicts",
                    value_readable=helpers.format_conflict_warnings(conflicts),
                )
            )
    except Exception as exc:
        logger.warning(
            "Unable to run positive-keyword conflict check while attaching shared set %s: %s",
            shared_set_id,
            exc,
        )
        change_items.append(
            pac.ChangeItem(
                operation=op_upper,
                entity_readable=entity_readable,
                primary_key_readable=primary_key,
                field_readable="Warning: Positive Keyword Conflict Check Unavailable",
                value_readable=(
                    "Could not inspect active positive keywords for conflicts: "
                    f"{_format_exception_detail(exc)}"
                ),
            )
        )


@criteria_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def manage_shared_negative_sets(
    customer_id: str | int,
    operation: SharedNegativeSetOperation,
    name: str | None = None,
    shared_set_type: SharedNegativeSetType | None = None,
    shared_set_id: str | int | None = None,
    campaign_ids: list[str | int] | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Manages Shared Negative Sets (`SharedSet`), campaign links (`CampaignSharedSet`), and account links (`CustomerNegativeCriterion`).

    Restricts mutations strictly to negative exclusion shared sets:
    `NEGATIVE_KEYWORDS`, `NEGATIVE_PLACEMENTS`, and `ACCOUNT_LEVEL_NEGATIVE_KEYWORDS`.

    Supported operations:
    - **CREATE**: Creates a new unattached negative shared set (`name` and `shared_set_type` required).
    - **UPDATE**: Renames an existing negative shared set (`shared_set_id` and `name` required).
    - **REMOVE**: Removes an existing negative shared set (`shared_set_id` required).
    - **ATTACH_TO_CAMPAIGNS**: Batch-attaches a `NEGATIVE_KEYWORDS` or `NEGATIVE_PLACEMENTS` shared set to one or more campaigns (`shared_set_id` and `campaign_ids` required).
    - **DETACH_FROM_CAMPAIGNS**: Batch-detaches a shared set from one or more campaigns (`shared_set_id` and `campaign_ids` required).
    - **ATTACH_TO_ACCOUNT**: Attaches an `ACCOUNT_LEVEL_NEGATIVE_KEYWORDS` or `NEGATIVE_PLACEMENTS` shared set at the account level via `CustomerNegativeCriterion` (`shared_set_id` required).
    - **DETACH_FROM_ACCOUNT**: Detaches an account-level shared set (`shared_set_id` required).

    Built-in Reference Guardrails (surfaced in `change_items` during `validate_only=True`):
    - **Scope blast-radius disclosure**: Reports shared set metadata, member count, and the count/names of affected `ENABLED` campaigns (including account-wide `ENABLED` campaigns for account-level sets).
    - **Positive-keyword conflict check**: When attaching a negative keyword shared set to `ENABLED` campaigns or the account, checks for overlap with active positive keywords.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call `manage_shared_negative_sets` with `validate_only=True` (the default). After validation passes, the tool returns structured `change_items` and a `checksum` without committing changes.
    2. Present the `change_items` and any warnings to the user and wait for explicit user approval.
    3. Only after user confirmation, call `manage_shared_negative_sets` with `validate_only=False` along with the exact same parameters and the `checksum` returned by the previous `validate_only=True` call.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated, e.g. '1234567890').
        operation: Operation to perform: 'CREATE', 'UPDATE', 'REMOVE', 'ATTACH_TO_CAMPAIGNS',
            'DETACH_FROM_CAMPAIGNS', 'ATTACH_TO_ACCOUNT', or 'DETACH_FROM_ACCOUNT'.
        name: Shared set name (1-255 UTF-8 bytes). Required for CREATE and UPDATE.
        shared_set_type: Shared set type for CREATE: 'NEGATIVE_KEYWORDS', 'NEGATIVE_PLACEMENTS',
            or 'ACCOUNT_LEVEL_NEGATIVE_KEYWORDS'. Immutable after creation.
        shared_set_id: Numeric ID of the existing SharedSet (e.g. '456').
            Required for all operations except CREATE.
        campaign_ids: List of numeric Campaign IDs (up to 5,000) to attach or detach.
            Required for ATTACH_TO_CAMPAIGNS and DETACH_FROM_CAMPAIGNS.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), validates the request, runs guardrail checks, and returns proposed `change_items` and a `checksum` without mutating the account. If False, requires `checksum` from a prior `validate_only=True` call to commit the mutation.
        checksum: Checksum of the validated operation returned by a prior `validate_only=True` call. Required when `validate_only=False`.
    """
    cleaned_customer_id = utils.clean_customer_id(customer_id)
    if not cleaned_customer_id:
        raise ToolError("Error: 'customer_id' must contain digits.")

    op_upper = (
        operation.value
        if isinstance(operation, Enum)
        else str(operation).strip().upper()
    )
    if op_upper not in SharedNegativeSetOperation.__members__:
        valid_ops = ", ".join(SharedNegativeSetOperation.__members__)
        raise ToolError(
            f"Error: Invalid operation '{operation}'. Must be one of: {valid_ops}."
        )

    cleaned_name: str | None = None
    resolved_type: str | None = None
    cleaned_shared_set_id: str | None = None
    cleaned_campaign_ids: list[str] | None = None
    shared_set_rn: str | None = None

    if op_upper == SharedNegativeSetOperation.CREATE.value:
        if shared_set_id is not None or campaign_ids is not None:
            raise ToolError(
                "Error: 'shared_set_id' and 'campaign_ids' are not valid for CREATE."
            )
        if name is None:
            raise ToolError("Error: 'name' is required for CREATE operation.")
        cleaned_name = helpers.validate_shared_set_name(name)

        if shared_set_type is None:
            raise ToolError(
                "Error: 'shared_set_type' is required for CREATE operation. "
                "Must be one of: NEGATIVE_KEYWORDS, NEGATIVE_PLACEMENTS, "
                "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS."
            )
        resolved_type = (
            shared_set_type.value
            if isinstance(shared_set_type, Enum)
            else str(shared_set_type).strip().upper()
        )
        if resolved_type not in SharedNegativeSetType.__members__:
            valid_types = ", ".join(SharedNegativeSetType.__members__)
            raise ToolError(
                f"Error: Invalid shared_set_type '{shared_set_type}'. "
                f"Must be one of: {valid_types}."
            )

    elif op_upper == SharedNegativeSetOperation.UPDATE.value:
        if shared_set_type is not None:
            raise ToolError(
                "Error: 'shared_set_type' is immutable and cannot be changed with UPDATE."
            )
        if campaign_ids is not None:
            raise ToolError(
                "Error: 'campaign_ids' is not valid for UPDATE operation."
            )
        if shared_set_id is None:
            raise ToolError(
                "Error: 'shared_set_id' is required for UPDATE operation."
            )
        if name is None:
            raise ToolError("Error: 'name' is required for UPDATE operation.")
        cleaned_shared_set_id = helpers.validate_numeric_id(
            shared_set_id, "shared_set_id"
        )
        cleaned_name = helpers.validate_shared_set_name(name)
        shared_set_rn = f"customers/{cleaned_customer_id}/sharedSets/{cleaned_shared_set_id}"

    elif op_upper == SharedNegativeSetOperation.REMOVE.value:
        if (
            name is not None
            or shared_set_type is not None
            or campaign_ids is not None
        ):
            raise ToolError(
                "Error: 'name', 'shared_set_type', and 'campaign_ids' are not "
                "valid for REMOVE operation."
            )
        if shared_set_id is None:
            raise ToolError(
                "Error: 'shared_set_id' is required for REMOVE operation."
            )
        cleaned_shared_set_id = helpers.validate_numeric_id(
            shared_set_id, "shared_set_id"
        )
        shared_set_rn = f"customers/{cleaned_customer_id}/sharedSets/{cleaned_shared_set_id}"

    elif op_upper in (
        SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value,
        SharedNegativeSetOperation.DETACH_FROM_CAMPAIGNS.value,
    ):
        if name is not None or shared_set_type is not None:
            raise ToolError(
                f"Error: 'name' and 'shared_set_type' are not valid for {op_upper}."
            )
        if shared_set_id is None:
            raise ToolError(
                f"Error: 'shared_set_id' is required for {op_upper} operation."
            )
        if campaign_ids is None:
            raise ToolError(
                f"Error: 'campaign_ids' is required for {op_upper} operation."
            )
        cleaned_shared_set_id = helpers.validate_numeric_id(
            shared_set_id, "shared_set_id"
        )
        cleaned_campaign_ids = helpers.validate_numeric_id_list(
            campaign_ids, "campaign_ids"
        )
        shared_set_rn = f"customers/{cleaned_customer_id}/sharedSets/{cleaned_shared_set_id}"

    else:  # ATTACH_TO_ACCOUNT / DETACH_FROM_ACCOUNT
        if (
            name is not None
            or shared_set_type is not None
            or campaign_ids is not None
        ):
            raise ToolError(
                f"Error: 'name', 'shared_set_type', and 'campaign_ids' are not "
                f"valid for {op_upper}."
            )
        if shared_set_id is None:
            raise ToolError(
                f"Error: 'shared_set_id' is required for {op_upper} operation."
            )
        cleaned_shared_set_id = helpers.validate_numeric_id(
            shared_set_id, "shared_set_id"
        )
        shared_set_rn = f"customers/{cleaned_customer_id}/sharedSets/{cleaned_shared_set_id}"

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)

    operation_payload = {
        "tool": "manage_shared_negative_sets",
        "operation": op_upper,
        "name": cleaned_name,
        "shared_set_type": resolved_type,
        "shared_set_id": cleaned_shared_set_id,
        "campaign_ids": cleaned_campaign_ids,
    }

    entity_readable_map = {
        SharedNegativeSetOperation.CREATE.value: "Shared Negative Set",
        SharedNegativeSetOperation.UPDATE.value: "Shared Negative Set",
        SharedNegativeSetOperation.REMOVE.value: "Shared Negative Set",
        SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value: "Campaign Shared Negative Set Link",
        SharedNegativeSetOperation.DETACH_FROM_CAMPAIGNS.value: "Campaign Shared Negative Set Link",
        SharedNegativeSetOperation.ATTACH_TO_ACCOUNT.value: "Account Shared Negative Set Link",
        SharedNegativeSetOperation.DETACH_FROM_ACCOUNT.value: "Account Shared Negative Set Link",
    }
    entity_readable = entity_readable_map[op_upper]
    primary_key = shared_set_rn or cleaned_name or ""

    def _build_shared_set_request(for_validate: bool) -> tuple[Any, Any]:
        service = utils.get_googleads_service_from_client(
            ga_client, "SharedSetService"
        )
        request = ga_client.get_type("MutateSharedSetsRequest")
        request.customer_id = cleaned_customer_id
        request.validate_only = for_validate
        ss_op = ga_client.get_type("SharedSetOperation")

        if op_upper == SharedNegativeSetOperation.CREATE.value:
            assert cleaned_name is not None and resolved_type is not None
            ss_type_enum = ga_client.get_type("SharedSetTypeEnum").SharedSetType
            ss_op.create.name = cleaned_name
            ss_op.create.type_ = getattr(ss_type_enum, resolved_type)
        elif op_upper == SharedNegativeSetOperation.UPDATE.value:
            assert shared_set_rn is not None and cleaned_name is not None
            ss_op.update.resource_name = shared_set_rn
            ss_op.update.name = cleaned_name
            ss_op.update_mask.paths.append("name")
        else:  # REMOVE
            assert shared_set_rn is not None
            ss_op.remove = shared_set_rn

        request.operations.append(ss_op)
        return service, request

    def _build_campaign_shared_set_request(
        for_validate: bool,
    ) -> tuple[Any, Any]:
        assert shared_set_rn is not None and cleaned_campaign_ids is not None
        assert cleaned_shared_set_id is not None
        service = utils.get_googleads_service_from_client(
            ga_client, "CampaignSharedSetService"
        )
        request = ga_client.get_type("MutateCampaignSharedSetsRequest")
        request.customer_id = cleaned_customer_id
        request.validate_only = for_validate

        for camp_id in cleaned_campaign_ids:
            css_op = ga_client.get_type("CampaignSharedSetOperation")
            if op_upper == SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value:
                css_op.create.campaign = (
                    f"customers/{cleaned_customer_id}/campaigns/{camp_id}"
                )
                css_op.create.shared_set = shared_set_rn
            else:  # DETACH_FROM_CAMPAIGNS
                css_op.remove = (
                    f"customers/{cleaned_customer_id}/campaignSharedSets/"
                    f"{camp_id}~{cleaned_shared_set_id}"
                )
            request.operations.append(css_op)
        return service, request

    def _build_account_criterion_request(
        for_validate: bool,
        ss_info: helpers.SharedSetInfo,
    ) -> tuple[Any, Any, str | None]:
        assert shared_set_rn is not None
        service = utils.get_googleads_service_from_client(
            ga_client, "CustomerNegativeCriterionService"
        )
        request = ga_client.get_type("MutateCustomerNegativeCriteriaRequest")
        request.customer_id = cleaned_customer_id
        request.validate_only = for_validate
        cnc_op = ga_client.get_type("CustomerNegativeCriterionOperation")

        resolved_remove_rn: str | None = None
        if op_upper == SharedNegativeSetOperation.ATTACH_TO_ACCOUNT.value:
            if (
                ss_info.type_name
                == SharedNegativeSetType.ACCOUNT_LEVEL_NEGATIVE_KEYWORDS.value
            ):
                cnc_op.create.negative_keyword_list.shared_set = shared_set_rn
            else:
                cnc_op.create.placement_list.shared_set = shared_set_rn
        else:  # DETACH_FROM_ACCOUNT
            criterion_type = _account_criterion_type_for_shared_set(
                ss_info.type_name
            )
            try:
                resolved_remove_rn = (
                    helpers.fetch_account_shared_set_criterion_rn(
                        ga_client,
                        cleaned_customer_id,
                        ss_info.id,
                        criterion_type,
                    )
                )
            except Exception as exc:
                raise ToolError(
                    f"Error: Unable to look up account-level attachment for shared "
                    f"set '{ss_info.id}': {_format_exception_detail(exc)}"
                ) from exc
            if not resolved_remove_rn:
                raise ToolError(
                    f"Error: Shared set '{ss_info.id}' is not currently attached "
                    "at the account level."
                )
            cnc_op.remove = resolved_remove_rn

        request.operations.append(cnc_op)
        return service, request, resolved_remove_rn

    # Build initial ChangeItems
    campaign_ids_preview: str | None = None
    if cleaned_campaign_ids:
        shown_cids = ", ".join(cleaned_campaign_ids[:_MAX_PREVIEW_IDS])
        if len(cleaned_campaign_ids) > _MAX_PREVIEW_IDS:
            shown_cids = f"{shown_cids} (+{len(cleaned_campaign_ids) - _MAX_PREVIEW_IDS} more)"
        campaign_ids_preview = shown_cids

    change_items = pac.build_change_items(
        operation=op_upper,
        entity_readable=entity_readable,
        primary_key_readable=primary_key,
        fields={
            "Shared Set ID": cleaned_shared_set_id,
            "Shared Set Resource Name": shared_set_rn,
            "Name": cleaned_name,
            "Shared Set Type": resolved_type,
            "Target Campaign Count": (
                len(cleaned_campaign_ids) if cleaned_campaign_ids else None
            ),
            "Target Campaign IDs": campaign_ids_preview,
        },
    )

    def _validate() -> None:
        if op_upper == SharedNegativeSetOperation.CREATE.value:
            service, request = _build_shared_set_request(for_validate=True)
            service.mutate_shared_sets(request=request)
            change_items.append(
                pac.ChangeItem(
                    operation=op_upper,
                    entity_readable=entity_readable,
                    primary_key_readable=primary_key,
                    field_readable="Scope Blast Radius (Affected ENABLED Campaigns)",
                    value_readable="0 ENABLED campaigns (newly created unattached shared set)",
                )
            )
            return

        assert cleaned_shared_set_id is not None
        ss_info = _verify_shared_set_for_operation(
            ga_client, cleaned_customer_id, cleaned_shared_set_id, op_upper
        )

        if op_upper in (
            SharedNegativeSetOperation.UPDATE.value,
            SharedNegativeSetOperation.REMOVE.value,
        ):
            service, request = _build_shared_set_request(for_validate=True)
            service.mutate_shared_sets(request=request)

            if (
                op_upper == SharedNegativeSetOperation.UPDATE.value
                and ss_info.name
            ):
                for idx, item in enumerate(change_items):
                    if item.field_readable == "Name":
                        change_items[idx] = pac.ChangeItem(
                            operation=item.operation,
                            entity_readable=item.entity_readable,
                            primary_key_readable=item.primary_key_readable,
                            field_readable=item.field_readable,
                            value_readable=item.value_readable,
                            original_value_readable=ss_info.name,
                        )
                        break

            _append_existing_shared_set_blast_radius(
                change_items,
                ga_client=ga_client,
                customer_id=cleaned_customer_id,
                op_upper=op_upper,
                entity_readable=entity_readable,
                primary_key=primary_key,
                ss_info=ss_info,
            )
            if (
                op_upper == SharedNegativeSetOperation.REMOVE.value
                and ss_info.reference_count > 0
            ):
                change_items.append(
                    pac.ChangeItem(
                        operation=op_upper,
                        entity_readable=entity_readable,
                        primary_key_readable=primary_key,
                        field_readable="Warning: Shared Set In Use",
                        value_readable=(
                            f"Shared set '{ss_info.name or ss_info.id}' currently has "
                            f"{ss_info.reference_count} campaign reference(s). Detach "
                            "it from campaigns before removing if removal fails."
                        ),
                    )
                )
            return

        if op_upper in (
            SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value,
            SharedNegativeSetOperation.DETACH_FROM_CAMPAIGNS.value,
        ):
            assert cleaned_campaign_ids is not None
            service, request = _build_campaign_shared_set_request(
                for_validate=True
            )
            service.mutate_campaign_shared_sets(request=request)

            change_items.extend(
                pac.build_change_items(
                    operation=op_upper,
                    entity_readable=entity_readable,
                    primary_key_readable=primary_key,
                    fields={
                        "Shared Set Name": ss_info.name or None,
                        "Shared Set Type": ss_info.type_name or None,
                        "Member Count": ss_info.member_count,
                    },
                )
            )

            enabled_target_ids: list[str] = []
            try:
                camp_map = helpers.fetch_campaigns_by_ids(
                    ga_client, cleaned_customer_id, cleaned_campaign_ids
                )
                target_summaries = [
                    camp_map.get(
                        cid,
                        helpers.CampaignSummary(
                            id=cid, name="", status_name="UNKNOWN"
                        ),
                    )
                    for cid in cleaned_campaign_ids
                ]
                enabled_targets = [
                    c for c in target_summaries if c.status_name == "ENABLED"
                ]
                enabled_target_ids = [c.id for c in enabled_targets]
                change_items.append(
                    pac.ChangeItem(
                        operation=op_upper,
                        entity_readable=entity_readable,
                        primary_key_readable=primary_key,
                        field_readable="Scope Blast Radius (Affected ENABLED Campaigns)",
                        value_readable=helpers.format_blast_radius(
                            enabled_targets,
                            total_attached=len(target_summaries),
                            total_label="target campaigns",
                            non_enabled_label="non-enabled target campaign(s)",
                        ),
                    )
                )
            except Exception as exc:
                logger.warning(
                    "Unable to fetch campaign metadata for blast radius: %s",
                    exc,
                )
                change_items.append(
                    pac.ChangeItem(
                        operation=op_upper,
                        entity_readable=entity_readable,
                        primary_key_readable=primary_key,
                        field_readable="Warning: Blast Radius Check Unavailable",
                        value_readable=(
                            "Could not query target campaign statuses: "
                            f"{_format_exception_detail(exc)}"
                        ),
                    )
                )

            if (
                op_upper == SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value
                and ss_info.type_name
                == SharedNegativeSetType.NEGATIVE_KEYWORDS.value
                and enabled_target_ids
            ):
                _append_attach_keyword_conflicts(
                    change_items,
                    ga_client=ga_client,
                    customer_id=cleaned_customer_id,
                    op_upper=op_upper,
                    entity_readable=entity_readable,
                    primary_key=primary_key,
                    shared_set_id=ss_info.id,
                    campaign_ids=enabled_target_ids,
                )
            return

        # ATTACH_TO_ACCOUNT / DETACH_FROM_ACCOUNT
        service, request, resolved_remove_rn = _build_account_criterion_request(
            for_validate=True, ss_info=ss_info
        )
        service.mutate_customer_negative_criteria(request=request)

        change_items.extend(
            pac.build_change_items(
                operation=op_upper,
                entity_readable=entity_readable,
                primary_key_readable=primary_key,
                fields={
                    "Shared Set Name": ss_info.name or None,
                    "Shared Set Type": ss_info.type_name or None,
                    "Member Count": ss_info.member_count,
                    "Customer Negative Criterion": resolved_remove_rn,
                },
            )
        )

        enabled_account_campaigns: list[helpers.CampaignSummary] = []
        try:
            enabled_account_campaigns = helpers.fetch_enabled_account_campaigns(
                ga_client, cleaned_customer_id
            )
            change_items.append(
                pac.ChangeItem(
                    operation=op_upper,
                    entity_readable=entity_readable,
                    primary_key_readable=primary_key,
                    field_readable="Scope Blast Radius (Affected ENABLED Campaigns)",
                    value_readable=helpers.format_blast_radius(
                        enabled_account_campaigns, account_wide=True
                    ),
                )
            )
        except Exception as exc:
            logger.warning(
                "Unable to fetch account ENABLED campaigns for blast radius: %s",
                exc,
            )
            change_items.append(
                pac.ChangeItem(
                    operation=op_upper,
                    entity_readable=entity_readable,
                    primary_key_readable=primary_key,
                    field_readable="Warning: Blast Radius Check Unavailable",
                    value_readable=(
                        "Could not query account-wide ENABLED campaigns: "
                        f"{_format_exception_detail(exc)}"
                    ),
                )
            )

        if (
            op_upper == SharedNegativeSetOperation.ATTACH_TO_ACCOUNT.value
            and ss_info.type_name
            == SharedNegativeSetType.ACCOUNT_LEVEL_NEGATIVE_KEYWORDS.value
            and enabled_account_campaigns
        ):
            _append_attach_keyword_conflicts(
                change_items,
                ga_client=ga_client,
                customer_id=cleaned_customer_id,
                op_upper=op_upper,
                entity_readable=entity_readable,
                primary_key=primary_key,
                shared_set_id=ss_info.id,
                account_wide=True,
            )

    def _commit() -> str:
        if op_upper == SharedNegativeSetOperation.CREATE.value:
            service, request = _build_shared_set_request(for_validate=False)
            response = service.mutate_shared_sets(request=request)
            res_id = utils.extract_id(response.results[0].resource_name)
            return (
                f"Successfully created shared negative set ({resolved_type}). "
                f"ID: {res_id}"
            )

        assert cleaned_shared_set_id is not None
        ss_info = _verify_shared_set_for_operation(
            ga_client, cleaned_customer_id, cleaned_shared_set_id, op_upper
        )

        if op_upper in (
            SharedNegativeSetOperation.UPDATE.value,
            SharedNegativeSetOperation.REMOVE.value,
        ):
            service, request = _build_shared_set_request(for_validate=False)
            response = service.mutate_shared_sets(request=request)
            res_id = utils.extract_id(response.results[0].resource_name)
            action_past = (
                "updated"
                if op_upper == SharedNegativeSetOperation.UPDATE.value
                else "removed"
            )
            return (
                f"Successfully {action_past} shared negative set. ID: {res_id}"
            )

        if op_upper in (
            SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value,
            SharedNegativeSetOperation.DETACH_FROM_CAMPAIGNS.value,
        ):
            service, request = _build_campaign_shared_set_request(
                for_validate=False
            )
            response = service.mutate_campaign_shared_sets(request=request)
            result_ids = [
                utils.extract_id(r.resource_name) for r in response.results
            ]
            shown_ids = ", ".join(result_ids[:_MAX_PREVIEW_IDS])
            if len(result_ids) > _MAX_PREVIEW_IDS:
                shown_ids = (
                    f"{shown_ids} (+{len(result_ids) - _MAX_PREVIEW_IDS} more)"
                )
            if op_upper == SharedNegativeSetOperation.ATTACH_TO_CAMPAIGNS.value:
                return (
                    f"Successfully attached shared negative set {cleaned_shared_set_id} "
                    f"to {len(result_ids)} campaign(s). Resource IDs: {shown_ids}"
                )
            return (
                f"Successfully detached shared negative set {cleaned_shared_set_id} "
                f"from {len(result_ids)} campaign(s). Resource IDs: {shown_ids}"
            )

        # ATTACH_TO_ACCOUNT / DETACH_FROM_ACCOUNT
        service, request, _ = _build_account_criterion_request(
            for_validate=False, ss_info=ss_info
        )
        response = service.mutate_customer_negative_criteria(request=request)
        res_id = utils.extract_id(response.results[0].resource_name)
        if op_upper == SharedNegativeSetOperation.ATTACH_TO_ACCOUNT.value:
            return (
                f"Successfully attached shared negative set {cleaned_shared_set_id} "
                f"at the account level. CustomerNegativeCriterion ID: {res_id}"
            )
        return (
            f"Successfully detached shared negative set {cleaned_shared_set_id} "
            f"from the account level. Removed CustomerNegativeCriterion ID: {res_id}"
        )

    return pac.propose_and_confirm(
        customer_id=cleaned_customer_id,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix=f"Failed to {op_upper.lower().replace('_', ' ')} shared negative set",
    )
