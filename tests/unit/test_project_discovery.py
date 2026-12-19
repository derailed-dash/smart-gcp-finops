from unittest.mock import ANY, MagicMock, patch

import pytest
from finops_agent.app_utils.cai_utils import clear_services_cache
from finops_agent.app_utils.project_discovery import (
    _BILLING_PROJECTS_CACHE,
    _ORG_PROJECTS_CACHE,
    _USER_PROJECTS_CACHE,
    get_projects_in_org,
    list_billing_projects,
)


@pytest.fixture(autouse=True)
def setup_teardown():
    clear_services_cache()
    _BILLING_PROJECTS_CACHE.clear()
    _ORG_PROJECTS_CACHE.clear()
    yield
    clear_services_cache()
    _BILLING_PROJECTS_CACHE.clear()
    _ORG_PROJECTS_CACHE.clear()


@patch("googleapiclient.discovery.build")
def test_list_billing_projects_success(mock_build):
    """Test successful project discovery for a billing account."""
    # Setup mock
    mock_service = MagicMock()
    mock_build.return_value = mock_service

    mock_list_request = mock_service.billingAccounts().projects().list()
    mock_list_request.execute.return_value = {
        "projectBillingInfo": [{"projectId": "project-1"}, {"projectId": "project-2"}]
    }

    # Ensure pagination terminates
    mock_service.billingAccounts().projects().list_next.return_value = None

    # Execute
    projects = list_billing_projects("billingAccounts/012345-ABCDEF-012345")

    # Verify
    assert projects == ["project-1", "project-2"]
    mock_build.assert_called_with("cloudbilling", "v1", credentials=ANY, cache_discovery=False)


@patch("googleapiclient.discovery.build")
def test_list_billing_projects_empty(mock_build):
    """Test project discovery when no projects are found."""
    mock_service = MagicMock()
    mock_build.return_value = mock_service

    mock_list_request = mock_service.billingAccounts().projects().list()
    mock_list_request.execute.return_value = {}

    # Ensure pagination terminates
    mock_service.billingAccounts().projects().list_next.return_value = None

    projects = list_billing_projects("billingAccounts/012345-ABCDEF-012345")

    assert projects == []


@patch("googleapiclient.discovery.build")
def test_get_projects_in_org_success(mock_build):
    """Test successful project listing within an organization."""
    mock_service = MagicMock()
    mock_build.return_value = mock_service

    mock_search_request = mock_service.v1().searchAllResources()
    mock_search_request.execute.return_value = {
        "results": [
            {"name": "//cloudresourcemanager.googleapis.com/projects/org-project-1"},
            {"name": "//cloudresourcemanager.googleapis.com/projects/org-project-2"},
        ]
    }
    # Ensure pagination terminates
    mock_service.v1().searchAllResources_next.return_value = None

    projects = get_projects_in_org("123456789")

    assert projects == {"org-project-1", "org-project-2"}
    mock_build.assert_called_with("cloudasset", "v1", credentials=ANY, cache_discovery=False)


