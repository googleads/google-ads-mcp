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

"""Tool for managing negative keywords across campaigns, ad groups, and shared sets."""

from collections.abc import Sequence
from enum import Enum
import logging
from typing import Any

from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException
from google.api_core.exceptions import ResourceExhausted
from mcp.types import ToolAnnotations
from typing_extensions import TypedDict

from ads_mcp import propose_and_confirm as pac
from ads_mcp.tools import criteria_mcp
from ads_mcp.tools import _criteria_helpers as helpers
import ads_mcp.utils as utils

logger = logging.getLogger(__name__)

_MAX_PREVIEW_KEYWORDS = 25


class NegativeKeywordOperation(str, Enum):
    """Supported mutate operations for negative keywords."""

    CREATE = "CREATE"
    REMOVE = "REMOVE"


class NegativeKeywordLevel(str, Enum):
    """Target level for negative keyword management."""

    CAMPAIGN = "CAMPAIGN"
    AD_GROUP = "AD_GROUP"
    SHARED_SET = "SHARED_SET"


class KeywordMatchType(str, Enum):
    """Supported match types for negative keywords."""

    EXACT = "EXACT"
    PHRASE = "PHRASE"
    BROAD = "BROAD"


class NegativeKeywordInput(TypedDict):
    """A single negative keyword specification with text and match type."""

    text: str
    match_type: KeywordMatchType


_LEVEL_CONFIGS: dict[str, dict[str, str]] = {
    NegativeKeywordLevel.CAMPAIGN.value: {
        "service": "CampaignCriterionService",
        "request": "MutateCampaignCriteriaRequest",
        "operation": "CampaignCriterionOperation",
        "mutate_method": "mutate_campaign_criteria",
        "parent_field": "campaign",
        "parent_prefix": "campaigns",
        "resource_prefix": "campaignCriteria",
        "entity_readable": "Campaign Negative Keyword",
    },
    NegativeKeywordLevel.AD_GROUP.value: {
        "service": "AdGroupCriterionService",
        "request": "MutateAdGroupCriteriaRequest",
        "operation": "AdGroupCriterionOperation",
        "mutate_method": "mutate_ad_group_criteria",
        "parent_field": "ad_group",
        "parent_prefix": "adGroups",
        "resource_prefix": "adGroupCriteria",
        "entity_readable": "Ad Group Negative Keyword",
    },
    NegativeKeywordLevel.SHARED_SET.value: {
        "service": "SharedCriterionService",
        "request": "MutateSharedCriteriaRequest",
        "operation": "SharedCriterionOperation",
        "mutate_method": "mutate_shared_criteria",
        "parent_field": "shared_set",
        "parent_prefix": "sharedSets",
        "resource_prefix": "sharedCriteria",
        "entity_readable": "Shared Set Negative Keyword",
    },
}


def _normalize_keywords(
    keywords: Sequence[NegativeKeywordInput],
) -> list[dict[str, str]]:
    """Validates and normalizes a batch of negative keyword inputs."""
    if not keywords:
        raise ToolError(
            "Error: 'keywords' must be a non-empty list for CREATE operation."
        )
    if len(keywords) > helpers.MAX_BATCH_SIZE:
        raise ToolError(
            f"Error: 'keywords' exceeds maximum batch size of "
            f"{helpers.MAX_BATCH_SIZE} items."
        )

    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    valid_match_types = set(KeywordMatchType.__members__)

    for idx, item in enumerate(keywords):
        if not isinstance(item, dict):
            raise ToolError(
                f"Error: keywords[{idx}] must be an object with 'text' and 'match_type'."
            )
        raw_text = item.get("text")
        raw_match = item.get("match_type")
        text = str(raw_text).strip() if raw_text is not None else ""
        if not text:
            raise ToolError(
                f"Error: keywords[{idx}].text must be a non-empty string."
            )
        match_upper = (
            raw_match.value
            if isinstance(raw_match, Enum)
            else (
                str(raw_match).strip().upper() if raw_match is not None else ""
            )
        )
        if match_upper not in valid_match_types:
            raise ToolError(
                f"Error: Invalid match_type '{raw_match}' at keywords[{idx}]. "
                "Must be one of: EXACT, PHRASE, BROAD."
            )
        dedup_key = (text.lower(), match_upper)
        if dedup_key in seen:
            raise ToolError(
                f"Error: Duplicate negative keyword [{match_upper}] '{text}' in 'keywords'."
            )
        seen.add(dedup_key)
        normalized.append({"text": text, "match_type": match_upper})

    return normalized


