"""Google Cloud project discovery and IAM permission resolution utilities.

What:
    Discovers Google Cloud projects linked to billing accounts or accessible to a specific user principal.

Why:
    Enables the agent and dashboard to discover the user's full Google Cloud infrastructure footprint and enforce
    strict permission-based access boundaries.

How:
    Uses the Cloud Billing API to list billing-linked projects, queries Cloud Asset Inventory IAM policy searches
    for user email permissions, and maintains thread-safe TTL caches for project lists via ``ProjectDiscoveryManager``.
"""

import logging
import os
import threading
import time

from finops_agent.app_utils.cai_utils import get_service
from finops_agent.config import settings

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 600  # 10 minutes


def _get_asset_v1_client():
    from google.cloud import asset_v1

    return asset_v1.AssetServiceClient()


class ProjectDiscoveryManager:
    """Manages thread-safe caching and lookup of user-accessible Google Cloud projects."""

    def __init__(self) -> None:
        self.user_projects_cache: dict[str, tuple[float, set[str]]] = {}
        self.cache_lock = threading.Lock()

    def get_user_accessible_projects(self, user_email: str) -> set[str]:
        """Discovers all project IDs that the given user has access to.

        Uses Cloud Asset Inventory's searchAllIamPolicies if an organization is configured,
        falling back to project-level IAM policy checks for standalone projects.
        """
        if not user_email:
            return set()

        # Map local CLI/ADK test user to the developer's email strictly in local dev mode
        is_remote_runtime = bool(os.getenv("K_SERVICE") or os.getenv("AGENT_RUNTIME_ID"))
        if not is_remote_runtime and (
            user_email in ("cli-user", "test_user") or user_email.startswith("test_user")
        ):
            logger.info(
                "Mapping local CLI user '%s' to developer email: %s",
                user_email,
                settings.local_developer_email,
            )
            user_email = settings.local_developer_email

        if user_email == settings.playground_service_identity:
            playground_projects = {settings.google_cloud_project}
            if settings.google_cloud_billing_project:
                playground_projects.add(settings.google_cloud_billing_project)
            logger.info(
                "Playground identity detected. Restricting access to project(s): %s",
                list(playground_projects),
            )
            return playground_projects

        now = time.time()

        # Read from cache if valid (and sweep expired entries)
        with self.cache_lock:
            expired_users = [
                k for k, (expiry, _) in self.user_projects_cache.items() if now > expiry
            ]
            for ek in expired_users:
                del self.user_projects_cache[ek]
            if user_email in self.user_projects_cache:
                _, cached_projects = self.user_projects_cache[user_email]
                logger.debug("Cache hit for user accessible projects: %s", user_email)
                return cached_projects

        logger.debug(
            "Cache miss for user accessible projects: %s. Performing lookup...", user_email
        )
        projects = set()
        has_top_level_access = False

        # Scenario A: Organization-level discovery using Cloud Asset Inventory
        if settings.google_cloud_organization:
            try:
                service = get_service("cloudasset", "v1")
                scope = f"organizations/{settings.google_cloud_organization}"
                query = f"policy:{user_email}"

                logger.debug("Querying searchAllIamPolicies: scope=%s, query=%s", scope, query)
                request = service.v1().searchAllIamPolicies(scope=scope, query=query)
                max_pages = 100
                page_count = 0
                while request is not None and page_count < max_pages:
                    page_count += 1
                    response = request.execute()
                    if not isinstance(response, dict):
                        break
                    logger.debug(
                        "searchAllIamPolicies returned %d policy bindings.",
                        len(response.get("results", [])),
                    )
                    for result in response.get("results", []):
                        resource = result.get("resource", "")
                        # If user has access at org or folder level, they inherit access
                        if "/organizations/" in resource or "/folders/" in resource:
                            has_top_level_access = True
                        elif "/projects/" in resource:
                            proj_id = resource.split("/projects/")[-1].split("/")[0]
                            projects.add(proj_id)

                    next_req = service.v1().searchAllIamPolicies_next(
                        previous_request=request, previous_response=response
                    )
                    if next_req is request:
                        break
                    request = next_req
            except Exception as e:
                logger.warning(
                    f"Failed to query Cloud Asset IAM policies for organization {settings.google_cloud_organization}: {e}. "
                    "Falling back to project-level check."
                )

        # If the user has top-level organization/folder access, resolve org projects once before
        # Scenario B so we skip redundant per-project IAM RPCs and avoid retrying CAI twice on failure.
        org_active: set[str] | None = None
        org_active_lookup_failed = False
        if has_top_level_access and settings.google_cloud_organization:
            org_active = _fetch_projects_in_org(settings.google_cloud_organization)
            if org_active is None:
                org_active_lookup_failed = True
            else:
                projects.update(org_active)

        # Scenario B: Merge billing-linked projects not already discovered in Scenario A
        if settings.google_cloud_billing_account:
            try:
                billing_account = f"billingAccounts/{settings.google_cloud_billing_account}"
                all_billing_projects = list_billing_projects(billing_account)
            except Exception as be:
                logger.warning(f"Failed to query billing-linked projects: {be}")
                all_billing_projects = []

            remaining_billing_projects = [p for p in all_billing_projects if p not in projects]
            if remaining_billing_projects:
                try:
                    asset_client = _get_asset_v1_client()
                except Exception as asset_err:
                    logger.debug("Failed to instantiate AssetServiceClient: %s", asset_err)
                    asset_client = None

                def check_single_project_access(project_id: str) -> str | None:
                    if asset_client is not None:
                        try:
                            # Try to use Cloud Asset API first (requires roles/cloudasset.viewer)
                            scope = f"projects/{project_id}"
                            query = f"policy: {user_email}"
                            response = asset_client.search_all_iam_policies(
                                request={"scope": scope, "query": query}
                            )
                            has_bindings = False
                            for _ in response:
                                has_bindings = True
                                break

                            if has_bindings:
                                logger.info(
                                    "Confirmed user access to project %s via Asset API searchAllIamPolicies",
                                    project_id,
                                )
                                return project_id
                        except Exception as asset_ex:
                            logger.debug(
                                "Failed to search IAM policies via Asset API for project %s: %s. Trying Cloud Resource Manager...",
                                project_id,
                                asset_ex,
                            )

                    try:
                        crm_service = get_service("cloudresourcemanager", "v1")
                        policy = crm_service.projects().getIamPolicy(resource=project_id).execute()
                        if not isinstance(policy, dict):
                            policy = {}
                        logger.debug(
                            "Fetched IAM policy for project %s. bindings count: %d",
                            project_id,
                            len(policy.get("bindings", [])),
                        )

                        is_member = False
                        user_domain = user_email.split("@")[-1] if "@" in user_email else ""

                        for binding in policy.get("bindings", []):
                            for member in binding.get("members", []):
                                member_lower = member.lower()
                                if (
                                    member_lower == f"user:{user_email.lower()}"
                                    or member_lower == f"group:{user_email.lower()}"
                                    or (
                                        user_domain
                                        and member_lower == f"domain:{user_domain.lower()}"
                                    )
                                ):
                                    is_member = True
                                    break
                            if is_member:
                                break

                        if is_member:
                            return project_id
                    except Exception as ex:
                        logger.warning(
                            f"Failed to verify IAM policy for project {project_id}: {ex}"
                        )
                    return None

                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=10) as executor:
                    for pid in executor.map(
                        check_single_project_access, remaining_billing_projects
                    ):
                        if pid:
                            projects.add(pid)

        # Filter out DELETED / DELETE_REQUESTED projects by unioning:
        # 1. Org-wide ACTIVE projects via Cloud Asset Inventory (uses Org-level roles/cloudasset.viewer,
        #    so service accounts without Org-level roles/browser do not silently drop accessible projects), and
        # 2. Cloud Resource Manager projects.list (covers standalone/orgless projects).
        active_project_ids: set[str] = set()
        if settings.google_cloud_organization:
            if org_active is None and not org_active_lookup_failed:
                org_active = _fetch_projects_in_org(settings.google_cloud_organization)
                if org_active is None:
                    org_active_lookup_failed = True
            if org_active:
                active_project_ids.update(org_active)

        crm_active_lookup_failed = False
        try:
            crm_service = get_service("cloudresourcemanager", "v1")
            active_req = crm_service.projects().list(filter="lifecycleState:ACTIVE")
            max_pages = 100
            page_count = 0
            while active_req is not None and page_count < max_pages:
                page_count += 1
                active_res = active_req.execute()
                if not isinstance(active_res, dict):
                    break
                for p in active_res.get("projects", []):
                    if "projectId" in p:
                        active_project_ids.add(p["projectId"])
                next_req = crm_service.projects().list_next(
                    previous_request=active_req, previous_response=active_res
                )
                if next_req is active_req:
                    break
                active_req = next_req
        except Exception as filter_ex:
            crm_active_lookup_failed = True
            logger.warning(f"Could not filter active projects via Resource Manager: {filter_ex}")

        if active_project_ids and not org_active_lookup_failed and not crm_active_lookup_failed:
            projects = {p for p in projects if p in active_project_ids}
            logger.info(
                "Filtered user accessible projects down to %d ACTIVE projects.",
                len(projects),
            )
        elif org_active_lookup_failed or crm_active_lookup_failed:
            logger.warning(
                "Skipping active-project pruning because an active-project lookup failed "
                "(org_failed=%s, crm_failed=%s); avoiding pruning against a partial list.",
                org_active_lookup_failed,
                crm_active_lookup_failed,
            )

        # Update cache
        with self.cache_lock:
            self.user_projects_cache[user_email] = (time.time() + CACHE_TTL_SECONDS, projects)

        logger.debug("Project discovery completed. Access allowed to: %s", list(projects))
        return projects


