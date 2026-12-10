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

"""Shared validation, GAQL inspection, and guardrail helpers for criteria tools."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
import re
from typing import Any

from fastmcp.exceptions import ToolError

import ads_mcp.utils as utils

# Google Ads API enforces a 5,000-operation ceiling per Mutate*Request.
MAX_BATCH_SIZE = 5000
MAX_DISPLAY_ITEMS = 10
GAQL_IN_CHUNK_SIZE = 200
MAX_CONFLICT_CAMPAIGN_IDS = 50
MAX_SHARED_SET_NAME_BYTES = 255

_NUMERIC_ID_RE = re.compile(r"^\d+$")

NEGATIVE_SHARED_SET_TYPES: frozenset[str] = frozenset(
    {
        "NEGATIVE_KEYWORDS",
        "NEGATIVE_PLACEMENTS",
        "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
    }
)
NEGATIVE_KEYWORD_SHARED_SET_TYPES: frozenset[str] = frozenset(
    {
        "NEGATIVE_KEYWORDS",
        "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
    }
)
CAMPAIGN_ATTACHABLE_NEGATIVE_SHARED_SET_TYPES: frozenset[str] = frozenset(
    {
        "NEGATIVE_KEYWORDS",
        "NEGATIVE_PLACEMENTS",
    }
)
ACCOUNT_ATTACHABLE_NEGATIVE_SHARED_SET_TYPES: frozenset[str] = frozenset(
    {
        "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
        "NEGATIVE_PLACEMENTS",
    }
)
_ALLOWED_ACCOUNT_CRITERION_TYPES: frozenset[str] = frozenset(
    {
        "NEGATIVE_KEYWORD_LIST",
        "PLACEMENT_LIST",
    }
)


@dataclass(frozen=True)
class SharedSetInfo:
    """Summary metadata for a Google Ads SharedSet."""

    id: str
    name: str
    type_name: str
    status_name: str
    member_count: int
    reference_count: int


@dataclass(frozen=True)
class CampaignSummary:
    """Compact summary of a campaign for blast-radius disclosure."""

    id: str
    name: str
    status_name: str


@dataclass(frozen=True)
class ActiveKeyword:
    """An active positive keyword discovered during conflict checks."""

    text: str
    match_type: str
    ad_group_id: str = ""
    ad_group_name: str = ""
    campaign_id: str = ""
    campaign_name: str = ""


@dataclass(frozen=True)
class KeywordConflict:
    """A proposed negative keyword that blocks one or more active positive keywords."""

    negative_text: str
    negative_match_type: str
    blocked_positives: tuple[ActiveKeyword, ...]


@dataclass(frozen=True)
class ExistingCriterionInfo:
    """Metadata about an existing criterion fetched prior to REMOVE."""

    resource_name: str
    type_name: str
    negative: bool | None
    keyword_text: str | None
    keyword_match_type: str | None
    shared_set_type: str | None = None


def enum_name(value: Any) -> str:
    """Extracts the uppercase enum name from proto-plus enums, Enum values, or strings."""
    if value is None:
        return ""
    if isinstance(value, Enum):
        return str(value.name).upper()
    name_attr = getattr(value, "name", None)
    if isinstance(name_attr, str) and name_attr:
        return name_attr.upper()
    return str(value).strip().upper()


def validate_numeric_id(value: str | int, field_name: str) -> str:
    """Validates that an entity ID consists solely of ASCII digits.

    Rejects booleans, empty strings, composite IDs, and arbitrary characters to
    prevent malformed resource names and GAQL injection.
    """
    if isinstance(value, bool):
        raise ToolError(
            f"Error: '{field_name}' must be a numeric ID string or integer, not a boolean."
        )
    cleaned = str(value).strip()
    if not cleaned or not _NUMERIC_ID_RE.fullmatch(cleaned):
        if "~" in cleaned:
            raise ToolError(
                f"Error: '{field_name}' value '{value}' must be a single numeric ID "
                "without '~' (pass full resource names via 'criterion_resource_names' instead)."
            )
        raise ToolError(
            f"Error: '{field_name}' value '{value}' must contain only digits."
        )
    return cleaned


def validate_numeric_id_list(
    values: Sequence[str | int],
    field_name: str,
) -> list[str]:
    """Validates a non-empty, duplicate-free list of strictly numeric IDs."""
    if not values:
        raise ToolError(f"Error: '{field_name}' must be a non-empty list.")
    if len(values) > MAX_BATCH_SIZE:
        raise ToolError(
            f"Error: '{field_name}' exceeds maximum batch size of {MAX_BATCH_SIZE} items."
        )

    cleaned_ids: list[str] = []
    seen: set[str] = set()
    for item in values:
        cleaned = validate_numeric_id(item, field_name)
        if cleaned in seen:
            raise ToolError(
                f"Error: Duplicate ID '{cleaned}' in '{field_name}'."
            )
        seen.add(cleaned)
        cleaned_ids.append(cleaned)
    return cleaned_ids


def validate_criterion_resource_names(
    values: Sequence[str],
    customer_id: str,
    resource_prefix: str,
    expected_parent_id: str | None = None,
) -> list[tuple[str, str, str]]:
    """Validates composite criterion resource names for a customer and level prefix.

    Returns:
        List of ``(resource_name, parent_id, criterion_id)`` tuples.
    """
    if not values:
        raise ToolError(
            "Error: 'criterion_resource_names' must be a non-empty list."
        )
    if len(values) > MAX_BATCH_SIZE:
        raise ToolError(
            f"Error: 'criterion_resource_names' exceeds maximum batch size of {MAX_BATCH_SIZE} items."
        )

    pattern = re.compile(
        rf"^customers/{re.escape(customer_id)}/{re.escape(resource_prefix)}/(\d+)~(\d+)$"
    )
    parsed: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for raw in values:
        rn = str(raw).strip()
        match = pattern.fullmatch(rn)
        if not match:
            raise ToolError(
                f"Error: Invalid criterion resource name '{raw}'. Expected format "
                f"'customers/{customer_id}/{resource_prefix}/{{parent_id}}~{{criterion_id}}'."
            )
        parent_id, criterion_id = match.group(1), match.group(2)
        if expected_parent_id is not None and parent_id != expected_parent_id:
            raise ToolError(
                f"Error: Resource name '{rn}' belongs to parent ID '{parent_id}', "
                f"which does not match target_id '{expected_parent_id}'."
            )
        if rn in seen:
            raise ToolError(
                f"Error: Duplicate resource name '{rn}' in 'criterion_resource_names'."
            )
        seen.add(rn)
        parsed.append((rn, parent_id, criterion_id))
    return parsed


def validate_shared_set_name(name: str) -> str:
    """Validates a SharedSet name (non-empty and <= 255 UTF-8 bytes)."""
    cleaned = name.strip()
    if not cleaned:
        raise ToolError("Error: 'name' must be a non-empty string.")
    if len(cleaned.encode("utf-8")) > MAX_SHARED_SET_NAME_BYTES:
        raise ToolError(
            f"Error: 'name' exceeds the Google Ads limit of {MAX_SHARED_SET_NAME_BYTES} UTF-8 bytes."
        )
    return cleaned


def _chunks(items: Sequence[str], size: int) -> list[Sequence[str]]:
    """Splits a sequence into bounded chunks."""
    return [items[i : i + size] for i in range(0, len(items), size)]


def run_gaql_query(ga_client: Any, customer_id: str, query: str) -> list[Any]:
    """Executes a GAQL search_stream query using an existing GoogleAdsClient."""
    ga_service = utils.get_googleads_service_from_client(
        ga_client, "GoogleAdsService"
    )
    rows: list[Any] = []
    for batch in ga_service.search_stream(customer_id=customer_id, query=query):
        rows.extend(batch.results)
    return rows


def fetch_shared_set_info(
    ga_client: Any,
    customer_id: str,
    shared_set_id: str,
) -> SharedSetInfo | None:
    """Fetches SharedSet metadata for the validated numeric shared_set_id."""
    safe_id = validate_numeric_id(shared_set_id, "shared_set_id")
    query = (
        "SELECT shared_set.id, shared_set.name, shared_set.type, "
        "shared_set.status, shared_set.member_count, shared_set.reference_count "
        "FROM shared_set "
        f"WHERE shared_set.id = {safe_id} "
        "LIMIT 1"
    )
    rows = run_gaql_query(ga_client, customer_id, query)
    if not rows:
        return None
    ss = rows[0].shared_set
    return SharedSetInfo(
        id=str(ss.id) if getattr(ss, "id", None) else safe_id,
        name=str(getattr(ss, "name", "") or ""),
        type_name=enum_name(getattr(ss, "type_", None)),
        status_name=enum_name(getattr(ss, "status", None)),
        member_count=int(getattr(ss, "member_count", 0) or 0),
        reference_count=int(getattr(ss, "reference_count", 0) or 0),
    )


def fetch_shared_set_attached_campaigns(
    ga_client: Any,
    customer_id: str,
    shared_set_id: str,
) -> list[CampaignSummary]:
    """Fetches campaigns currently attached to the given SharedSet."""
    safe_id = validate_numeric_id(shared_set_id, "shared_set_id")
    query = (
        "SELECT campaign.id, campaign.name, campaign.status "
        "FROM campaign_shared_set "
        f"WHERE shared_set.id = {safe_id} "
        "AND campaign_shared_set.status = 'ENABLED' "
        "LIMIT 1000"
    )
    rows = run_gaql_query(ga_client, customer_id, query)
    campaigns: list[CampaignSummary] = []
    for row in rows:
        camp = row.campaign
        campaigns.append(
            CampaignSummary(
                id=str(camp.id),
                name=str(getattr(camp, "name", "") or ""),
                status_name=enum_name(getattr(camp, "status", None)),
            )
        )
    return campaigns


def fetch_campaigns_by_ids(
    ga_client: Any,
    customer_id: str,
    campaign_ids: Sequence[str],
) -> dict[str, CampaignSummary]:
    """Fetches campaign names and statuses for a list of validated numeric campaign IDs."""
    safe_ids = validate_numeric_id_list(campaign_ids, "campaign_ids")
    result: dict[str, CampaignSummary] = {}
    for chunk in _chunks(safe_ids, GAQL_IN_CHUNK_SIZE):
        id_list = ", ".join(chunk)
        query = (
            "SELECT campaign.id, campaign.name, campaign.status "
            "FROM campaign "
            f"WHERE campaign.id IN ({id_list})"
        )
        for row in run_gaql_query(ga_client, customer_id, query):
            camp = row.campaign
            cid_str = str(camp.id)
            result[cid_str] = CampaignSummary(
                id=cid_str,
                name=str(getattr(camp, "name", "") or ""),
                status_name=enum_name(getattr(camp, "status", None)),
            )
    return result


def fetch_enabled_account_campaigns(
    ga_client: Any,
    customer_id: str,
) -> list[CampaignSummary]:
    """Fetches ENABLED campaigns in the customer account for account-wide blast radius."""
    query = (
        "SELECT campaign.id, campaign.name, campaign.status "
        "FROM campaign "
        "WHERE campaign.status = 'ENABLED' "
        "LIMIT 1000"
    )
    rows = run_gaql_query(ga_client, customer_id, query)
    return [
        CampaignSummary(
            id=str(row.campaign.id),
            name=str(getattr(row.campaign, "name", "") or ""),
            status_name=enum_name(getattr(row.campaign, "status", None))
            or "ENABLED",
        )
        for row in rows
    ]


def fetch_account_shared_set_criterion_rn(
    ga_client: Any,
    customer_id: str,
    shared_set_id: str,
    criterion_type: str,
) -> str | None:
    """Finds the CustomerNegativeCriterion resource name linking a SharedSet to the account."""
    if criterion_type not in _ALLOWED_ACCOUNT_CRITERION_TYPES:
        raise ValueError(
            f"Unsupported account criterion type: {criterion_type}"
        )
    safe_id = validate_numeric_id(shared_set_id, "shared_set_id")
    expected_rn = f"customers/{customer_id}/sharedSets/{safe_id}"

    if criterion_type == "NEGATIVE_KEYWORD_LIST":
        select_field = (
            "customer_negative_criterion.negative_keyword_list.shared_set"
        )
    else:
        select_field = "customer_negative_criterion.placement_list.shared_set"

    query = (
        f"SELECT customer_negative_criterion.resource_name, {select_field} "
        "FROM customer_negative_criterion "
        f"WHERE customer_negative_criterion.type = '{criterion_type}' "
        "LIMIT 100"
    )
    for row in run_gaql_query(ga_client, customer_id, query):
        cnc = row.customer_negative_criterion
        if criterion_type == "NEGATIVE_KEYWORD_LIST":
            linked_ss = getattr(
                getattr(cnc, "negative_keyword_list", None), "shared_set", ""
            )
        else:
            linked_ss = getattr(
                getattr(cnc, "placement_list", None), "shared_set", ""
            )
        if str(linked_ss) == expected_rn:
            return str(cnc.resource_name)
    return None


def fetch_shared_set_keywords(
    ga_client: Any,
    customer_id: str,
    shared_set_id: str,
) -> list[tuple[str, str]]:
    """Fetches (text, match_type) keywords belonging to a SharedSet."""
    safe_id = validate_numeric_id(shared_set_id, "shared_set_id")
    query = (
        "SELECT shared_criterion.keyword.text, "
        "shared_criterion.keyword.match_type "
        "FROM shared_criterion "
        f"WHERE shared_set.id = {safe_id} "
        "AND shared_criterion.type = 'KEYWORD' "
        "LIMIT 5000"
    )
    keywords: list[tuple[str, str]] = []
    for row in run_gaql_query(ga_client, customer_id, query):
        kw = row.shared_criterion.keyword
        text = str(getattr(kw, "text", "") or "").strip()
        match_type = enum_name(getattr(kw, "match_type", None))
        if text and match_type in ("EXACT", "PHRASE", "BROAD"):
            keywords.append((text, match_type))
    return keywords


def fetch_active_positive_keywords(
    ga_client: Any,
    customer_id: str,
    *,
    campaign_ids: Sequence[str] | None = None,
    ad_group_id: str | None = None,
    account_wide: bool = False,
) -> list[ActiveKeyword]:
    """Fetches ENABLED positive keywords for conflict detection against proposed negatives."""
    select_clause = (
        "SELECT ad_group_criterion.keyword.text, "
        "ad_group_criterion.keyword.match_type, "
        "ad_group.id, ad_group.name, campaign.id, campaign.name "
        "FROM ad_group_criterion "
    )
    base_filters = (
        "ad_group_criterion.type = 'KEYWORD' "
        "AND ad_group_criterion.negative = FALSE "
        "AND ad_group_criterion.status = 'ENABLED' "
        "AND ad_group.status = 'ENABLED'"
    )

    queries: list[str] = []
    if ad_group_id is not None:
        safe_ag = validate_numeric_id(ad_group_id, "ad_group_id")
        queries.append(
            f"{select_clause}WHERE ad_group.id = {safe_ag} "
            f"AND {base_filters} LIMIT 10000"
        )
    elif campaign_ids is not None:
        safe_camps = [
            validate_numeric_id(cid, "campaign_ids")
            for cid in campaign_ids[:MAX_CONFLICT_CAMPAIGN_IDS]
        ]
        if not safe_camps:
            return []
        for chunk in _chunks(safe_camps, GAQL_IN_CHUNK_SIZE):
            id_list = ", ".join(chunk)
            queries.append(
                f"{select_clause}WHERE campaign.id IN ({id_list}) "
                f"AND {base_filters} LIMIT 10000"
            )
    elif account_wide:
        queries.append(
            f"{select_clause}WHERE campaign.status = 'ENABLED' "
            f"AND {base_filters} LIMIT 10000"
        )
    else:
        return []

    results: list[ActiveKeyword] = []
    for query in queries:
        for row in run_gaql_query(ga_client, customer_id, query):
            agc = row.ad_group_criterion
            kw = getattr(agc, "keyword", None)
            text = str(getattr(kw, "text", "") or "").strip()
            if not text:
                continue
            ag = getattr(row, "ad_group", None)
            camp = getattr(row, "campaign", None)
            results.append(
                ActiveKeyword(
                    text=text,
                    match_type=enum_name(getattr(kw, "match_type", None)),
                    ad_group_id=(str(ag.id) if getattr(ag, "id", None) else ""),
                    ad_group_name=str(getattr(ag, "name", "") or ""),
                    campaign_id=(
                        str(camp.id) if getattr(camp, "id", None) else ""
                    ),
                    campaign_name=str(getattr(camp, "name", "") or ""),
                )
            )
    return results


def fetch_existing_criteria_for_remove(
    ga_client: Any,
    customer_id: str,
    level: str,
    resource_names: Sequence[str],
) -> dict[str, ExistingCriterionInfo]:
    """Fetches existing criterion type/polarity/keyword metadata for safe REMOVE verification.

    Caller must pass resource names already validated by
    ``validate_criterion_resource_names`` (anchored to ``customer_id`` and the
    level's resource prefix).
    """
    level_prefixes = {
        "CAMPAIGN": "campaignCriteria",
        "AD_GROUP": "adGroupCriteria",
        "SHARED_SET": "sharedCriteria",
    }
    prefix = level_prefixes.get(level)
    if not prefix:
        raise ValueError(f"Unsupported criterion level: {level}")

    safe_rns = [
        rn
        for rn, _, _ in validate_criterion_resource_names(
            resource_names, customer_id=customer_id, resource_prefix=prefix
        )
    ]

    result: dict[str, ExistingCriterionInfo] = {}
    for chunk in _chunks(safe_rns, GAQL_IN_CHUNK_SIZE):
        quoted = ", ".join(f"'{rn}'" for rn in chunk)
        if level == "CAMPAIGN":
            query = (
                "SELECT campaign_criterion.resource_name, "
                "campaign_criterion.negative, campaign_criterion.type, "
                "campaign_criterion.keyword.text, "
                "campaign_criterion.keyword.match_type "
                "FROM campaign_criterion "
                f"WHERE campaign_criterion.resource_name IN ({quoted})"
            )
            for row in run_gaql_query(ga_client, customer_id, query):
                crit = row.campaign_criterion
                kw = getattr(crit, "keyword", None)
                rn = str(crit.resource_name)
                result[rn] = ExistingCriterionInfo(
                    resource_name=rn,
                    type_name=enum_name(getattr(crit, "type_", None)),
                    negative=bool(getattr(crit, "negative", False)),
                    keyword_text=str(getattr(kw, "text", "") or "") or None,
                    keyword_match_type=enum_name(
                        getattr(kw, "match_type", None)
                    )
                    or None,
                )
        elif level == "AD_GROUP":
            query = (
                "SELECT ad_group_criterion.resource_name, "
                "ad_group_criterion.negative, ad_group_criterion.type, "
                "ad_group_criterion.keyword.text, "
                "ad_group_criterion.keyword.match_type "
                "FROM ad_group_criterion "
                f"WHERE ad_group_criterion.resource_name IN ({quoted})"
            )
            for row in run_gaql_query(ga_client, customer_id, query):
                crit = row.ad_group_criterion
                kw = getattr(crit, "keyword", None)
                rn = str(crit.resource_name)
                result[rn] = ExistingCriterionInfo(
                    resource_name=rn,
                    type_name=enum_name(getattr(crit, "type_", None)),
                    negative=bool(getattr(crit, "negative", False)),
                    keyword_text=str(getattr(kw, "text", "") or "") or None,
                    keyword_match_type=enum_name(
                        getattr(kw, "match_type", None)
                    )
                    or None,
                )
        elif level == "SHARED_SET":
            query = (
                "SELECT shared_criterion.resource_name, "
                "shared_criterion.type, shared_criterion.keyword.text, "
                "shared_criterion.keyword.match_type, shared_set.type "
                "FROM shared_criterion "
                f"WHERE shared_criterion.resource_name IN ({quoted})"
            )
            for row in run_gaql_query(ga_client, customer_id, query):
                crit = row.shared_criterion
                kw = getattr(crit, "keyword", None)
                ss = getattr(row, "shared_set", None)
                rn = str(crit.resource_name)
                result[rn] = ExistingCriterionInfo(
                    resource_name=rn,
                    type_name=enum_name(getattr(crit, "type_", None)),
                    negative=True,
                    keyword_text=str(getattr(kw, "text", "") or "") or None,
                    keyword_match_type=enum_name(
                        getattr(kw, "match_type", None)
                    )
                    or None,
                    shared_set_type=enum_name(getattr(ss, "type_", None))
                    or None,
                )
    return result


def is_single_word_broad(text: str, match_type: str) -> bool:
    """Returns True if a negative keyword is a single-word BROAD match term."""
    return match_type.upper() == "BROAD" and len(text.strip().split()) == 1


def keyword_blocks_positive(
    neg_text: str,
    neg_match_type: str,
    pos_text: str,
) -> bool:
    """Returns True when a negative keyword blocks an active positive keyword.

    Applies Google Ads token-level negative keyword matching rules:
    - EXACT: negative token sequence equals positive token sequence.
    - PHRASE: negative token sequence appears contiguously in positive tokens.
    - BROAD: every negative token appears somewhere in positive tokens (any order).
    """
    neg_tokens = neg_text.strip().lower().split()
    pos_tokens = pos_text.strip().lower().split()
    if not neg_tokens or not pos_tokens:
        return False

    mt = neg_match_type.upper()
    if mt == "EXACT":
        return neg_tokens == pos_tokens
    if mt == "PHRASE":
        n_len = len(neg_tokens)
        if n_len > len(pos_tokens):
            return False
        return any(
            pos_tokens[i : i + n_len] == neg_tokens
            for i in range(len(pos_tokens) - n_len + 1)
        )
    if mt == "BROAD":
        pos_set = set(pos_tokens)
        return all(tok in pos_set for tok in neg_tokens)
    return False


def find_positive_keyword_conflicts(
    proposed_keywords: Sequence[tuple[str, str]],
    active_positives: Sequence[ActiveKeyword],
) -> list[KeywordConflict]:
    """Finds proposed negative keywords that conflict with active positive keywords."""
    conflicts: list[KeywordConflict] = []
    if not proposed_keywords or not active_positives:
        return conflicts

    for neg_text, neg_match_type in proposed_keywords:
        blocked = tuple(
            pos
            for pos in active_positives
            if keyword_blocks_positive(neg_text, neg_match_type, pos.text)
        )
        if blocked:
            conflicts.append(
                KeywordConflict(
                    negative_text=neg_text,
                    negative_match_type=neg_match_type,
                    blocked_positives=blocked,
                )
            )
    return conflicts


def format_campaign_list(
    campaigns: Sequence[CampaignSummary],
    max_items: int = MAX_DISPLAY_ITEMS,
) -> str:
    """Formats a bounded, human-readable list of campaign names and IDs."""
    shown = [
        f"{c.name} ({c.id})" if c.name else f"Campaign {c.id}"
        for c in campaigns[:max_items]
    ]
    summary = ", ".join(shown)
    remaining = len(campaigns) - max_items
    if remaining > 0:
        summary = f"{summary} (+{remaining} more)"
    return summary


def format_blast_radius(
    enabled_campaigns: Sequence[CampaignSummary],
    *,
    total_attached: int | None = None,
    total_label: str = "total attached",
    non_enabled_label: str = "non-enabled attached campaign(s)",
    account_wide: bool = False,
) -> str:
    """Formats a clear blast-radius summary of affected ENABLED campaigns."""
    scope_prefix = "Account-wide: " if account_wide else ""
    enabled_count = len(enabled_campaigns)
    if enabled_count == 0:
        if total_attached:
            return (
                f"{scope_prefix}0 ENABLED campaigns "
                f"({total_attached} {non_enabled_label})"
            )
        return f"{scope_prefix}0 ENABLED campaigns"

    names = format_campaign_list(enabled_campaigns)
    extra = ""
    if total_attached is not None and total_attached > enabled_count:
        extra = f" (out of {total_attached} {total_label})"
    return f"{scope_prefix}{enabled_count} ENABLED campaign(s){extra}: {names}"


def format_conflict_warnings(
    conflicts: Sequence[KeywordConflict],
    max_conflicts: int = MAX_DISPLAY_ITEMS,
    max_samples_per_conflict: int = 3,
) -> str:
    """Formats positive-keyword conflict details for ChangeItem warning display."""
    parts: list[str] = []
    for conflict in conflicts[:max_conflicts]:
        samples = []
        for pos in conflict.blocked_positives[:max_samples_per_conflict]:
            loc = f" in {pos.ad_group_name}" if pos.ad_group_name else ""
            samples.append(f"[{pos.match_type}] '{pos.text}'{loc}")
        sample_str = ", ".join(samples)
        more = len(conflict.blocked_positives) - max_samples_per_conflict
        if more > 0:
            sample_str = f"{sample_str} (+{more} more)"
        parts.append(
            f"[{conflict.negative_match_type}] '{conflict.negative_text}' "
            f"blocks {len(conflict.blocked_positives)} active positive keyword(s): {sample_str}"
        )
    remaining = len(conflicts) - max_conflicts
    if remaining > 0:
        parts.append(f"(+{remaining} more conflicting negative keyword(s))")
    return "; ".join(parts)
