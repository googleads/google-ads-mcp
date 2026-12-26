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

"""Test cases for the manage_shared_negative_sets tool."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, create_autospec, patch

from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.v25.services.services.campaign_shared_set_service import (
    CampaignSharedSetServiceClient,
)
from google.ads.googleads.v25.services.services.customer_negative_criterion_service import (
    CustomerNegativeCriterionServiceClient,
)
from google.ads.googleads.v25.services.services.google_ads_service import (
    GoogleAdsServiceClient,
)
from google.ads.googleads.v25.services.services.shared_set_service import (
    SharedSetServiceClient,
)
from google.api_core.exceptions import ResourceExhausted
from google.auth.credentials import AnonymousCredentials

from ads_mcp.mcp_header_interceptor import MCPHeaderInterceptor
from ads_mcp.tools import _criteria_helpers as helpers
from ads_mcp.tools import shared_negative_sets as sns


def _make_batch(rows):
    return SimpleNamespace(results=rows)


def _make_shared_set_row(
    ss_id: str = "500",
    name: str = "Global Negatives",
    type_name: str = "NEGATIVE_KEYWORDS",
    status_name: str = "ENABLED",
    member_count: int = 25,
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


def _make_shared_kw_row(text: str, match_type: str = "PHRASE"):
    return SimpleNamespace(
        shared_criterion=SimpleNamespace(
            keyword=SimpleNamespace(
                text=text, match_type=SimpleNamespace(name=match_type)
            )
        )
    )


def _make_positive_kw_row(text: str, match_type: str = "EXACT"):
    return SimpleNamespace(
        ad_group_criterion=SimpleNamespace(
            keyword=SimpleNamespace(
                text=text, match_type=SimpleNamespace(name=match_type)
            )
        ),
        ad_group=SimpleNamespace(id="200", name="Core AG"),
        campaign=SimpleNamespace(id="101", name="Brand Search"),
    )


def _make_account_criterion_row(
    rn: str,
    shared_set_rn: str,
    is_placement_list: bool = False,
):
    if is_placement_list:
        return SimpleNamespace(
            customer_negative_criterion=SimpleNamespace(
                resource_name=rn,
                placement_list=SimpleNamespace(shared_set=shared_set_rn),
            )
        )
    return SimpleNamespace(
        customer_negative_criterion=SimpleNamespace(
            resource_name=rn,
            negative_keyword_list=SimpleNamespace(shared_set=shared_set_rn),
        )
    )


class TestManageSharedNegativeSets(unittest.TestCase):
    """Test cases for criteria_manage_shared_negative_sets."""

    @classmethod
    def setUpClass(cls):
        cls.real_ga_client = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        self.mock_client = MagicMock()
        self.mock_shared_set_service = create_autospec(
            SharedSetServiceClient, instance=True
        )
        self.mock_campaign_shared_set_service = create_autospec(
            CampaignSharedSetServiceClient, instance=True
        )
        self.mock_cnc_service = create_autospec(
            CustomerNegativeCriterionServiceClient, instance=True
        )
        self.mock_ga_service = create_autospec(
            GoogleAdsServiceClient, instance=True
        )
        self.mock_ga_service.search_stream.return_value = []

        def get_service_mock(service_name, **kwargs):
            if service_name == "SharedSetService":
                return self.mock_shared_set_service
            if service_name == "CampaignSharedSetService":
                return self.mock_campaign_shared_set_service
            if service_name == "CustomerNegativeCriterionService":
                return self.mock_cnc_service
            if service_name == "GoogleAdsService":
                return self.mock_ga_service
            return MagicMock()

        self.mock_client.get_service.side_effect = get_service_mock
        self.mock_client.get_type.side_effect = self.real_ga_client.get_type

        def _make_resp(rns: list[str]) -> MagicMock:
            resp = MagicMock()
            resp.results = [SimpleNamespace(resource_name=rn) for rn in rns]
            return resp

        self.mock_shared_set_service.mutate_shared_sets.return_value = (
            _make_resp(["customers/1234567890/sharedSets/500"])
        )
        self.mock_campaign_shared_set_service.mutate_campaign_shared_sets.return_value = _make_resp(
            [
                "customers/1234567890/campaignSharedSets/101~500",
                "customers/1234567890/campaignSharedSets/102~500",
            ]
        )
        self.mock_cnc_service.mutate_customer_negative_criteria.return_value = (
            _make_resp(["customers/1234567890/customerNegativeCriteria/9001"])
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_create_shared_negative_sets_all_supported_types(
        self, mock_get_client
    ):
        """Tests CREATE for NEGATIVE_KEYWORDS, NEGATIVE_PLACEMENTS, and ACCOUNT_LEVEL_NEGATIVE_KEYWORDS."""
        mock_get_client.return_value = self.mock_client

        for ss_type in (
            "NEGATIVE_KEYWORDS",
            "NEGATIVE_PLACEMENTS",
            "ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
        ):
            propose_res = sns.manage_shared_negative_sets(
                customer_id="123-456-7890",
                operation="CREATE",
                name=f"List {ss_type}",
                shared_set_type=ss_type,
                login_customer_id="999-888-7777",
            )
            mock_get_client.assert_called_with(login_customer_id="999-888-7777")
            _, svc_kwargs = self.mock_client.get_service.call_args
            self.assertIsInstance(
                svc_kwargs["interceptors"][0], MCPHeaderInterceptor
            )

            proposal = json.loads(propose_res)
            self.assertEqual(proposal["status"], "PROPOSED")
            fields = {
                i["field_readable"]: i["value_readable"]
                for i in proposal["change_items"]
            }
            self.assertIn(
                "0 ENABLED campaigns",
                fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
            )

            result = sns.manage_shared_negative_sets(
                customer_id="123-456-7890",
                operation="CREATE",
                name=f"List {ss_type}",
                shared_set_type=ss_type,
                login_customer_id="999-888-7777",
                validate_only=False,
                checksum=proposal["checksum"],
            )
            commit_req = self.mock_shared_set_service.mutate_shared_sets.call_args.kwargs[
                "request"
            ]
            self.assertFalse(commit_req.validate_only)
            created = commit_req.operations[0].create
            self.assertEqual(created.name, f"List {ss_type}")
            self.assertEqual(created.type_.name, ss_type)
            self.assertIn(
                f"Successfully created shared negative set ({ss_type})", result
            )
            self.assertIn("ID: 500", result)

    @patch("ads_mcp.utils.get_googleads_client")
    def test_update_shared_negative_set_rename_with_original_name_and_blast_radius(
        self, mock_get_client
    ):
        """Tests UPDATE renames SharedSet, records original_value_readable, and sets FieldMask=['name']."""
        mock_get_client.return_value = self.mock_client

        def gaql_side_effect(*, customer_id, query):
            if "FROM shared_set" in query:
                return [_make_batch([_make_shared_set_row("500", "Old List")])]
            if "FROM campaign_shared_set" in query:
                return [
                    _make_batch([_make_campaign_row("101", "Brand Search")])
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = gaql_side_effect

        propose_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="UPDATE",
            shared_set_id="500",
            name="New List Name",
        )
        proposal = json.loads(propose_res)
        name_item = next(
            i for i in proposal["change_items"] if i["field_readable"] == "Name"
        )
        self.assertEqual(name_item["original_value_readable"], "Old List")
        self.assertEqual(name_item["value_readable"], "New List Name")

        fields = {
            i["field_readable"]: i["value_readable"]
            for i in proposal["change_items"]
        }
        self.assertIn(
            "Brand Search (101)",
            fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )

        result = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="UPDATE",
            shared_set_id="500",
            name="New List Name",
            validate_only=False,
            checksum=proposal["checksum"],
        )
        commit_req = (
            self.mock_shared_set_service.mutate_shared_sets.call_args.kwargs[
                "request"
            ]
        )
        op = commit_req.operations[0]
        self.assertEqual(
            op.update.resource_name, "customers/1234567890/sharedSets/500"
        )
        self.assertEqual(op.update.name, "New List Name")
        self.assertEqual(list(op.update_mask.paths), ["name"])
        self.assertIn("Successfully updated shared negative set", result)

    @patch("ads_mcp.utils.get_googleads_client")
    def test_remove_shared_negative_set_warns_when_in_use(
        self, mock_get_client
    ):
        """Tests REMOVE surfaces blast radius and in-use warning when reference_count > 0."""
        mock_get_client.return_value = self.mock_client

        def gaql_side_effect(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "500", "Legacy Negs", reference_count=2
                            )
                        ]
                    )
                ]
            if "FROM campaign_shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_campaign_row("101", "Brand Search"),
                            _make_campaign_row("102", "Paused Camp", "PAUSED"),
                        ]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = gaql_side_effect

        propose_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="REMOVE",
            shared_set_id="500",
        )
        proposal = json.loads(propose_res)
        fields = {
            i["field_readable"]: i["value_readable"]
            for i in proposal["change_items"]
        }
        self.assertIn("Warning: Shared Set In Use", fields)
        self.assertIn(
            "1 ENABLED campaign(s) (out of 2 total attached): Brand Search (101)",
            fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )

        result = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="REMOVE",
            shared_set_id="500",
            validate_only=False,
            checksum=proposal["checksum"],
        )
        commit_req = (
            self.mock_shared_set_service.mutate_shared_sets.call_args.kwargs[
                "request"
            ]
        )
        self.assertEqual(
            commit_req.operations[0].remove,
            "customers/1234567890/sharedSets/500",
        )
        self.assertIn("Successfully removed shared negative set", result)

    @patch("ads_mcp.utils.get_googleads_client")
    def test_attach_and_detach_campaigns_with_conflict_detection(
        self, mock_get_client
    ):
        """Tests batch ATTACH_TO_CAMPAIGNS (with positive-keyword conflict warning) and DETACH_FROM_CAMPAIGNS."""
        mock_get_client.return_value = self.mock_client

        def gaql_side_effect(*, customer_id, query):
            if "FROM shared_set" in query:
                return [_make_batch([_make_shared_set_row("500", "Comp Negs")])]
            if "FROM campaign " in query:
                return [
                    _make_batch(
                        [
                            _make_campaign_row(
                                "101", "Brand Search", "ENABLED"
                            ),
                            _make_campaign_row("102", "Draft Camp", "PAUSED"),
                        ]
                    )
                ]
            if "FROM shared_criterion" in query:
                return [_make_batch([_make_shared_kw_row("free", "BROAD")])]
            if "FROM ad_group_criterion" in query:
                return [
                    _make_batch([_make_positive_kw_row("free demo", "EXACT")])
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = gaql_side_effect

        propose_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_CAMPAIGNS",
            shared_set_id="500",
            campaign_ids=["101", 102],
        )
        proposal = json.loads(propose_res)
        fields = {
            i["field_readable"]: i["value_readable"]
            for i in proposal["change_items"]
        }
        self.assertIn(
            "1 ENABLED campaign(s) (out of 2 target campaigns): Brand Search (101)",
            fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )
        self.assertIn("Warning: Positive Keyword Conflicts", fields)
        self.assertIn(
            "free demo", fields["Warning: Positive Keyword Conflicts"]
        )

        attach_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_CAMPAIGNS",
            shared_set_id="500",
            campaign_ids=["101", 102],
            validate_only=False,
            checksum=proposal["checksum"],
        )
        commit_req = self.mock_campaign_shared_set_service.mutate_campaign_shared_sets.call_args.kwargs[
            "request"
        ]
        self.assertEqual(len(commit_req.operations), 2)
        self.assertEqual(
            commit_req.operations[0].create.campaign,
            "customers/1234567890/campaigns/101",
        )
        self.assertEqual(
            commit_req.operations[0].create.shared_set,
            "customers/1234567890/sharedSets/500",
        )
        self.assertIn(
            "Successfully attached shared negative set 500 to 2 campaign(s)",
            attach_res,
        )

        # DETACH_FROM_CAMPAIGNS
        detach_propose = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="DETACH_FROM_CAMPAIGNS",
            shared_set_id="500",
            campaign_ids=["101", "102"],
        )
        detach_checksum = json.loads(detach_propose)["checksum"]
        detach_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="DETACH_FROM_CAMPAIGNS",
            shared_set_id="500",
            campaign_ids=["101", "102"],
            validate_only=False,
            checksum=detach_checksum,
        )
        detach_req = self.mock_campaign_shared_set_service.mutate_campaign_shared_sets.call_args.kwargs[
            "request"
        ]
        self.assertEqual(
            detach_req.operations[0].remove,
            "customers/1234567890/campaignSharedSets/101~500",
        )
        self.assertEqual(
            detach_req.operations[1].remove,
            "customers/1234567890/campaignSharedSets/102~500",
        )
        self.assertIn(
            "Successfully detached shared negative set 500 from 2 campaign(s)",
            detach_res,
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_attach_and_detach_account_level_negative_keywords_and_placements(
        self, mock_get_client
    ):
        """Tests ATTACH_TO_ACCOUNT and DETACH_FROM_ACCOUNT for ACCOUNT_LEVEL_NEGATIVE_KEYWORDS and NEGATIVE_PLACEMENTS."""
        mock_get_client.return_value = self.mock_client

        # 1. ACCOUNT_LEVEL_NEGATIVE_KEYWORDS -> negative_keyword_list
        def acct_kw_gaql(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "600",
                                "Account Neg KWs",
                                type_name="ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
                            )
                        ]
                    )
                ]
            if "FROM campaign" in query:
                return [
                    _make_batch(
                        [
                            _make_campaign_row("101", "PMax", "ENABLED"),
                            _make_campaign_row("102", "Search", "ENABLED"),
                        ]
                    )
                ]
            if "FROM customer_negative_criterion" in query:
                return [
                    _make_batch(
                        [
                            _make_account_criterion_row(
                                "customers/1234567890/customerNegativeCriteria/9001",
                                "customers/1234567890/sharedSets/600",
                            )
                        ]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = acct_kw_gaql

        propose_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_ACCOUNT",
            shared_set_id="600",
        )
        proposal = json.loads(propose_res)
        fields = {
            i["field_readable"]: i["value_readable"]
            for i in proposal["change_items"]
        }
        self.assertIn(
            "Account-wide: 2 ENABLED campaign(s): PMax (101), Search (102)",
            fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )

        attach_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_ACCOUNT",
            shared_set_id="600",
            validate_only=False,
            checksum=proposal["checksum"],
        )
        attach_req = self.mock_cnc_service.mutate_customer_negative_criteria.call_args.kwargs[
            "request"
        ]
        self.assertEqual(
            attach_req.operations[0].create.negative_keyword_list.shared_set,
            "customers/1234567890/sharedSets/600",
        )
        self.assertIn("CustomerNegativeCriterion ID: 9001", attach_res)

        # DETACH_FROM_ACCOUNT resolves CustomerNegativeCriterion RN
        detach_prop = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="DETACH_FROM_ACCOUNT",
            shared_set_id="600",
        )
        detach_res = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="DETACH_FROM_ACCOUNT",
            shared_set_id="600",
            validate_only=False,
            checksum=json.loads(detach_prop)["checksum"],
        )
        detach_req = self.mock_cnc_service.mutate_customer_negative_criteria.call_args.kwargs[
            "request"
        ]
        self.assertEqual(
            detach_req.operations[0].remove,
            "customers/1234567890/customerNegativeCriteria/9001",
        )
        self.assertIn("Removed CustomerNegativeCriterion ID: 9001", detach_res)

        # 2. NEGATIVE_PLACEMENTS -> placement_list
        def acct_pl_gaql(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "700",
                                "Account Neg Placements",
                                type_name="NEGATIVE_PLACEMENTS",
                            )
                        ]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = acct_pl_gaql
        pl_prop = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_ACCOUNT",
            shared_set_id="700",
        )
        sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_ACCOUNT",
            shared_set_id="700",
            validate_only=False,
            checksum=json.loads(pl_prop)["checksum"],
        )
        pl_req = self.mock_cnc_service.mutate_customer_negative_criteria.call_args.kwargs[
            "request"
        ]
        self.assertEqual(
            pl_req.operations[0].create.placement_list.shared_set,
            "customers/1234567890/sharedSets/700",
        )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_least_privilege_and_type_mismatch_rejections(
        self, mock_get_client
    ):
        """Refuses non-negative shared sets, wrong campaign/account attach combos, and missing account links."""
        mock_get_client.return_value = self.mock_client

        # Non-negative shared set (BRANDS) rejected
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [_make_shared_set_row("500", "Brands", type_name="BRANDS")]
            )
        ]
        with self.assertRaisesRegex(
            ToolError, "only manages negative shared sets"
        ):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="REMOVE",
                shared_set_id="500",
            )
        self.mock_shared_set_service.mutate_shared_sets.assert_not_called()

        # ACCOUNT_LEVEL_NEGATIVE_KEYWORDS rejected for ATTACH_TO_CAMPAIGNS
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_shared_set_row(
                        "600",
                        "Acct List",
                        type_name="ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
                    )
                ]
            )
        ]
        with self.assertRaisesRegex(ToolError, "ATTACH_TO_ACCOUNT"):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="ATTACH_TO_CAMPAIGNS",
                shared_set_id="600",
                campaign_ids=["101"],
            )

        # NEGATIVE_KEYWORDS rejected for ATTACH_TO_ACCOUNT
        self.mock_ga_service.search_stream.return_value = [
            _make_batch(
                [
                    _make_shared_set_row(
                        "500", "Camp List", type_name="NEGATIVE_KEYWORDS"
                    )
                ]
            )
        ]
        with self.assertRaisesRegex(ToolError, "ATTACH_TO_CAMPAIGNS"):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="ATTACH_TO_ACCOUNT",
                shared_set_id="500",
            )

        # DETACH_FROM_ACCOUNT when not currently attached raises clear ToolError
        def unattached_gaql(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "600",
                                "Unattached Acct",
                                type_name="ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
                            )
                        ]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = unattached_gaql
        with self.assertRaisesRegex(
            ToolError, "not currently attached at the account level"
        ):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="DETACH_FROM_ACCOUNT",
                shared_set_id="600",
            )

        # Fail-closed when GAQL verification fails
        self.mock_ga_service.search_stream.side_effect = RuntimeError("down")
        with self.assertRaisesRegex(ToolError, "Unable to verify shared set"):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="REMOVE",
                shared_set_id="500",
            )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_checksum_enforcement_zero_api_calls_on_invalid_checksum(
        self, mock_get_client
    ):
        """Missing or mismatched checksum fails before invoking any Google Ads RPC."""
        mock_get_client.return_value = self.mock_client

        with self.assertRaisesRegex(ToolError, "checksum"):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="DETACH_FROM_ACCOUNT",
                shared_set_id="600",
                validate_only=False,
            )
        self.mock_ga_service.search_stream.assert_not_called()
        self.mock_cnc_service.mutate_customer_negative_criteria.assert_not_called()

        with self.assertRaisesRegex(ToolError, "mismatched checksum"):
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="CREATE",
                name="My List",
                shared_set_type="NEGATIVE_KEYWORDS",
                validate_only=False,
                checksum="0" * 64,
            )
        self.mock_shared_set_service.mutate_shared_sets.assert_not_called()

    def test_input_validation_and_injection_prevention(self):
        """Tests strict validation for names, enums, IDs, forbidden params, and batch limits."""
        with self.assertRaisesRegex(ToolError, "customer_id"):
            sns.manage_shared_negative_sets(
                customer_id="abc",
                operation="CREATE",
                name="Test",
                shared_set_type="NEGATIVE_KEYWORDS",
            )

        with self.assertRaisesRegex(ToolError, "Invalid operation"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="DELETE",
                shared_set_id="500",
            )

        with self.assertRaisesRegex(ToolError, "Invalid shared_set_type"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="CREATE",
                name="Brands",
                shared_set_type="BRANDS",
            )

        # Empty or >255-byte UTF-8 name rejected
        with self.assertRaisesRegex(ToolError, "non-empty"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="CREATE",
                name="   ",
                shared_set_type="NEGATIVE_KEYWORDS",
            )
        with self.assertRaisesRegex(ToolError, "255 UTF-8 bytes"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="CREATE",
                name="é" * 130,  # 260 UTF-8 bytes
                shared_set_type="NEGATIVE_KEYWORDS",
            )

        # Immutable shared_set_type rejected on UPDATE
        with self.assertRaisesRegex(ToolError, "immutable"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="UPDATE",
                shared_set_id="500",
                name="New",
                shared_set_type="NEGATIVE_KEYWORDS",
            )

        # GAQL injection rejected in shared_set_id and campaign_ids
        with self.assertRaises(ToolError):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="REMOVE",
                shared_set_id="500 OR 1=1",
            )
        with self.assertRaises(ToolError):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="ATTACH_TO_CAMPAIGNS",
                shared_set_id="500",
                campaign_ids=["101", "102; DROP"],
            )

        # Duplicate campaign IDs rejected
        with self.assertRaisesRegex(ToolError, "Duplicate ID"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="ATTACH_TO_CAMPAIGNS",
                shared_set_id="500",
                campaign_ids=["101", 101],
            )

        # Batch ceiling exceeded
        with self.assertRaisesRegex(ToolError, "maximum batch size"):
            sns.manage_shared_negative_sets(
                customer_id="123",
                operation="ATTACH_TO_CAMPAIGNS",
                shared_set_id="500",
                campaign_ids=list(range(1, helpers.MAX_BATCH_SIZE + 2)),
            )

    @patch("ads_mcp.utils.get_googleads_client")
    def test_attach_to_account_conflicts_and_placement_remove_dual_blast_radius(
        self, mock_get_client
    ):
        """Tests account-level conflict warnings and NEGATIVE_PLACEMENTS dual campaign+account blast radius."""
        mock_get_client.return_value = self.mock_client

        # Account-level negative keyword conflicts
        def acct_conflict_gaql(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "600",
                                "Acct Negs",
                                type_name="ACCOUNT_LEVEL_NEGATIVE_KEYWORDS",
                            )
                        ]
                    )
                ]
            if "FROM campaign" in query:
                return [_make_batch([_make_campaign_row("101", "Brand")])]
            if "FROM shared_criterion" in query:
                return [_make_batch([_make_shared_kw_row("demo", "PHRASE")])]
            if "FROM ad_group_criterion" in query:
                return [
                    _make_batch(
                        [_make_positive_kw_row("book a demo", "PHRASE")]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = acct_conflict_gaql
        prop = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="ATTACH_TO_ACCOUNT",
            shared_set_id="600",
        )
        fields = {
            i["field_readable"]: i["value_readable"]
            for i in json.loads(prop)["change_items"]
        }
        self.assertIn("Warning: Positive Keyword Conflicts", fields)
        self.assertIn(
            "book a demo", fields["Warning: Positive Keyword Conflicts"]
        )

        # NEGATIVE_PLACEMENTS attached at both campaign and account level
        def dual_placement_gaql(*, customer_id, query):
            if "FROM shared_set" in query:
                return [
                    _make_batch(
                        [
                            _make_shared_set_row(
                                "700",
                                "Bad Sites",
                                type_name="NEGATIVE_PLACEMENTS",
                                reference_count=1,
                            )
                        ]
                    )
                ]
            if "FROM campaign_shared_set" in query:
                return [_make_batch([_make_campaign_row("101", "Display 1")])]
            if "FROM customer_negative_criterion" in query:
                return [
                    _make_batch(
                        [
                            _make_account_criterion_row(
                                "customers/1234567890/customerNegativeCriteria/88",
                                "customers/1234567890/sharedSets/700",
                                is_placement_list=True,
                            )
                        ]
                    )
                ]
            if "FROM campaign" in query:
                return [
                    _make_batch(
                        [
                            _make_campaign_row("101", "Display 1"),
                            _make_campaign_row("102", "PMax 1"),
                        ]
                    )
                ]
            return []

        self.mock_ga_service.search_stream.side_effect = dual_placement_gaql
        rem_prop = sns.manage_shared_negative_sets(
            customer_id="1234567890",
            operation="REMOVE",
            shared_set_id="700",
        )
        rem_fields = {
            i["field_readable"]: i["value_readable"]
            for i in json.loads(rem_prop)["change_items"]
        }
        self.assertIn(
            "Display 1 (101)",
            rem_fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
        )
        self.assertIn(
            "also attached account-wide",
            rem_fields["Scope Blast Radius (Affected ENABLED Campaigns)"],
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
            sns.manage_shared_negative_sets(
                customer_id="1234567890",
                operation="REMOVE",
                shared_set_id="500",
            )


if __name__ == "__main__":
    unittest.main()