# Module-level singleton instance for project discovery caching and lookup
project_discovery_manager = ProjectDiscoveryManager()

# Maintain direct module references pointing to manager attributes for unit test compatibility
_USER_PROJECTS_CACHE = project_discovery_manager.user_projects_cache
_CACHE_LOCK = project_discovery_manager.cache_lock


_BILLING_PROJECTS_CACHE: dict[str, tuple[float, list[str]]] = {}
_BILLING_PROJECTS_LOCK = threading.Lock()
BILLING_PROJECTS_CACHE_TTL = 600  # 10 minutes


def list_billing_projects(billing_account_name: str) -> list[str]:
    """Lists all projects associated with a given billing account (cached for 10 minutes).

    Args:
        billing_account_name: The resource name of the billing account,
            e.g., 'billingAccounts/012345-ABCDEF-012345'.

    Returns:
        A list of project IDs.
    """
    now = time.time()
    with _BILLING_PROJECTS_LOCK:
        expired_accounts = [k for k, (expiry, _) in _BILLING_PROJECTS_CACHE.items() if now > expiry]
        for ek in expired_accounts:
            del _BILLING_PROJECTS_CACHE[ek]
        if billing_account_name in _BILLING_PROJECTS_CACHE:
            _, cached_projects = _BILLING_PROJECTS_CACHE[billing_account_name]
            logger.debug("Cache hit for billing projects: %s", billing_account_name)
            return list(cached_projects)

    try:
        service = get_service("cloudbilling", "v1")

        logger.debug("Querying billingAccounts.projects.list for name=%s", billing_account_name)
        request = service.billingAccounts().projects().list(name=billing_account_name)
        projects = []
        max_pages = 100
        page_count = 0

        while request is not None and page_count < max_pages:
            page_count += 1
            response = request.execute()
            if not isinstance(response, dict):
                break

            project_billing_info = response.get("projectBillingInfo", [])
            logger.debug(
                "Billing account projects list returned %d items.", len(project_billing_info)
            )
            for info in project_billing_info:
                projects.append(info["projectId"])

            next_req = (
                service.billingAccounts()
                .projects()
                .list_next(previous_request=request, previous_response=response)
            )
            if next_req is request:
                break
            request = next_req

        with _BILLING_PROJECTS_LOCK:
            _BILLING_PROJECTS_CACHE[billing_account_name] = (
                time.time() + BILLING_PROJECTS_CACHE_TTL,
                list(projects),
            )

        return projects

    except Exception as e:
        logger.error(f"Error listing projects for billing account {billing_account_name}: {e}")
        return []