@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_org(mock_settings, mock_get_service):
    """Test get_user_accessible_projects using organization Cloud Asset IAM policy search."""
    from finops_agent.app_utils.project_discovery import (
        _USER_PROJECTS_CACHE,
        get_user_accessible_projects,
    )

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = "123456789"
    mock_settings.google_cloud_billing_account = None

    mock_service = MagicMock()
    mock_get_service.return_value = mock_service

    # Setup searchAllIamPolicies response
    mock_request = mock_service.v1().searchAllIamPolicies()
    mock_request.execute.return_value = {
        "results": [
            {"resource": "//cloudresourcemanager.googleapis.com/projects/allowed-project-1"},
            {"resource": "//cloudresourcemanager.googleapis.com/projects/allowed-project-2"},
        ]
    }
    mock_service.v1().searchAllIamPolicies_next.return_value = None

    projects = get_user_accessible_projects("test-user@example.com")
    assert projects == {"allowed-project-1", "allowed-project-2"}


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_standalone(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """Test get_user_accessible_projects in standalone mode using project-level IAM policies."""
    from finops_agent.app_utils.project_discovery import get_user_accessible_projects

    # Ensure asset_v1 client raises an error to trigger CRM fallback
    mock_asset_inst = MagicMock()
    mock_asset_inst.search_all_iam_policies.side_effect = Exception("Asset API forbidden")
    mock_get_asset_client.return_value = mock_asset_inst

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = None
    mock_settings.google_cloud_billing_account = "012345-ABCDEF-012345"

    mock_list_billing.return_value = ["proj-a", "proj-b"]

    mock_service = MagicMock()
    mock_get_service.return_value = mock_service

    # Configure getIamPolicy responses:
    # User has access to proj-a, but not proj-b
    mock_policy_a = {
        "bindings": [{"role": "roles/viewer", "members": ["user:test-user@example.com"]}]
    }
    mock_policy_b = {
        "bindings": [{"role": "roles/viewer", "members": ["user:some-other-user@example.com"]}]
    }

    def get_iam_policy_side_effect(resource):
        req = MagicMock()
        if resource == "proj-a":
            req.execute.return_value = mock_policy_a
        else:
            req.execute.return_value = mock_policy_b
        return req

    mock_service.projects().getIamPolicy.side_effect = get_iam_policy_side_effect

    projects = get_user_accessible_projects("test-user@example.com")
    assert projects == {"proj-a"}


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_cli_user(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """Test that 'cli-user' is mapped to settings.local_developer_email."""
    from finops_agent.app_utils.project_discovery import get_user_accessible_projects

    mock_asset_inst = MagicMock()
    mock_asset_inst.search_all_iam_policies.side_effect = Exception("Asset API forbidden")
    mock_get_asset_client.return_value = mock_asset_inst

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = None
    mock_settings.google_cloud_billing_account = "012345-ABCDEF-012345"
    mock_settings.local_developer_email = "test-user@example.com"

    mock_list_billing.return_value = ["proj-a"]

    mock_service = MagicMock()
    mock_get_service.return_value = mock_service

    mock_policy_a = {
        "bindings": [{"role": "roles/viewer", "members": ["user:test-user@example.com"]}]
    }
    mock_service.projects().getIamPolicy().execute.return_value = mock_policy_a

    with patch.dict("os.environ", {"K_SERVICE": "", "AGENT_RUNTIME_ID": ""}):
        projects = get_user_accessible_projects("cli-user")
    assert projects == {"proj-a"}

    _USER_PROJECTS_CACHE.clear()
    with patch.dict("os.environ", {"AGENT_RUNTIME_ID": "projects/123/locations/eu/engines/456"}):
        assert get_user_accessible_projects("cli-user") == set()


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_includes_orgless_and_filters_deleted(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """Test that get_user_accessible_projects merges billing-linked (orgless) projects

    and excludes projects that are deleted/inactive according to Cloud Resource Manager.
    """
    from finops_agent.app_utils.project_discovery import (
        _USER_PROJECTS_CACHE,
        get_user_accessible_projects,
    )

    mock_asset_inst = MagicMock()
    mock_asset_inst.search_all_iam_policies.side_effect = Exception("Asset API forbidden")
    mock_get_asset_client.return_value = mock_asset_inst

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = "123456789"
    mock_settings.google_cloud_billing_account = "012345-ABCDEF-012345"

    # Mock list_billing_projects to return both an active orgless project and a deleted project
    mock_list_billing.return_value = ["active-orgless-project", "deleted-tf-generator-prd"]

    # Mock get_service for cloudasset and cloudresourcemanager
    mock_asset_service = MagicMock()
    mock_crm_service = MagicMock()

    def get_service_side_effect(name, version):
        if name == "cloudasset":
            return mock_asset_service
        return mock_crm_service

    mock_get_service.side_effect = get_service_side_effect

    # 1. Cloud Asset searchAllIamPolicies returns org project
    mock_asset_req = mock_asset_service.v1().searchAllIamPolicies()
    mock_asset_req.execute.return_value = {
        "results": [
            {"resource": "//cloudresourcemanager.googleapis.com/projects/active-org-project"},
            {"resource": "//cloudresourcemanager.googleapis.com/projects/deleted-tf-generator-prd"},
        ]
    }
    mock_asset_service.v1().searchAllIamPolicies_next.return_value = None

    # 2. Cloud Resource Manager projects.list(filter="lifecycleState:ACTIVE") returns ONLY active projects
    mock_crm_list_req = mock_crm_service.projects().list()
    mock_crm_list_req.execute.return_value = {
        "projects": [
            {"projectId": "active-org-project", "lifecycleState": "ACTIVE"},
            {"projectId": "active-orgless-project", "lifecycleState": "ACTIVE"},
        ]
    }
    mock_crm_service.projects().list_next.return_value = None

    # Mock getIamPolicy for billing-linked project check
    mock_crm_service.projects().getIamPolicy().execute.return_value = {
        "bindings": [{"role": "roles/viewer", "members": ["user:test-user@example.com"]}]
    }

    projects = get_user_accessible_projects("test-user@example.com")

    # Verify: active-org-project and active-orgless-project must be included
    assert "active-org-project" in projects
    assert "active-orgless-project" in projects

    # Verify: deleted-tf-generator-prd MUST be excluded
    assert "deleted-tf-generator-prd" not in projects
    assert projects == {"active-org-project", "active-orgless-project"}


@patch("googleapiclient.discovery.build")
def test_get_projects_in_org_filters_non_active_state(mock_build):
    """Verify get_projects_in_org requests state:ACTIVE and excludes DELETE_REQUESTED entries."""
    mock_service = MagicMock()
    mock_build.return_value = mock_service

    mock_search_request = mock_service.v1().searchAllResources()
    mock_search_request.execute.return_value = {
        "results": [
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/active-proj",
                "state": "ACTIVE",
            },
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/omitted-state-proj",
            },
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/deleting-proj",
                "state": "DELETE_REQUESTED",
            },
        ]
    }
    mock_service.v1().searchAllResources_next.return_value = None

    projects = get_projects_in_org("123456789")

    assert projects == {"active-proj", "omitted-state-proj"}
    mock_service.v1().searchAllResources.assert_called_with(
        scope="organizations/123456789",
        assetTypes=["cloudresourcemanager.googleapis.com/Project"],
        query="state:ACTIVE",
    )


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_preserves_org_projects_when_crm_only_sees_subset(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """Simulates Prod SA: CRM projects.list only returns a subset, while CAI sees all active org projects."""
    from finops_agent.app_utils.project_discovery import (
        _USER_PROJECTS_CACHE,
        get_user_accessible_projects,
    )

    mock_asset_inst = MagicMock()
    mock_asset_inst.search_all_iam_policies.side_effect = Exception("Asset API forbidden")
    mock_get_asset_client.return_value = mock_asset_inst

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = "123456789"
    mock_settings.google_cloud_billing_account = "012345-ABCDEF-012345"

    mock_list_billing.return_value = ["orgless-sandbox-1", "org-finops-prod"]

    mock_asset_service = MagicMock()
    mock_crm_service = MagicMock()

    def get_service_side_effect(name, version):
        if name == "cloudasset":
            return mock_asset_service
        return mock_crm_service

    mock_get_service.side_effect = get_service_side_effect

    # CAI searchAllIamPolicies discovers org projects + deleted project
    mock_asset_service.v1().searchAllIamPolicies().execute.return_value = {
        "results": [
            {"resource": "//cloudresourcemanager.googleapis.com/projects/org-ai-project"},
            {"resource": "//cloudresourcemanager.googleapis.com/projects/org-cloudrun-project"},
            {"resource": "//cloudresourcemanager.googleapis.com/projects/org-finops-prod"},
            {"resource": "//cloudresourcemanager.googleapis.com/projects/deleted-org-project"},
        ]
    }
    mock_asset_service.v1().searchAllIamPolicies_next.return_value = None

    # CAI searchAllResources confirms active org projects (excluding deleted-org-project)
    mock_asset_service.v1().searchAllResources().execute.return_value = {
        "results": [
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/org-ai-project",
                "state": "ACTIVE",
            },
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/org-cloudrun-project",
                "state": "ACTIVE",
            },
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/org-finops-prod",
                "state": "ACTIVE",
            },
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/deleted-org-project",
                "state": "DELETE_REQUESTED",
            },
        ]
    }
    mock_asset_service.v1().searchAllResources_next.return_value = None

    # CRM projects.list (as Prod SA) only sees org-finops-prod and orgless orgless-sandbox-1
    mock_crm_service.projects().list().execute.return_value = {
        "projects": [
            {"projectId": "org-finops-prod", "lifecycleState": "ACTIVE"},
            {"projectId": "orgless-sandbox-1", "lifecycleState": "ACTIVE"},
        ]
    }
    mock_crm_service.projects().list_next.return_value = None

    mock_crm_service.projects().getIamPolicy().execute.return_value = {
        "bindings": [{"role": "roles/viewer", "members": ["user:test-user@example.com"]}]
    }

    projects = get_user_accessible_projects("test-user@example.com")

    assert projects == {
        "org-ai-project",
        "org-cloudrun-project",
        "org-finops-prod",
        "orgless-sandbox-1",
    }
    assert "deleted-org-project" not in projects


