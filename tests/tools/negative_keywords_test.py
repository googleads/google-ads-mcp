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

"""Test cases for the manage_negative_keywords tool and criteria helpers."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, create_autospec, patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v25.services.services.ad_group_criterion_service import (
    AdGroupCriterionServiceClient,
)
from google.ads.googleads.v25.services.services.campaign_criterion_service import (
    CampaignCriterionServiceClient,
)
from google.ads.googleads.v25.services.services.google_ads_service import (
    GoogleAdsServiceClient,
)
from google.ads.googleads.v25.services.services.shared_criterion_service import (
    SharedCriterionServiceClient,
)
from google.api_core.exceptions import ResourceExhausted
from google.auth.credentials import AnonymousCredentials

from ads_mcp.mcp_header_interceptor import MCPHeaderInterceptor
from ads_mcp.tools import _criteria_helpers as helpers
from ads_mcp.tools import negative_keywords as nk


def _make_batch(rows):
    return SimpleNamespace(results=rows)


def _make_positive_kw_row(
    text: str,
    match_type: str = "PHRASE",
    ad_group_id: str = "200",
    ad_group_name: str = "Main Ad Group",
    campaign_id: str = "100",
    campaign_name: str = "Search Campaign",
):
    return SimpleNamespace(
        ad_group_criterion=SimpleNamespace(
            keyword=SimpleNamespace(
                text=text, match_type=SimpleNamespace(name=match_type)
            )
        ),
        ad_group=SimpleNamespace(id=ad_group_id, name=ad_group_name),
        campaign=SimpleNamespace(id=campaign_id, name=campaign_name),
    )


def _make_shared_set_row(
    ss_id: str = "500",
    name: str = "Brand Safety Negatives",
    type_name: str = "NEGATIVE_KEYWORDS",
    status_name: str = "ENABLED",
    member_count: int = 12,
    reference_count: int = 2,
):
    return SimpleNamespace(
        shared_set=SimpleNamespace(
            id=ss_id,
            name=name,
            type_=SimpleNamespace(name=type_name),
            status=SimpleNamespace(name=status_name),
            member_count=member_count,
            reference_count=reference_count,
        )
    )


def _make_campaign_row(camp_id: str, name: str, status: str = "ENABLED"):
    return SimpleNamespace(
        campaign=SimpleNamespace(
            id=camp_id, name=name, status=SimpleNamespace(name=status)
        )
    )


def _make_existing_criterion_row(
    level: str,
    resource_name: str,
    *,
    type_name: str = "KEYWORD",
    negative: bool = True,
    text: str = "free",
    match_type: str = "PHRASE",
    shared_set_type: str = "NEGATIVE_KEYWORDS",
):
    kw = SimpleNamespace(text=text, match_type=SimpleNamespace(name=match_type))
    if level == "CAMPAIGN":
        return SimpleNamespace(
            campaign_criterion=SimpleNamespace(
                resource_name=resource_name,
                negative=negative,
                type_=SimpleNamespace(name=type_name),
                keyword=kw,
            )
        )
    if level == "AD_GROUP":
        return SimpleNamespace(
            ad_group_criterion=SimpleNamespace(
                resource_name=resource_name,
                negative=negative,
                type_=SimpleNamespace(name=type_name),
                keyword=kw,
            )
        )
    return SimpleNamespace(
        shared_criterion=SimpleNamespace(
            resource_name=resource_name,
            type_=SimpleNamespace(name=type_name),
            keyword=kw,
        ),
        shared_set=SimpleNamespace(type_=SimpleNamespace(name=shared_set_type)),
    )


class TestKeywordConflictMatching(unittest.TestCase):
    """Unit tests for token-level Google Ads negative keyword conflict detection."""

    def test_exact_negative_matching(self):
        self.assertTrue(
            helpers.keyword_blocks_positive(
                "cheap shoes", "EXACT", "Cheap Shoes"
            )
        )
        self.assertFalse(
            helpers.keyword_blocks_positive(
                "cheap shoes", "EXACT", "buy cheap shoes"
            )
        )
        self.assertFalse(
            helpers.keyword_blocks_positive(
                "cheap shoes", "EXACT", "shoes cheap"
            )
        )

    def test_phrase_negative_matching(self):
        self.assertTrue(
            helpers.keyword_blocks_positive(
                "cheap shoes", "PHRASE", "buy cheap shoes online"
            )
        )
        self.assertTrue(
            helpers.keyword_blocks_positive(
                "cheap shoes", "PHRASE", "CHEAP SHOES"
            )
        )
        self.assertFalse(
            helpers.keyword_blocks_positive(
                "cheap shoes", "PHRASE", "cheap running shoes"
            )
        )
        self.assertFalse(
            helpers.keyword_blocks_positive(
                "cheap shoes", "PHRASE", "shoes cheap"
            )
        )

    def test_broad_negative_matching(self):
        self.assertTrue(
            helpers.keyword_blocks_positive(
                "cheap shoes", "BROAD", "shoes cheap online"
            )
        )
        self.assertTrue(
            helpers.keyword_blocks_positive(
                "free", "BROAD", "best free running app"
            )
        )
        self.assertFalse(
            helpers.keyword_blocks_positive(
                "cheap shoes", "BROAD", "cheap boots"
            )
        )

    def test_single_word_broad_detection(self):
        self.assertTrue(helpers.is_single_word_broad("free", "BROAD"))
        self.assertTrue(helpers.is_single_word_broad("  free  ", "broad"))
        self.assertFalse(helpers.is_single_word_broad("free trial", "BROAD"))
        self.assertFalse(helpers.is_single_word_broad("free", "PHRASE"))
        self.assertFalse(helpers.is_single_word_broad("free", "EXACT"))


class TestManageNegativeKeywords(unittest.TestCase):
    """Test cases for criteria_manage_negative_keywords."""

    @classmethod
    def setUpClass(cls):
        cls.real_ga_client = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_campaign_crit_service = create_autospec(
            CampaignCriterionServiceClient, instance=True
        )
        self.mock_ad_group_crit_service = create_autospec(
            AdGroupCriterionServiceClient, instance=True
        )
        self.mock_shared_crit_service = create_autospec(
            SharedCriterionServiceClient, instance=True
        )
        self.mock_ga_service = create_autospec(
            GoogleAdsServiceClient, instance=True
        )
        self.mock_ga_service.search_stream.return_value = []

        def get_service_mock(service_name, **kwargs):
            if service_name == "CampaignCriterionService":
                return self.mock_campaign_crit_service
            if service_name == "AdGroupCriterionService":
                return self.mock_ad_group_crit_service
            if service_name == "SharedCriterionService":
                return self.mock_shared_crit_service
            if service_name == "GoogleAdsService":
                return self.mock_ga_service
            return MagicMock()

        self.mock_client.get_service.side_effect = get_service_mock
        self.mock_client.get_type.side_effect = self.real_ga_client.get_type

        def _make_resp(rns: list[str]) -> MagicMock:
            resp = MagicMock()
            resp.results = [SimpleNamespace(resource_name=rn) for rn in rns]
            return resp

        self.mock_campaign_crit_service.mutate_campaign_criteria.return_value = _make_resp(
            [
                "customers/1234567890/campaignCriteria/100~1001",
                "customers/1234567890/campaignCriteria/100~1002",
            ]
        )
        self.mock_ad_group_crit_service.mutate_ad_group_criteria.return_value = _make_resp(
            ["customers/1234567890/adGroupCriteria/200~2001"]
        )
        self.mock_shared_crit_service.mutate_shared_criteria.return_value = (
            _make_resp(["customers/1234567890/sharedCriteria/500~5001"])
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_create_campaign_negative_keywords_batch_with_guardrails(
        self, mock_get_client
    ):
        """Tests batch CREATE at CAMPAIGN level with 1-word BROAD warning, conflict check, and commit."""
        mock_get_client.return_value = self.mock_client
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_positive_kw_row(
                        "free running shoes", "PHRASE", "200", "Shoes AG"
                    ),
                    _make_positive_kw_row(
                        "luxury leather boots", "EXACT", "201", "Boots AG"
                    ),
                ]
            )
        ]

        propose_res = nk.manage_negative_keywords(
            customer_id="123-456-7890",
            operation="CREATE",
            level="CAMPAIGN",
            target_id="100",
            keywords=[
                {"text": "free", "match_type": "BROAD"},
                {"text": "used sneakers", "match_type": "PHRASE"},
            ],
            login_customer_id="999-888-7777",
        )
        mock_get_client.assert_called_with(login_customer_id="999-888-7777")
        for call in self.mock_client.get_service.call_args_list:
            self.assertIsInstance(
                call.kwargs["interceptors"][0], MCPHeaderInterceptor
            )

        proposal = json.loads(propose_res)
        self.assertEqual(proposal["status"], "PROPOSED")
        checksum = proposal["checksum"]

        fields = {
            item["field_readable"]: item["value_readable"]
            for item in proposal["change_items"]
        }
        self.assertIn("Warning: Single-Word BROAD Negative", fields)
        self.assertIn("'free'", fields["Warning: Single-Word BROAD Negative"])
        self.assertIn("Warning: Positive Keyword Conflicts", fields)
        self.assertIn(
            "free running shoes", fields["Warning: Positive Keyword Conflicts"]
        )
        self.assertNotIn(
            "luxury leather boots",
            fields["Warning: Positive Keyword Conflicts"],
        )

        propose_req = self.mock_campaign_crit_service.mutate_campaign_criteria.call_args.kwargs[
            "request"
        ]
        self.assertTrue(propose_req.validate_only)
        self.assertEqual(len(propose_req.operations), 2)

        # Commit
        result = nk.manage_negative_keywords(
            customer_id="123-456-7890",
            operation="CREATE",
            level="CAMPAIGN",
            target_id="100",
            keywords=[
                {"text": "free", "match_type": "BROAD"},
                {"text": "used sneakers", "match_type": "PHRASE"},
            ],
            login_customer_id="999-888-7777",
            validate_only=False,
            checksum=checksum,
        )
        commit_req = self.mock_campaign_crit_service.mutate_campaign_criteria.call_args.kwargs[
            "request"
        ]
        self.assertFalse(commit_req.validate_only)
        op0 = commit_req.operations[0].create
        self.assertEqual(op0.campaign, "customers/1234567890/campaigns/100")
        self.assertTrue(op0.negative)
        self.assertEqual(op0.keyword.text, "free")
        self.assertEqual(op0.keyword.match_type.name, "BROAD")
        op1 = commit_req.operations[1].create
        self.assertTrue(op1.negative)
        self.assertEqual(op1.keyword.text, "used sneakers")
        self.assertEqual(op1.keyword.match_type.name, "PHRASE")
        self.assertIn(
            "Successfully created 2 CAMPAIGN negative keyword(s)", result
        )
        self.assertIn("100~1001", result)

    @patch("ads_mcp.utils.get_googleads_client")
    def test_create_ad_group_negative_keywords(self, mock_get_client):
        """Tests CREATE at AD_GROUP level sets ad_group and negative=True without false warnings."""
        mock_get_client.return_value = self.mock_client

        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="AD_GROUP",
            target_id=200,
            keywords=[{"text": "diy kit", "match_type": "EXACT"}],
        )
        proposal = json.loads(propose_res)
        field_names = [i["field_readable"] for i in proposal["change_items"]]
        self.assertNotIn("Warning: Single-Word BROAD Negative", field_names)
        self.assertNotIn("Warning: Positive Keyword Conflicts", field_names)

        result = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="AD_GROUP",
            target_id=200,
            keywords=[{"text": "diy kit", "match_type": "EXACT"}],
            validate_only=False,
            checksum=proposal["checksum"],
        )
        commit_req = self.mock_ad_group_crit_service.mutate_ad_group_criteria.call_args.kwargs[
            "request"
        ]
        created = commit_req.operations[0].create
        self.assertEqual(created.ad_group, "customers/1234567890/adGroups/200")
        self.assertTrue(created.negative)
        self.assertEqual(created.keyword.text, "diy kit")
        self.assertEqual(created.keyword.match_type.name, "EXACT")
        self.assertIn(
            "Successfully created 1 AD_GROUP negative keyword(s)", result
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_create_shared_set_negative_keywords_discloses_blast_radius_and_conflicts(
        self, mock_get_client
    ):
        """Tests CREATE at SHARED_SET level discloses attached ENABLED campaigns and omits negative field."""
        mock_get_client.return_value = self.mock_client

        def gaql_side_effect(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch([_make_shared_set_row("500", "Global Negs")])
                ]
            if "FROM campaign_shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_campaign_row(
                                "101", "Brand Search", "ENABLED"
                            ),
                            _make_campaign_row("102", "Generic", "ENABLED"),
                            _make_campaign_row("103", "Old Campaign", "PAUSED"),
                        ]
                    )
                ]
            if "FROM ad_group_criterion" in query:
                return [
                    _make_batch(
                        [_make_positive_kw_row("discount shoes", "PHRASE")]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = gaql_side_effect

        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="SHARED_SET",
            target_id="500",
            keywords=[{"text": "discount shoes", "match_type": "PHRASE"}],
        )
        proposal = json.loads(propose_res)
        fields = {
            item["field_readable"]: item["value_readable"]
            for item in proposal["change_items"]
        }
        self.assertEqual(fields["Shared Set Name"], "Global Negs")
        self.assertIn(
            "2 ENABLED campaign(s) (out of 3 total attached): Brand Search (101), Generic (102)",
            fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )
        self.assertIn("Warning: Positive Keyword Conflicts", fields)

        result = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="SHARED_SET",
            target_id="500",
            keywords=[{"text": "discount shoes", "match_type": "PHRASE"}],
            validate_only=False,
            checksum=proposal["checksum"],
        )
        commit_req = self.mock_shared_crit_service.mutate_shared_criteria.call_args.kwargs[
            "request"
        ]
        created = commit_req.operations[0].create
        self.assertEqual(
            created.shared_set, "customers/1234567890/sharedSets/500"
        )
        self.assertFalse("negative" in created)
        self.assertEqual(created.keyword.text, "discount shoes")
        self.assertIn(
            "Successfully created 1 SHARED_SET negative keyword(s)", result
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_create_account_level_shared_set_discloses_account_wide_blast_radius(
        self, mock_get_client
    ):
        """Tests ACCOUNT_LEVEL_NEGATIVE_KEYWORDS shared set discloses account-wide ENABLED campaigns."""
        mock_get_client.return_value = self.mock_client

        def gaql_side_effect(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "600",
                                "Account Negs",
                                type_name="ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
                            )
                        ]
                    )
                ]
            if "FROM customer_negative_criterion" in query:
                return [
                    _make_batch(
                        [
                            SimpleNamespace(
                                customer_negative_criterion=SimpleNamespace(
                                    resource_name="customers/1234567890/customerNegativeCriteria/999",
                                    negative_keyword_list=SimpleNamespace(
                                        shared_set="customers/1234567890/sharedSets/600"
                                    ),
                                )
                            )
                        ]
                    )
                ]
            if "FROM campaign" in query:
                return [
                    _make_batch(
                        [_make_campaign_row("11", "PMax Main", "ENABLED")]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = gaql_side_effect

        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="SHARED_SET",
            target_id="600",
            keywords=[{"text": "jobs", "match_type": "EXACT"}],
        )
        proposal = json.loads(propose_res)
        fields = {
            item["field_readable"]: item["value_readable"]
            for item in proposal["change_items"]
        }
        self.assertIn(
            "Account-wide: 1 ENABLED campaign(s): PMax Main (11)",
            fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_create_shared_set_rejects_non_keyword_shared_set(
        self, mock_get_client
    ):
        """Refuses to add keywords to a NEGATIVE_PLACEMENTS or BRANDS shared set."""
        mock_get_client.return_value = self.mock_client
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_shared_set_row(
                        "500", "Bad Placements", type_name="NEGATIVE_PLACEMENTS"
                    )
                ]
            )
        ]

        with self.assertRaisesRegex(
            ToolError, "does not accept negative keywords"
        ):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="CREATE",
                level="SHARED_SET",
                target_id="500",
                keywords=[{"text": "cheap", "match_type": "EXACT"}],
            )
        self.mock_shared_crit_service.mutate_shared_criteria.assert_not_called()

    @patch("ads_mcp.utils.get_googleads_client")
    def test_remove_negative_keywords_by_ids_and_resource_names(
        self, mock_get_client
    ):
        """Tests REMOVE by criterion_ids (CAMPAIGN) and criterion_resource_names (SHARED_SET)."""
        mock_get_client.return_value = self.mock_client

        # CAMPAIGN REMOVE by target_id + criterion_ids
        rn1 = "customers/1234567890/campaignCriteria/100~1001"
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_existing_criterion_row(
                        "CAMPAIGN", rn1, text="free trial", match_type="PHRASE"
                    )
                ]
            )
        ]
        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="REMOVE",
            level="CAMPAIGN",
            target_id="100",
            criterion_ids=["1001"],
        )
        proposal = json.loads(propose_res)
        fields = {
            item["field_readable"]: item["value_readable"]
            for item in proposal["change_items"]
        }
        self.assertIn(
            "[PHRASE] 'free trial'", fields["Negative Keywords Being Removed"]
        )

        result = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="REMOVE",
            level="CAMPAIGN",
            target_id="100",
            criterion_ids=["1001"],
            validate_only=False,
            checksum=proposal["checksum"],
        )
        commit_req = self.mock_campaign_crit_service.mutate_campaign_criteria.call_args.kwargs[
            "request"
        ]
        self.assertEqual(commit_req.operations[0].remove, rn1)
        self.assertIn("Successfully removed", result)

        # SHARED_SET REMOVE by criterion_resource_names with blast radius
        ss_rn = "customers/1234567890/sharedCriteria/500~5001"

        def ss_remove_gaql(*, customer_id, query):
            if "FROM shared_criterion" in query:
                return [
                    _make_batch(
                        [
                            _make_existing_criterion_row(
                                "SHARED_SET",
                                ss_rn,
                                text="competitor",
                                match_type="EXACT",
                            )
                        ]
                    )
                ]
            if "FROM shared_set" in query:
                return [_make_batch([_make_shared_set_row("500", "Comp List")])]
            if "FROM campaign_shared_set" in query:
                return [_make_batch([_make_campaign_row("101", "Search Core")])]
            return []

        self.mock_ga_service.search_stream.side_effect = ss_remove_gaql
        ss_propose = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="REMOVE",
            level="SHARED_SET",
            criterion_resource_names=[ss_rn],
        )
        ss_proposal = json.loads(ss_propose)
        ss_fields = {
            item["field_readable"]: item["value_readable"]
            for item in ss_proposal["change_items"]
        }
        self.assertIn(
            "Search Core (101)",
            ss_fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_remove_blocks_positive_keywords_and_non_keyword_criteria(
        self, mock_get_client
    ):
        """Least-privilege guardrail refuses to remove positive keywords or non-keyword criteria."""
        mock_get_client.return_value = self.mock_client
        pos_rn = "customers/1234567890/adGroupCriteria/200~9999"

        # Positive keyword (negative=False)
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_existing_criterion_row(
                        "AD_GROUP",
                        pos_rn,
                        type_name="KEYWORD",
                        negative=False,
                        text="buy shoes",
                    )
                ]
            )
        ]
        with self.assertRaisesRegex(ToolError, "not a negative keyword"):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="REMOVE",
                level="AD_GROUP",
                criterion_resource_names=[pos_rn],
            )
        self.mock_ad_group_crit_service.mutate_ad_group_criteria.assert_not_called()

        # Non-keyword negative criterion (PLACEMENT)
        place_rn = "customers/1234567890/campaignCriteria/100~8888"
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_existing_criterion_row(
                        "CAMPAIGN",
                        place_rn,
                        type_name="PLACEMENT",
                        negative=True,
                    )
                ]
            )
        ]
        with self.assertRaisesRegex(ToolError, "not a negative keyword"):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="REMOVE",
                level="CAMPAIGN",
                criterion_resource_names=[place_rn],
            )
        self.mock_campaign_crit_service.mutate_campaign_criteria.assert_not_called()

        # Fail-closed when GAQL verification raises an exception
        self.mock_ga_service.search_stream.side_effect = RuntimeError(
            "GAQL unavailable"
        )
        with self.assertRaisesRegex(
            ToolError,
            "Unable to verify that target criteria are negative keywords",
        ):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="REMOVE",
                level="CAMPAIGN",
                criterion_resource_names=[place_rn],
            )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_advisory_conflict_check_error_surfaces_warning(
        self, mock_get_client
    ):
        """Transient failure in advisory conflict GAQL surfaces a warning rather than failing silently."""
        mock_get_client.return_value = self.mock_client
        self.mock_ga_service.search_stream.side_effect = RuntimeError("timeout")

        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="CAMPAIGN",
            target_id="100",
            keywords=[{"text": "cheap flights", "match_type": "PHRASE"}],
        )
        proposal = json.loads(propose_res)
        field_names = [i["field_readable"] for i in proposal["change_items"]]
        self.assertIn(
            "Warning: Positive Keyword Conflict Check Unavailable", field_names
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_checksum_enforcement_rejects_missing_and_mismatched_without_api_calls(
        self, mock_get_client
    ):
        """Missing or mismatched checksum is rejected before making any mutate or GAQL RPC."""
        mock_get_client.return_value = self.mock_client

        with self.assertRaisesRegex(ToolError, "checksum"):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
                validate_only=False,
            )
        self.mock_campaign_crit_service.mutate_campaign_criteria.assert_not_called()
        self.mock_ga_service.search_stream.assert_not_called()

        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="CREATE",
            level="CAMPAIGN",
            target_id="100",
            keywords=[{"text": "free", "match_type": "EXACT"}],
        )
        checksum = json.loads(propose_res)["checksum"]
        self.mock_campaign_crit_service.mutate_campaign_criteria.reset_mock()
        self.mock_ga_service.search_stream.reset_mock()

        # Tampered keyword fails checksum before any RPC
        with self.assertRaisesRegex(ToolError, "mismatched checksum"):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "different", "match_type": "EXACT"}],
                validate_only=False,
                checksum=checksum,
            )
        self.mock_campaign_crit_service.mutate_campaign_criteria.assert_not_called()
        self.mock_ga_service.search_stream.assert_not_called()

    @patch("ads_mcp.utils.get_googleads_client")
    def test_google_ads_exception_formatted(self, mock_get_client):
        """GoogleAdsException on dry-run raises ToolError with Request ID and message."""
        mock_get_client.return_value = self.mock_client
        err = MagicMock()
        err.message = "Duplicate keyword."
        failure = MagicMock()
        failure.errors = [err]
        ex = GoogleAdsException(
            error=MagicMock(),
            call=MagicMock(),
            failure=failure,
            request_id="req-nk-123",
        )
        self.mock_campaign_crit_service.mutate_campaign_criteria.side_effect = (
            ex
        )

        with self.assertRaisesRegex(ToolError, "req-nk-123"):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
            )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_resource_exhausted_formatted(self, mock_get_client):
        """A 429 error during verification raises a readable ToolError."""
        mock_get_client.return_value = self.mock_client
        self.mock_ga_service.search_stream.side_effect = ResourceExhausted(
            "Quota exhausted."
        )

        with self.assertRaisesRegex(
            ToolError, ": Google Ads API Error: Quota exhausted.$"
        ):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="CREATE",
                level="SHARED_SET",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
            )

    def test_input_validation_and_injection_prevention(self):
        """Tests strict input validation across customer_id, operation, level, IDs, and resource names."""
        with self.assertRaisesRegex(ToolError, "customer_id"):
            nk.manage_negative_keywords(
                customer_id="---",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
            )

        with self.assertRaisesRegex(ToolError, "Invalid operation"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="UPDATE",
                level="CAMPAIGN",
                target_id="100",
            )

        with self.assertRaisesRegex(ToolError, "Invalid level"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="CREATE",
                level="CUSTOMER",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
            )

        # GAQL injection / composite ID rejected in target_id
        for bad_id in ("100 OR 1=1", "100' --", "100~200", True):
            with self.assertRaises(ToolError):
                nk.manage_negative_keywords(
                    customer_id="123",
                    operation="CREATE",
                    level="CAMPAIGN",
                    target_id=bad_id,
                    keywords=[{"text": "free", "match_type": "EXACT"}],
                )

        # Conflicting params
        with self.assertRaisesRegex(ToolError, "only valid for REMOVE"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
                criterion_ids=["1"],
            )

        with self.assertRaisesRegex(ToolError, "only valid for CREATE"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="REMOVE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "free", "match_type": "EXACT"}],
                criterion_ids=["1"],
            )

        with self.assertRaisesRegex(ToolError, "not both"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="REMOVE",
                level="CAMPAIGN",
                target_id="100",
                criterion_ids=["1"],
                criterion_resource_names=[
                    "customers/123/campaignCriteria/100~1"
                ],
            )

        # Cross-customer resource name rejected
        with self.assertRaisesRegex(
            ToolError, "Invalid criterion resource name"
        ):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="REMOVE",
                level="CAMPAIGN",
                criterion_resource_names=[
                    "customers/999/campaignCriteria/100~1"
                ],
            )

        # Wrong level prefix rejected
        with self.assertRaisesRegex(
            ToolError, "Invalid criterion resource name"
        ):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="REMOVE",
                level="CAMPAIGN",
                criterion_resource_names=[
                    "customers/123/adGroupCriteria/100~1"
                ],
            )

        # Duplicate keyword (case-insensitive)
        with self.assertRaisesRegex(ToolError, "Duplicate negative keyword"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[
                    {"text": "Free", "match_type": "EXACT"},
                    {"text": "free", "match_type": "EXACT"},
                ],
            )

        # Invalid match_type
        with self.assertRaisesRegex(ToolError, "Invalid match_type"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[{"text": "free", "match_type": "UNKNOWN"}],
            )

        # target_id mismatch with criterion_resource_names
        with self.assertRaisesRegex(ToolError, "does not match target_id"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="REMOVE",
                level="CAMPAIGN",
                target_id="999",
                criterion_resource_names=[
                    "customers/123/campaignCriteria/100~1"
                ],
            )

        # Batch ceiling exceeded
        with self.assertRaisesRegex(ToolError, "maximum batch size"):
            nk.manage_negative_keywords(
                customer_id="123",
                operation="CREATE",
                level="CAMPAIGN",
                target_id="100",
                keywords=[
                    {"text": f"kw{i}", "match_type": "EXACT"}
                    for i in range(helpers.MAX_BATCH_SIZE + 1)
                ],
            )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_remove_shared_set_rejects_non_keyword_and_commit_toctou_recheck(
        self, mock_get_client
    ):
        """Tests SHARED_SET REMOVE rejects placement criteria and _commit re-verifies negative-only guard."""
        mock_get_client.return_value = self.mock_client
        ss_rn = "customers/1234567890/sharedCriteria/500~5001"
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_existing_criterion_row(
                        "SHARED_SET",
                        ss_rn,
                        type_name="PLACEMENT",
                        shared_set_type="NEGATIVE_PLACEMENTS",
                    )
                ]
            )
        ]
        with self.assertRaisesRegex(
            ToolError, "not a negative keyword criterion"
        ):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="REMOVE",
                level="SHARED_SET",
                criterion_resource_names=[ss_rn],
            )

        # Commit-phase TOCTOU re-check: propose passes as negative keyword,
        # then before commit the lookup returns negative=False -> commit blocked!
        camp_rn = "customers/1234567890/campaignCriteria/100~1001"
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_existing_criterion_row(
                        "CAMPAIGN", camp_rn, negative=True
                    )
                ]
            )
        ]
        propose_res = nk.manage_negative_keywords(
            customer_id="1234567890",
            operation="REMOVE",
            level="CAMPAIGN",
            criterion_resource_names=[camp_rn],
        )
        checksum = json.loads(propose_res)["checksum"]
        self.mock_campaign_crit_service.mutate_campaign_criteria.reset_mock()

        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_existing_criterion_row(
                        "CAMPAIGN", camp_rn, negative=False
                    )
                ]
            )
        ]
        with self.assertRaisesRegex(ToolError, "not a negative keyword"):
            nk.manage_negative_keywords(
                customer_id="1234567890",
                operation="REMOVE",
                level="CAMPAIGN",
                criterion_resource_names=[camp_rn],
                validate_only=False,
                checksum=checksum,
            )
        self.mock_campaign_crit_service.mutate_campaign_criteria.assert_not_called()

    def test_helpers_formatting_truncation_and_gaql_chunking(self):
        """Tests bounded display truncation (+N more) and >200-ID GAQL IN chunking."""
        many_campaigns = [
            helpers.CampaignSummary(
                id=str(i), name=f"Camp {i}", status_name="ENABLED"
            )
            for i in range(1, 15)
        ]
        summary = helpers.format_blast_radius(many_campaigns)
        self.assertIn("14 ENABLED campaign(s)", summary)
        self.assertIn("(+4 more)", summary)

        # Chunking > 200 campaign IDs into multiple GAQL queries
        self.mock_ga_service.search_stream.reset_mock()
        self.mock_ga_service.search_stream.return_value = []
        ids = [str(i) for i in range(1, 250)]
        helpers.fetch_campaigns_by_ids(self.mock_client, "1234567890", ids)
        self.assertEqual(self.mock_ga_service.search_stream.call_count, 2)


if __name__ == "__main__":
    unittest.main()