def _format_keyword_preview(keywords: Sequence[dict[str, str]]) -> str:
    """Formats a bounded human-readable summary of keywords for ChangeItem display."""
    shown = [
        f"[{kw['match_type']}] '{kw['text']}'"
        for kw in keywords[:_MAX_PREVIEW_KEYWORDS]
    ]
    summary = ", ".join(shown)
    remaining = len(keywords) - _MAX_PREVIEW_KEYWORDS
    if remaining > 0:
        summary = f"{summary} (+{remaining} more)"
    return summary


def _format_exception_detail(exc: Exception) -> str:
    if isinstance(exc, (GoogleAdsException, ResourceExhausted)):
        return utils.format_google_ads_error(exc)
    return str(exc)


def _verify_negative_keyword_shared_set(
    ga_client: Any,
    customer_id: str,
    shared_set_id: str,
) -> helpers.SharedSetInfo:
    """Verifies that a SharedSet exists and accepts negative keywords (fail-closed)."""
    try:
        info = helpers.fetch_shared_set_info(
            ga_client, customer_id, shared_set_id
        )
    except Exception as exc:
        raise ToolError(
            f"Error: Unable to verify shared set '{shared_set_id}' before mutation: "
            f"{_format_exception_detail(exc)}"
        ) from exc

    if info is None:
        raise ToolError(
            f"Error: Shared set '{shared_set_id}' was not found in customer '{customer_id}'."
        )
    if info.type_name not in helpers.NEGATIVE_KEYWORD_SHARED_SET_TYPES:
        raise ToolError(
            f"Error: Shared set '{shared_set_id}' has type '{info.type_name or 'UNKNOWN'}', "
            "which does not accept negative keywords. Expected one of: "
            "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS, NEGATIVE_KEYWORDS."
        )
    return info


def _verify_existing_criteria_are_negative_keywords(
    ga_client: Any,
    customer_id: str,
    level_upper: str,
    resource_names: Sequence[str],
) -> dict[str, helpers.ExistingCriterionInfo]:
    """Fail-closed least-privilege check ensuring REMOVE only deletes negative keywords."""
    try:
        existing_map = helpers.fetch_existing_criteria_for_remove(
            ga_client, customer_id, level_upper, resource_names
        )
    except Exception as exc:
        raise ToolError(
            "Error: Unable to verify that target criteria are negative keywords "
            f"before removal: {_format_exception_detail(exc)}"
        ) from exc

    for rn in resource_names:
        info = existing_map.get(rn)
        if info is None:
            continue
        if level_upper in (
            NegativeKeywordLevel.CAMPAIGN.value,
            NegativeKeywordLevel.AD_GROUP.value,
        ):
            if info.type_name != "KEYWORD" or info.negative is not True:
                raise ToolError(
                    f"Error: Refusing to remove '{rn}' because it is not a negative "
                    f"keyword (type={info.type_name or 'UNKNOWN'}, negative={info.negative}). "
                    "Use a dedicated targeting tool for positive or non-keyword criteria."
                )
        else:
            if (
                info.type_name != "KEYWORD"
                or info.shared_set_type
                not in helpers.NEGATIVE_KEYWORD_SHARED_SET_TYPES
            ):
                raise ToolError(
                    f"Error: Refusing to remove '{rn}' because it is not a negative "
                    f"keyword criterion (type={info.type_name or 'UNKNOWN'}, "
                    f"shared_set_type={info.shared_set_type or 'UNKNOWN'})."
                )
    return existing_map