@patch("googleapiclient.discovery.build")
def test_list_billing_projects_caches_and_expires(mock_build):
    """Verify list_billing_projects caches results for TTL, returns a copy, and evicts expired entries."""
    import time

    mock_service = MagicMock()
    mock_build.return_value = mock_service
    mock_service.billingAccounts().projects().list().execute.return_value = {
        "projectBillingInfo": [{"projectId": "project-1"}]
    }
    mock_service.billingAccounts().projects().list_next.return_value = None

    first = list_billing_projects("billingAccounts/012345-ABCDEF-012345")
    first.append("mutated-by-caller")
    second = list_billing_projects("billingAccounts/012345-ABCDEF-012345")

    assert second == ["project-1"]
    assert mock_service.billingAccounts().projects().list().execute.call_count == 1

    # Inject expired entry for another account and expire ours
    _BILLING_PROJECTS_CACHE["billingAccounts/expired"] = (time.time() - 10, ["old"])
    _BILLING_PROJECTS_CACHE["billingAccounts/012345-ABCDEF-012345"] = (
        time.time() - 10,
        ["project-1"],
    )

    list_billing_projects("billingAccounts/012345-ABCDEF-012345")
    assert "billingAccounts/expired" not in _BILLING_PROJECTS_CACHE
    assert mock_service.billingAccounts().projects().list().execute.call_count == 2


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_skips_iam_for_org_discovered_projects(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """Scenario B should only check IAM for billing projects not already found via org access."""
    from finops_agent.app_utils.project_discovery import get_user_accessible_projects

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = "123456789"
    mock_settings.google_cloud_billing_account = "012345-ABCDEF-012345"

    mock_asset_service = MagicMock()
    mock_crm_service = MagicMock()

    def get_service_side_effect(name, version):
        return mock_asset_service if name == "cloudasset" else mock_crm_service

    mock_get_service.side_effect = get_service_side_effect

    # User has org-level binding -> has_top_level_access = True
    mock_asset_service.v1().searchAllIamPolicies().execute.return_value = {
        "results": [{"resource": "//cloudresourcemanager.googleapis.com/organizations/123456789"}]
    }
    mock_asset_service.v1().searchAllIamPolicies_next.return_value = None

    mock_asset_service.v1().searchAllResources().execute.return_value = {
        "results": [
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/org-proj-1",
                "state": "ACTIVE",
            },
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/org-proj-2",
                "state": "ACTIVE",
            },
        ]
    }
    mock_asset_service.v1().searchAllResources_next.return_value = None

    # All billing projects are already in the org -> Scenario B must not even instantiate AssetServiceClient
    mock_list_billing.return_value = ["org-proj-1", "org-proj-2"]
    mock_crm_service.projects().list().execute.return_value = {"projects": []}
    mock_crm_service.projects().list_next.return_value = None

    projects = get_user_accessible_projects("admin@example.com")
    assert projects == {"org-proj-1", "org-proj-2"}
    mock_get_asset_client.assert_not_called()
    mock_crm_service.projects().getIamPolicy.assert_not_called()


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_skips_pruning_on_cai_org_failure(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """If CAI org lookup fails transiently, do not prune org projects against a partial CRM list."""
    from finops_agent.app_utils.project_discovery import get_user_accessible_projects

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = "123456789"
    mock_settings.google_cloud_billing_account = None
    mock_list_billing.return_value = []

    mock_asset_service = MagicMock()
    mock_crm_service = MagicMock()
    mock_get_service.side_effect = lambda name, version: (
        mock_asset_service if name == "cloudasset" else mock_crm_service
    )

    mock_asset_service.v1().searchAllIamPolicies().execute.return_value = {
        "results": [
            {"resource": "//cloudresourcemanager.googleapis.com/projects/org-ai-project"},
            {"resource": "//cloudresourcemanager.googleapis.com/projects/org-finops-prod"},
        ]
    }
    mock_asset_service.v1().searchAllIamPolicies_next.return_value = None

    # Transient CAI failure during active-org lookup
    mock_asset_service.v1().searchAllResources().execute.side_effect = RuntimeError("CAI 503")

    # CRM only sees the subset visible to the Prod SA
    mock_crm_service.projects().list().execute.return_value = {
        "projects": [{"projectId": "org-finops-prod", "lifecycleState": "ACTIVE"}]
    }
    mock_crm_service.projects().list_next.return_value = None

    projects = get_user_accessible_projects("test-user@example.com")
    assert projects == {"org-ai-project", "org-finops-prod"}


@patch("finops_agent.app_utils.project_discovery._get_asset_v1_client")
@patch("finops_agent.app_utils.project_discovery.list_billing_projects")
@patch("finops_agent.app_utils.project_discovery.get_service")
@patch("finops_agent.app_utils.project_discovery.settings")
def test_get_user_accessible_projects_skips_pruning_on_crm_failure(
    mock_settings, mock_get_service, mock_list_billing, mock_get_asset_client
):
    """If CRM projects.list fails transiently, do not prune standalone/orgless projects."""
    from finops_agent.app_utils.project_discovery import get_user_accessible_projects

    mock_asset_inst = MagicMock()
    mock_asset_inst.search_all_iam_policies.side_effect = Exception("Asset API forbidden")
    mock_get_asset_client.return_value = mock_asset_inst

    _USER_PROJECTS_CACHE.clear()
    mock_settings.google_cloud_organization = "123456789"
    mock_settings.google_cloud_billing_account = "012345-ABCDEF-012345"
    mock_list_billing.return_value = ["orgless-sandbox-1"]

    mock_asset_service = MagicMock()
    mock_crm_service = MagicMock()
    mock_get_service.side_effect = lambda name, version: (
        mock_asset_service if name == "cloudasset" else mock_crm_service
    )

    mock_asset_service.v1().searchAllIamPolicies().execute.return_value = {
        "results": [
            {"resource": "//cloudresourcemanager.googleapis.com/projects/org-finops-prod"},
        ]
    }
    mock_asset_service.v1().searchAllIamPolicies_next.return_value = None

    mock_asset_service.v1().searchAllResources().execute.return_value = {
        "results": [
            {
                "name": "//cloudresourcemanager.googleapis.com/projects/org-finops-prod",
                "state": "ACTIVE",
            },
        ]
    }
    mock_asset_service.v1().searchAllResources_next.return_value = None

    # Scenario B IAM check confirms access to orgless-sandbox-1
    mock_crm_service.projects().getIamPolicy().execute.return_value = {
        "bindings": [{"role": "roles/viewer", "members": ["user:test-user@example.com"]}]
    }
    # Transient CRM 503 during active-project filtering
    mock_crm_service.projects().list().execute.side_effect = RuntimeError("CRM 503")

    projects = get_user_accessible_projects("test-user@example.com")
    assert projects == {"org-finops-prod", "orgless-sandbox-1"}