_ORG_PROJECTS_CACHE: dict[str, tuple[float, set[str]]] = {}
_ORG_PROJECTS_LOCK = threading.Lock()
ORG_PROJECTS_CACHE_TTL = 600  # 10 minutes


def _fetch_projects_in_org(org_id: str) -> set[str] | None:
    """Retrieves active project IDs in an org via CAI, returning None on transient failure."""
    now = time.time()
    with _ORG_PROJECTS_LOCK:
        expired_orgs = [k for k, (expiry, _) in _ORG_PROJECTS_CACHE.items() if now > expiry]
        for ek in expired_orgs:
            del _ORG_PROJECTS_CACHE[ek]
        if org_id in _ORG_PROJECTS_CACHE:
            _, cached_projects = _ORG_PROJECTS_CACHE[org_id]
            logger.debug("Cache hit for organization projects: %s", org_id)
            return set(cached_projects)

    try:
        service = get_service("cloudasset", "v1")
        scope = f"organizations/{org_id}"
        asset_types = ["cloudresourcemanager.googleapis.com/Project"]

        projects = set()
        logger.debug(
            "Querying searchAllResources for org projects: scope=%s, assetTypes=%s",
            scope,
            asset_types,
        )
        request = service.v1().searchAllResources(
            scope=scope, assetTypes=asset_types, query="state:ACTIVE"
        )
        max_pages = 100
        page_count = 0

        while request is not None and page_count < max_pages:
            page_count += 1
            response = request.execute()
            if not isinstance(response, dict):
                break
            logger.debug(
                "searchAllResources returned %d resource items.", len(response.get("results", []))
            )
            for asset in response.get("results", []):
                if asset.get("state") not in (None, "ACTIVE"):
                    continue
                name = asset.get("name", "")
                if "/projects/" in name:
                    project_id = name.split("/projects/")[-1].split("/")[0]
                    projects.add(project_id)

            next_req = service.v1().searchAllResources_next(
                previous_request=request, previous_response=response
            )
            if next_req is request:
                break
            request = next_req

        with _ORG_PROJECTS_LOCK:
            _ORG_PROJECTS_CACHE[org_id] = (time.time() + ORG_PROJECTS_CACHE_TTL, projects)

        return projects
    except Exception as e:
        logger.warning(f"Failed to list projects in organization {org_id}: {e}")
        return None


def get_projects_in_org(org_id: str) -> set[str]:
    """Retrieves all active project IDs within a given organization using Cloud Asset Inventory.

    Args:
        org_id: The Google Cloud Organization ID.

    Returns:
        A set of project IDs.
    """
    return _fetch_projects_in_org(org_id) or set()


def get_user_accessible_projects(user_email: str) -> set[str]:
    """Discovers all project IDs that the given user has access to."""
    return project_discovery_manager.get_user_accessible_projects(user_email)