def _collect_shared_set_blast_radius(
    ga_client: Any,
    customer_id: str,
    shared_set_info: helpers.SharedSetInfo,
) -> tuple[str, list[str], bool]:
    """Computes blast-radius summary and affected enabled campaign IDs for a SharedSet.

    Returns:
        Tuple of ``(blast_radius_summary, enabled_campaign_ids, is_account_wide_attached)``.
    """
    if shared_set_info.type_name == "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS":
        attached_rn = helpers.fetch_account_shared_set_criterion_rn(
            ga_client,
            customer_id,
            shared_set_info.id,
            "NEGATIVE_KEYWORD_LIST",
        )
        if attached_rn is None:
            return (
                "Account-level shared set is not currently attached to the account "
                "(0 ENABLED campaigns affected)",
                [],
                False,
            )
        enabled_campaigns = helpers.fetch_enabled_account_campaigns(
            ga_client, customer_id
        )
        summary = helpers.format_blast_radius(
            enabled_campaigns, account_wide=True
        )
        return summary, [c.id for c in enabled_campaigns], True

    attached_campaigns = helpers.fetch_shared_set_attached_campaigns(
        ga_client, customer_id, shared_set_info.id
    )
    enabled_campaigns = [
        c for c in attached_campaigns if c.status_name == "ENABLED"
    ]
    summary = helpers.format_blast_radius(
        enabled_campaigns, total_attached=len(attached_campaigns)
    )
    return summary, [c.id for c in enabled_campaigns], False


