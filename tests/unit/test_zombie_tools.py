from unittest.mock import call, patch

import pytest
from finops_agent.app_utils.zombie_tools import clear_zombie_cache, list_zombie_resources
from finops_agent.config import settings


@pytest.fixture(autouse=True)
def clean_zombie_cache():
    clear_zombie_cache()
    yield
    clear_zombie_cache()


@patch("finops_agent.app_utils.zombie_tools.get_active_billing_projects")
@patch("finops_agent.app_utils.zombie_tools.list_billing_projects")
@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_no_org(mock_search, mock_list_projects, mock_get_active_projects):
    mock_get_active_projects.return_value = []
    mock_list_projects.return_value = ["project-a", "project-b"]

    # Mock search to return different results per project
    import threading

    mock_lock = threading.Lock()
    original_call = mock_search.__call__

    def locked_call(*args, **kwargs):
        with mock_lock:
            return original_call(*args, **kwargs)

    mock_search.__call__ = locked_call

    def side_effect(scope, category):
        if scope == "projects/project-a":
            return [{"name": "fake_disk_a"}]
        elif scope == "projects/project-b":
            return [{"name": "fake_disk_b"}]
        return []

    mock_search.side_effect = side_effect

    # Store old values
    old_billing_account = settings.google_cloud_billing_account
    old_org = settings.google_cloud_organization

    settings.google_cloud_billing_account = "012345-ABCDEF-012345"
    settings.google_cloud_organization = None  # Force the fallback loop

    try:
        results = list_zombie_resources("UNATTACHED_DISKS")

        assert len(results) == 2
        assert any(r["name"] == "fake_disk_a" for r in results)
        assert any(r["name"] == "fake_disk_b" for r in results)

        mock_list_projects.assert_called_once_with("billingAccounts/012345-ABCDEF-012345")
        assert mock_search.call_count == 2
    finally:
        # Restore old values
        settings.google_cloud_billing_account = old_billing_account
        settings.google_cloud_organization = old_org


@patch("finops_agent.app_utils.zombie_tools.get_active_billing_projects")
@patch("finops_agent.app_utils.zombie_tools.get_projects_in_org")
@patch("finops_agent.app_utils.zombie_tools.list_billing_projects")
@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_with_org_optimized(
    mock_search, mock_list_projects, mock_get_org_projects, mock_get_active_projects
):
    """Test that projects in the org are skipped during individual project search."""
    mock_get_active_projects.return_value = []
    mock_list_projects.return_value = ["project-in-org", "project-outside-org"]
    mock_get_org_projects.return_value = {"project-in-org"}

    # Mock search results
    def side_effect(scope, category):
        if scope == "organizations/123456789":
            return [{"name": "disk_in_org"}]
        elif scope == "projects/project-outside-org":
            return [{"name": "disk_outside_org"}]
        return []

    mock_search.side_effect = side_effect

    # Store old values
    old_org = settings.google_cloud_organization
    settings.google_cloud_organization = "123456789"

    try:
        results = list_zombie_resources("UNATTACHED_DISKS")

        assert len(results) == 2
        assert any(r["name"] == "disk_in_org" for r in results)
        assert any(r["name"] == "disk_outside_org" for r in results)

        # Verify calls
        mock_search.assert_any_call(scope="organizations/123456789", category="UNATTACHED_DISKS")
        mock_search.assert_any_call(
            scope="projects/project-outside-org", category="UNATTACHED_DISKS"
        )

        # CRITICAL: Verify project-in-org was NOT searched individually
        inside_project_call = call(scope="projects/project-in-org", category="UNATTACHED_DISKS")
        assert inside_project_call not in mock_search.call_args_list
    finally:
        # Restore old values
        settings.google_cloud_organization = old_org


@patch("finops_agent.app_utils.zombie_tools._get_bq_client")
def test_get_active_billing_projects(mock_get_bq_client):
    from unittest.mock import MagicMock

    from finops_agent.app_utils.zombie_tools import get_active_billing_projects

    mock_client = MagicMock()
    mock_get_bq_client.return_value = mock_client

    mock_row_1 = MagicMock()
    mock_row_1.id = "active-project-1"
    mock_row_2 = MagicMock()
    mock_row_2.id = "active-project-2"

    mock_job = MagicMock()
    mock_job.result.return_value = [mock_row_1, mock_row_2]
    mock_client.query.return_value = mock_job

    projects = get_active_billing_projects()

    assert projects == ["active-project-1", "active-project-2"]
    mock_client.query.assert_called_once()


@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_scoped_project(mock_search):
    mock_search.return_value = [{"name": "fake_disk_scoped"}]

    results = list_zombie_resources("UNATTACHED_DISKS", project_id="my-scoped-project")

    assert len(results) == 1
    assert results[0]["name"] == "fake_disk_scoped"

    mock_search.assert_called_once_with(
        scope="projects/my-scoped-project", category="UNATTACHED_DISKS"
    )