@criteria_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def manage_negative_keywords(
    customer_id: str | int,
    operation: NegativeKeywordOperation,
    level: NegativeKeywordLevel,
    target_id: str | int | None = None,
    keywords: list[NegativeKeywordInput] | None = None,
    criterion_ids: list[str | int] | None = None,
    criterion_resource_names: list[str] | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Manages negative keywords across Campaigns, Ad Groups, and Shared Sets.

    Supports batch `CREATE` and `REMOVE` operations (removing criteria always uses
    `operation='REMOVE'`, never UPDATE). Enforces least-privilege safety: `REMOVE`
    verifies targets are negative keywords and refuses to remove positive keywords
    or non-keyword criteria.

    Built-in Reference Guardrails (surfaced in `change_items` during `validate_only=True`):
    - **Single-word BROAD warning**: Flags any 1-word `BROAD` negative keyword.
    - **Positive-keyword conflict check**: Checks active `ENABLED` positive keywords
      in the target campaign, ad group, or attached shared-set campaigns for overlaps.
    - **Scope blast-radius disclosure**: When mutating a `SHARED_SET`, discloses the
      shared set metadata and count/names of affected `ENABLED` campaigns.

    Propose & Confirm Workflow (`validate_only` and `checksum`):
    1. Call `manage_negative_keywords` with `validate_only=True` (the default). After validation passes, the tool returns structured `change_items` (including any guardrail warnings) and a `checksum` without committing changes.
    2. Present the `change_items` and any warnings to the user and wait for explicit user approval.
    3. Only after user confirmation, call `manage_negative_keywords` with `validate_only=False` along with the exact same parameters and the `checksum` returned by the previous `validate_only=True` call.

    Args:
        customer_id: Google Ads Customer ID (digits or hyphenated, e.g. '1234567890').
        operation: The operation to perform. Must be 'CREATE' or 'REMOVE'.
        level: Where the negative keywords live. Must be 'CAMPAIGN', 'AD_GROUP', or 'SHARED_SET'.
        target_id: Numeric ID of the parent Campaign, Ad Group, or Shared Set (e.g. '456').
            Required for CREATE and for REMOVE when using `criterion_ids`.
        keywords: List of negative keyword objects (`{'text': ..., 'match_type': 'EXACT'|'PHRASE'|'BROAD'}`).
            Required for CREATE (batch up to 5,000 items).
        criterion_ids: List of numeric criterion IDs to remove (paired with `target_id`).
            Use either `criterion_ids` or `criterion_resource_names` for REMOVE.
        criterion_resource_names: List of full criterion resource names to remove
            (e.g. `['customers/1234567890/campaignCriteria/456~789']`). Optional alternative
            to `target_id` + `criterion_ids` for REMOVE.
        login_customer_id: Optional manager customer ID to use as the login-customer-id header.
        validate_only: If True (default), validates the request, runs guardrail checks, and returns proposed `change_items` and a `checksum` without committing changes. If False, requires `checksum` from a prior `validate_only=True` call to commit the mutation.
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
    if op_upper not in NegativeKeywordOperation.__members__:
        raise ToolError(
            f"Error: Invalid operation '{operation}'. Must be CREATE or REMOVE."
        )

    level_upper = (
        level.value if isinstance(level, Enum) else str(level).strip().upper()
    )
    config = _LEVEL_CONFIGS.get(level_upper)
    if not config:
        valid_levels = ", ".join(_LEVEL_CONFIGS)
        raise ToolError(
            f"Error: Invalid level '{level}'. Must be one of: {valid_levels}."
        )

    cleaned_target_id: str | None = (
        helpers.validate_numeric_id(target_id, "target_id")
        if target_id is not None
        else None
    )

    normalized_keywords: list[dict[str, str]] | None = None
    parsed_remove_targets: list[tuple[str, str, str]] = []
    parent_resource_name: str | None = None

    if op_upper == NegativeKeywordOperation.CREATE.value:
        if criterion_ids is not None or criterion_resource_names is not None:
            raise ToolError(
                "Error: 'criterion_ids' and 'criterion_resource_names' are only "
                "valid for REMOVE operations."
            )
        if not cleaned_target_id:
            raise ToolError(
                f"Error: 'target_id' is required to CREATE {level_upper} negative keywords."
            )
        if keywords is None:
            raise ToolError(
                "Error: 'keywords' is required for CREATE operation."
            )
        normalized_keywords = _normalize_keywords(keywords)
        parent_resource_name = (
            f"customers/{cleaned_customer_id}/"
            f"{config['parent_prefix']}/{cleaned_target_id}"
        )

    else:  # REMOVE
        if keywords is not None:
            raise ToolError(
                "Error: 'keywords' is only valid for CREATE operations. For REMOVE, "
                "provide 'criterion_ids' (with 'target_id') or 'criterion_resource_names'."
            )
        if criterion_ids is not None and criterion_resource_names is not None:
            raise ToolError(
                "Error: Provide either 'criterion_ids' (with 'target_id') or "
                "'criterion_resource_names', not both."
            )
        if criterion_resource_names is not None:
            parsed_remove_targets = helpers.validate_criterion_resource_names(
                criterion_resource_names,
                customer_id=cleaned_customer_id,
                resource_prefix=config["resource_prefix"],
                expected_parent_id=cleaned_target_id,
            )
        elif criterion_ids is not None:
            if not cleaned_target_id:
                raise ToolError(
                    "Error: 'target_id' is required when removing by 'criterion_ids'."
                )
            cleaned_crit_ids = helpers.validate_numeric_id_list(
                criterion_ids, "criterion_ids"
            )
            parsed_remove_targets = [
                (
                    f"customers/{cleaned_customer_id}/"
                    f"{config['resource_prefix']}/{cleaned_target_id}~{cid}",
                    cleaned_target_id,
                    cid,
                )
                for cid in cleaned_crit_ids
            ]
        else:
            raise ToolError(
                "Error: For REMOVE operation, provide either 'criterion_ids' "
                "(with 'target_id') or 'criterion_resource_names'."
            )

        if cleaned_target_id:
            parent_resource_name = (
                f"customers/{cleaned_customer_id}/"
                f"{config['parent_prefix']}/{cleaned_target_id}"
            )

    ga_client = utils.get_googleads_client(login_customer_id=login_customer_id)
    service = utils.get_googleads_service_from_client(
        ga_client, config["service"]
    )
    mutate_method = getattr(service, config["mutate_method"])
    request = ga_client.get_type(config["request"])
    request.customer_id = cleaned_customer_id
    request.validate_only = validate_only

    target_rns = [rn for rn, _, _ in parsed_remove_targets]
    entity_readable = config["entity_readable"]

    if op_upper == NegativeKeywordOperation.CREATE.value:
        assert normalized_keywords is not None
        assert parent_resource_name is not None
        match_type_enum = ga_client.get_type(
            "KeywordMatchTypeEnum"
        ).KeywordMatchType

        for kw in normalized_keywords:
            op = ga_client.get_type(config["operation"])
            criterion = op.create
            setattr(criterion, config["parent_field"], parent_resource_name)
            if level_upper != NegativeKeywordLevel.SHARED_SET.value:
                criterion.negative = True
            criterion.keyword.text = kw["text"]
            criterion.keyword.match_type = getattr(
                match_type_enum, kw["match_type"]
            )
            request.operations.append(op)

        primary_key = parent_resource_name
        change_items = pac.build_change_items(
            operation=op_upper,
            entity_readable=entity_readable,
            primary_key_readable=primary_key,
            fields={
                "Level": level_upper,
                "Target": parent_resource_name,
                "Keyword Count": len(normalized_keywords),
                "Keywords": _format_keyword_preview(normalized_keywords),
            },
        )

        # Guardrail 1A: Single-word BROAD negative keyword warning
        broad_single_words = [
            kw["text"]
            for kw in normalized_keywords
            if helpers.is_single_word_broad(kw["text"], kw["match_type"])
        ]
        if broad_single_words:
            shown = ", ".join(
                f"'{w}'"
                for w in broad_single_words[: helpers.MAX_DISPLAY_ITEMS]
            )
            extra = len(broad_single_words) - helpers.MAX_DISPLAY_ITEMS
            if extra > 0:
                shown = f"{shown} (+{extra} more)"
            change_items.append(
                pac.ChangeItem(
                    operation=op_upper,
                    entity_readable=entity_readable,
                    primary_key_readable=primary_key,
                    field_readable="Warning: Single-Word BROAD Negative",
                    value_readable=(
                        f"Single-word BROAD negative keyword(s) ({shown}) block all "
                        "queries containing that word in any order. Consider PHRASE "
                        "or EXACT match unless broad blocking is intended."
                    ),
                )
            )
    else:
        for rn in target_rns:
            op = ga_client.get_type(config["operation"])
            op.remove = rn
            request.operations.append(op)

        primary_key = parent_resource_name or (
            target_rns[0]
            if len(target_rns) == 1
            else f"{len(target_rns)} criteria"
        )
        preview_rns = ", ".join(target_rns[:_MAX_PREVIEW_KEYWORDS])
        if len(target_rns) > _MAX_PREVIEW_KEYWORDS:
            preview_rns = f"{preview_rns} (+{len(target_rns) - _MAX_PREVIEW_KEYWORDS} more)"
        change_items = pac.build_change_items(
            operation=op_upper,
            entity_readable=entity_readable,
            primary_key_readable=primary_key,
            fields={
                "Level": level_upper,
                "Target": parent_resource_name,
                "Removal Count": len(target_rns),
                "Criterion Resource Names": preview_rns,
            },
        )

    operation_payload = {
        "tool": "manage_negative_keywords",
        "operation": op_upper,
        "level": level_upper,
        "target_id": cleaned_target_id,
        "keywords": normalized_keywords,
        "target_resource_names": target_rns if target_rns else None,
    }

    def _validate() -> None:
        shared_set_info: helpers.SharedSetInfo | None = None
        existing_map: dict[str, helpers.ExistingCriterionInfo] = {}

        # Mandatory fail-closed least-privilege checks before mutating
        if op_upper == NegativeKeywordOperation.CREATE.value:
            if level_upper == NegativeKeywordLevel.SHARED_SET.value:
                assert cleaned_target_id is not None
                shared_set_info = _verify_negative_keyword_shared_set(
                    ga_client, cleaned_customer_id, cleaned_target_id
                )
        else:
            existing_map = _verify_existing_criteria_are_negative_keywords(
                ga_client, cleaned_customer_id, level_upper, target_rns
            )

        # Google Ads API dry-run validation
        request.validate_only = True
        mutate_method(request=request)

        # Advisory guardrail enrichment for human review in change_items
        if op_upper == NegativeKeywordOperation.CREATE.value:
            assert normalized_keywords is not None
            proposed_pairs = [
                (kw["text"], kw["match_type"]) for kw in normalized_keywords
            ]
            conflict_campaign_ids: list[str] | None = None
            conflict_ad_group_id: str | None = None
            conflict_account_wide = False

            if level_upper == NegativeKeywordLevel.CAMPAIGN.value:
                assert cleaned_target_id is not None
                conflict_campaign_ids = [cleaned_target_id]
            elif level_upper == NegativeKeywordLevel.AD_GROUP.value:
                assert cleaned_target_id is not None
                conflict_ad_group_id = cleaned_target_id
            elif (
                level_upper == NegativeKeywordLevel.SHARED_SET.value
                and shared_set_info is not None
            ):
                change_items.extend(
                    pac.build_change_items(
                        operation=op_upper,
                        entity_readable=entity_readable,
                        primary_key_readable=primary_key,
                        fields={
                            "Shared Set Name": shared_set_info.name or None,
                            "Shared Set Type": shared_set_info.type_name
                            or None,
                            "Current Shared Set Members": shared_set_info.member_count,
                        },
                    )
                )
                try:
                    blast_summary, enabled_ids, is_acct_wide = (
                        _collect_shared_set_blast_radius(
                            ga_client, cleaned_customer_id, shared_set_info
                        )
                    )
                    change_items.append(
                        pac.ChangeItem(
                            operation=op_upper,
                            entity_readable=entity_readable,
                            primary_key_readable=primary_key,
                            field_readable="Scope Blast Radius (Affected ENABLED Campaigns)",
                            value_readable=blast_summary,
                        )
                    )
                    if is_acct_wide:
                        conflict_account_wide = True
                    elif enabled_ids:
                        conflict_campaign_ids = enabled_ids
                except Exception as exc:
                    logger.warning(
                        "Unable to determine shared set blast radius for %s: %s",
                        shared_set_info.id,
                        exc,
                    )
                    change_items.append(
                        pac.ChangeItem(
                            operation=op_upper,
                            entity_readable=entity_readable,
                            primary_key_readable=primary_key,
                            field_readable="Warning: Blast Radius Check Unavailable",
                            value_readable=(
                                "Could not query affected ENABLED campaigns for "
                                f"shared set '{shared_set_info.id}': "
                                f"{_format_exception_detail(exc)}"
                            ),
                        )
                    )

            # Guardrail 1B: Positive-keyword conflict check
            if (
                conflict_campaign_ids is not None
                or conflict_ad_group_id is not None
                or conflict_account_wide
            ):
                try:
                    active_positives = helpers.fetch_active_positive_keywords(
                        ga_client,
                        cleaned_customer_id,
                        campaign_ids=conflict_campaign_ids,
                        ad_group_id=conflict_ad_group_id,
                        account_wide=conflict_account_wide,
                    )
                    conflicts = helpers.find_positive_keyword_conflicts(
                        proposed_pairs, active_positives
                    )
                    if conflicts:
                        change_items.append(
                            pac.ChangeItem(
                                operation=op_upper,
                                entity_readable=entity_readable,
                                primary_key_readable=primary_key,
                                field_readable="Warning: Positive Keyword Conflicts",
                                value_readable=helpers.format_conflict_warnings(
                                    conflicts
                                ),
                            )
                        )
                except Exception as exc:
                    logger.warning(
                        "Unable to run positive-keyword conflict check: %s", exc
                    )
                    change_items.append(
                        pac.ChangeItem(
                            operation=op_upper,
                            entity_readable=entity_readable,
                            primary_key_readable=primary_key,
                            field_readable="Warning: Positive Keyword Conflict Check Unavailable",
                            value_readable=(
                                "Could not inspect active positive keywords for "
                                f"conflicts: {_format_exception_detail(exc)}"
                            ),
                        )
                    )
        else:
            # Enrich REMOVE proposal with keyword text/match types and shared-set blast radius
            removed_descriptions: list[str] = []
            for rn in target_rns[:_MAX_PREVIEW_KEYWORDS]:
                info = existing_map.get(rn)
                if info and info.keyword_text:
                    mt = info.keyword_match_type or "UNKNOWN"
                    removed_descriptions.append(
                        f"[{mt}] '{info.keyword_text}' ({utils.extract_id(rn)})"
                    )
            if removed_descriptions:
                summary = ", ".join(removed_descriptions)
                extra = len(target_rns) - _MAX_PREVIEW_KEYWORDS
                if extra > 0:
                    summary = f"{summary} (+{extra} more)"
                change_items.append(
                    pac.ChangeItem(
                        operation=op_upper,
                        entity_readable=entity_readable,
                        primary_key_readable=primary_key,
                        field_readable="Negative Keywords Being Removed",
                        value_readable=summary,
                    )
                )

            if level_upper == NegativeKeywordLevel.SHARED_SET.value:
                unique_ss_ids = list(
                    dict.fromkeys(pid for _, pid, _ in parsed_remove_targets)
                )
                for ss_id in unique_ss_ids[: helpers.MAX_DISPLAY_ITEMS]:
                    try:
                        ss_info = helpers.fetch_shared_set_info(
                            ga_client, cleaned_customer_id, ss_id
                        )
                        if ss_info is None:
                            continue
                        blast_summary, _, _ = _collect_shared_set_blast_radius(
                            ga_client, cleaned_customer_id, ss_info
                        )
                        label = (
                            f"{ss_info.name} ({ss_info.id})"
                            if ss_info.name
                            else f"Shared Set {ss_info.id}"
                        )
                        change_items.append(
                            pac.ChangeItem(
                                operation=op_upper,
                                entity_readable=entity_readable,
                                primary_key_readable=f"customers/{cleaned_customer_id}/sharedSets/{ss_id}",
                                field_readable="Scope Blast Radius (Affected ENABLED Campaigns)",
                                value_readable=f"{label}: {blast_summary}",
                            )
                        )
                    except Exception as exc:
                        logger.warning(
                            "Unable to determine shared set blast radius on remove for %s: %s",
                            ss_id,
                            exc,
                        )
                        change_items.append(
                            pac.ChangeItem(
                                operation=op_upper,
                                entity_readable=entity_readable,
                                primary_key_readable=f"customers/{cleaned_customer_id}/sharedSets/{ss_id}",
                                field_readable="Warning: Blast Radius Check Unavailable",
                                value_readable=(
                                    "Could not query affected ENABLED campaigns for "
                                    f"shared set '{ss_id}': {_format_exception_detail(exc)}"
                                ),
                            )
                        )

    def _commit() -> str:
        # Re-run fail-closed least-privilege checks right before committing
        if op_upper == NegativeKeywordOperation.CREATE.value:
            if level_upper == NegativeKeywordLevel.SHARED_SET.value:
                assert cleaned_target_id is not None
                _verify_negative_keyword_shared_set(
                    ga_client, cleaned_customer_id, cleaned_target_id
                )
        else:
            _verify_existing_criteria_are_negative_keywords(
                ga_client, cleaned_customer_id, level_upper, target_rns
            )

        request.validate_only = False
        response = mutate_method(request=request)
        result_rns = [r.resource_name for r in response.results]
        result_ids = [utils.extract_id(rn) for rn in result_rns]
        action_past = (
            "created"
            if op_upper == NegativeKeywordOperation.CREATE.value
            else "removed"
        )
        shown_ids = ", ".join(result_ids[:_MAX_PREVIEW_KEYWORDS])
        if len(result_ids) > _MAX_PREVIEW_KEYWORDS:
            shown_ids = (
                f"{shown_ids} (+{len(result_ids) - _MAX_PREVIEW_KEYWORDS} more)"
            )
        return (
            f"Successfully {action_past} {len(result_rns)} {level_upper} "
            f"negative keyword(s). IDs: {shown_ids}"
        )

    return pac.propose_and_confirm(
        customer_id=cleaned_customer_id,
        validate_only=validate_only,
        checksum=checksum,
        operation_payload=operation_payload,
        change_items=change_items,
        validate_fn=_validate,
        commit_fn=_commit,
        error_prefix=f"Failed to {op_upper.lower()} {level_upper} negative keyword(s)",
    )