@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_state_cache(mock_search):
    import time
    from unittest.mock import MagicMock

    from google.adk.tools import ToolContext

    mock_search.return_value = [{"name": "state_cached_disk"}]
    mock_context = MagicMock(spec=ToolContext)
    mock_context.user_id = "test-user"
    mock_context.session_id = "test-session"
    mock_context.state = {"allowed_projects": ["my-scoped-project"]}

    # First call - cache miss
    results1 = list_zombie_resources(
        "UNATTACHED_DISKS", project_id="my-scoped-project", tool_context=mock_context
    )
    assert len(results1) == 1
    assert results1[0]["name"] == "state_cached_disk"
    mock_search.assert_called_once()

    # Verify it was added to session state
    state_key = "zombies_UNATTACHED_DISKS_my-scoped-project"
    assert state_key in mock_context.state
    expiry, data = mock_context.state[state_key]
    assert data == results1
    assert expiry > time.time()

    # Second call - session state cache hit
    mock_search.reset_mock()
    results2 = list_zombie_resources(
        "UNATTACHED_DISKS", project_id="my-scoped-project", tool_context=mock_context
    )
    assert results2 == results1
    mock_search.assert_not_called()


@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_evicts_expired_global_cache(mock_search):
    """Verify expired global zombie cache entries are purged on lookup."""
    import time

    from finops_agent.app_utils.zombie_tools import _ZOMBIE_CACHE

    now = time.time()
    _ZOMBIE_CACHE[("IDLE_IPS", "expired-proj", None)] = (now - 10, [{"name": "stale"}])
    _ZOMBIE_CACHE[("UNATTACHED_DISKS", "fresh-proj", None)] = (now + 60, [{"name": "fresh"}])

    res = list_zombie_resources("UNATTACHED_DISKS", project_id="fresh-proj")

    assert res == [{"name": "fresh"}]
    assert ("IDLE_IPS", "expired-proj", None) not in _ZOMBIE_CACHE
    assert ("UNATTACHED_DISKS", "fresh-proj", None) in _ZOMBIE_CACHE
    mock_search.assert_not_called()


@patch("finops_agent.app_utils.zombie_tools.get_active_billing_projects")
@patch("finops_agent.app_utils.zombie_tools.list_billing_projects")
@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_global_cache_enforces_allowed_projects(
    mock_search, mock_list_projects, mock_get_active_projects
):
    """Verify global _ZOMBIE_CACHE never leaks cached resources across project scopes."""
    from unittest.mock import MagicMock

    from google.adk.tools import ToolContext

    old_org = settings.google_cloud_organization
    settings.google_cloud_organization = None
    try:
        # 1. Warm global cache for proj-a without user context
        mock_search.return_value = [{"name": "//compute.googleapis.com/projects/proj-a/disks/d1"}]
        unscoped = list_zombie_resources("UNATTACHED_DISKS", project_id="proj-a")
        assert len(unscoped) == 1

        # User B (only allowed proj-b) requests proj-a -> must get Unauthorized, not cached proj-a data
        user_b_ctx = MagicMock(spec=ToolContext)
        user_b_ctx.user_id = "user-b@example.com"
        user_b_ctx.state = {"allowed_projects": ["proj-b"]}
        denied = list_zombie_resources(
            "UNATTACHED_DISKS", project_id="proj-a", tool_context=user_b_ctx
        )
        assert denied and "Unauthorized" in denied[0]["error"]

        # 2. Warm global cache without project_id (as dashboard_data.py does with tool_context=None)
        mock_get_active_projects.return_value = []
        mock_list_projects.return_value = ["proj-a"]
        all_res = list_zombie_resources("UNATTACHED_DISKS")
        assert len(all_res) == 1

        # Zero-project user must receive [] instead of cached org/billing-wide results
        zero_ctx = MagicMock(spec=ToolContext)
        zero_ctx.user_id = "zero@example.com"
        zero_ctx.state = {"allowed_projects": []}
        assert list_zombie_resources("UNATTACHED_DISKS", tool_context=zero_ctx) == []
    finally:
        settings.google_cloud_organization = old_org


@patch("finops_agent.app_utils.project_discovery.get_user_accessible_projects")
@patch("finops_agent.app_utils.zombie_tools.search_zombie_resources")
def test_list_zombie_resources_none_state_and_per_project_cache_sharing(
    mock_search, mock_get_projects
):
    """Verify state=None does not raise TypeError and authorised users share per-project cache."""
    from unittest.mock import MagicMock

    from google.adk.tools import ToolContext

    mock_get_projects.return_value = {"proj-a"}
    mock_search.return_value = [{"name": "//compute.googleapis.com/projects/proj-a/disks/d1"}]

    ctx_none_state = MagicMock(spec=ToolContext)
    ctx_none_state.user_id = "user-a@example.com"
    ctx_none_state.state = None
    res_a = list_zombie_resources(
        "UNATTACHED_DISKS", project_id="proj-a", tool_context=ctx_none_state
    )
    assert len(res_a) == 1

    # Different user with different unrelated projects, both authorised for proj-a -> cache hit
    ctx_b = MagicMock(spec=ToolContext)
    ctx_b.user_id = "user-b@example.com"
    ctx_b.state = {"allowed_projects": ["proj-a", "proj-b"]}
    res_b = list_zombie_resources("UNATTACHED_DISKS", project_id="proj-a", tool_context=ctx_b)
    assert res_b == res_a
    assert mock_search.call_count == 1
