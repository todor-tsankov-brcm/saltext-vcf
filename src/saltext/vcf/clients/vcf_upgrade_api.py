"""SDDC Manager upgrade API behaviour for each supported manager version."""

from abc import ABC
from abc import abstractmethod
from dataclasses import dataclass

from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError
from saltext.vcf.utils.vcf_upgrade_transport import SddcHttpError
from saltext.vcf.utils.vcf_upgrade_transport import boolean


@dataclass(frozen=True)
class Assessment:
    status: str
    source: str


def _nsx(client, domain, bundle_id, groups, *, edge_cluster_id=None):
    path = f"/v1/upgradables/domains/{domain}/nsxt"
    data = client.get(path, {"bundleId": bundle_id})
    if data.get("domainId") not in (None, domain) or data.get("bundleId") not in (
        None,
        bundle_id,
    ):
        raise CommandExecutionError(f"Mismatched NSX upgrade resources for {domain}/{bundle_id}")
    resources = []
    for group in groups:
        if edge_cluster_id is not None and group != "nsxtEdgeClusters":
            continue
        value = data.get(group)
        if group in {"nsxtHostClusters", "nsxtEdgeClusters"}:
            if not isinstance(value, list):
                return Assessment("DEFERRED", path)
            if any(not isinstance(resource, dict) or not resource.get("id") for resource in value):
                raise CommandExecutionError(f"Invalid {group} in {path}")
            if edge_cluster_id is not None:
                value = [resource for resource in value if resource["id"] == edge_cluster_id]
                if len(value) != 1:
                    raise CommandExecutionError(
                        f"Cannot verify NSX Edge cluster {edge_cluster_id} in {path}"
                    )
            resources.extend(value)
        else:
            if value is None:
                return Assessment("DEFERRED", path)
            if not isinstance(value, dict) or not value.get("id"):
                raise CommandExecutionError(f"Invalid {group} in {path}")
            resources.append(value)
    if not resources and groups == ("nsxtEdgeClusters",):
        return Assessment("COMPLETED", path)
    if not resources or not all(resources):
        return Assessment("DEFERRED", path)
    if edge_cluster_id is None and data.get("nsxtUpgradeCoordinator"):
        resources.append(data["nsxtUpgradeCoordinator"])
    statuses = {resource.get("upgradeStatus") for resource in resources}
    if not statuses <= {"AVAILABLE", "COMPLETED", "SCHEDULED", "INPROGRESS", "ERROR"}:
        raise CommandExecutionError(f"Invalid resource upgrade status from {path}")
    if "ERROR" in statuses:
        return Assessment("BLOCKED", path)
    if statuses & {"SCHEDULED", "INPROGRESS"}:
        return Assessment("IN_PROGRESS", path)
    return Assessment("AVAILABLE" if "AVAILABLE" in statuses else "COMPLETED", path)


def _nsx_spec(fqdn, phase, host_parallel, edge_parallel, edge_cluster_id):
    spec = {
        "nsxtId": fqdn,
        "nsxtUpgradeOptions": {
            **phase,
            "isHostClustersUpgradeParallel": host_parallel,
            "isEdgeClustersUpgradeParallel": edge_parallel,
        },
    }
    if edge_cluster_id is not None:
        spec["nsxtEdgeClusterUpgradeSpecs"] = [{"edgeClusterId": edge_cluster_id}]
    return spec


def _final_version(provider, domain, bundle_id, source):
    return Assessment(
        "COMPLETED" if provider.nsx_system_version_matches(domain, bundle_id) else "DEFERRED",
        f"{source} and NSX system inventory",
    )


def _edge_scope_matches(nsx, options):
    selected = nsx.get("nsxtEdgeClusterUpgradeSpecs") or []
    wanted = options.get("cluster_id")
    if wanted is None:
        return not selected
    return (
        isinstance(selected, list)
        and len(selected) == 1
        and isinstance(selected[0], dict)
        and selected[0].get("edgeClusterId") == wanted
    )


class UpgradeApi(ABC):
    """Upgrade API behaviour that changes between SDDC Manager versions.

    Each version class implements all methods. Version classes do not share code.
    """

    @staticmethod
    def validate_recovered_nsx(upgrade, expected):
        """Confirm the NSX identifier, requested scope and options on the recovered task."""
        actual = upgrade.get("nsxtUpgradeUserInputSpec") or {}
        phase = actual.get("nsxtUpgradeOptions") or {}
        for name, value in expected.get("nsxtUpgradeOptions", {}).items():
            if phase.get(name) is not value:
                raise CommandExecutionError(
                    f"Cannot confirm NSX options.{name} for upgrade {upgrade['id']}"
                )
        scope = expected.get("nsxtEdgeClusterUpgradeSpecs") or []
        if not _edge_scope_matches(
            actual, {"cluster_id": scope[0]["edgeClusterId"]} if scope else {}
        ):
            raise CommandExecutionError(
                f"Cannot confirm NSX options.nsxtEdgeClusterUpgradeSpecs for upgrade {upgrade['id']}"
            )
        if actual.get("nsxtId") != expected["nsxtId"]:
            raise CommandExecutionError(
                f"Cannot confirm NSX options.nsxtId for upgrade {upgrade['id']}"
            )

    @property
    @abstractmethod
    def vcenter_draft_mode(self):
        """Return the default vCenter draft_mode. None selects a draft."""

    @abstractmethod
    def host_vsan_hcl_options(self, silence):
        """Encode an explicitly requested vSAN HCL alarm setting for HOST upgrades."""

    @abstractmethod
    def nsx_upgrade_spec(
        self, fqdn, component, *, host_parallel, edge_parallel, edge_cluster_id=None
    ):
        """Encode the requested NSX operation and scope."""

    @abstractmethod
    def nsx_phase_matches(self, upgrade_id, nsx, component_type, options):
        """Return whether a recovered NSX upgrade runs the requested phase."""

    @abstractmethod
    def nsx_resources(self, component):
        """Return requested NSX resource groups for applicability checks."""


class UpgradeApi90(UpgradeApi):
    """SDDC Manager 9.0.

    The 9.0 NSX options have no isMpUpgrade and isDatapathApplianceUpgrade
    flags. isEdgeOnlyUpgrade selects the Edge phase. Omitting the Edge selection
    lets SDDC Manager include eligible Edge clusters in the full upgrade.
    """

    # SDDC Manager 9.0 rejects vCenter drafts.
    vcenter_draft_mode = False

    def host_vsan_hcl_options(self, silence):
        raise CommandExecutionError(
            "esx_silence_vsan_hcl_during_upgrade is unsupported by SDDC Manager 9.0"
        )

    def nsx_upgrade_spec(
        self, fqdn, component, *, host_parallel, edge_parallel, edge_cluster_id=None
    ):
        self.nsx_bundle_type(component)
        return _nsx_spec(
            fqdn,
            {"isEdgeOnlyUpgrade": component == "NSX_EDGE"},
            host_parallel,
            edge_parallel,
            edge_cluster_id,
        )

    def nsx_phase_matches(self, upgrade_id, nsx, component_type, options):
        self.nsx_bundle_type(component_type)
        phase = nsx.get("nsxtUpgradeOptions") or {}
        edge = component_type == "NSX_EDGE"
        if (
            "isMpUpgrade" in phase
            or "isDatapathApplianceUpgrade" in phase
            or not isinstance(phase.get("isEdgeOnlyUpgrade"), bool)
        ):
            raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")
        if phase["isEdgeOnlyUpgrade"] != edge:
            return False
        if not _edge_scope_matches(nsx, options):
            return False
        if (
            phase.get("isHostClustersUpgradeParallel")
            is boolean(options.get("nsx_host_clusters_upgrade_parallel", False))
            and phase.get("isEdgeClustersUpgradeParallel")
            is boolean(options.get("nsx_edge_clusters_upgrade_parallel", False))
            and not nsx.get("nsxtHostClusterUpgradeSpecs")
        ):
            return True
        raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")

    def nsx_bundle_type(self, component):
        if component == "NSX_T_MANAGER":
            raise CommandExecutionError(
                "SDDC Manager 9.0 cannot encode NSX_T_MANAGER; select NSX for a combined upgrade"
            )
        return "NSX_T_MANAGER"

    def nsx_resources(self, component):
        self.nsx_bundle_type(component)
        if component == "NSX_EDGE":
            return ("nsxtEdgeClusters",)
        # ESXi owns host dataplane finalization when the DPO workflow applies.
        return ("nsxtManagerCluster", "nsxtEdgeClusters")

    def nsx_requires_resource_status(self, component):
        return component == "NSX"

    def assess_nsx_resources(
        self,
        provider,
        component,
        domain,
        bundle_id,
        *,
        edge_cluster_id,
        terminal_scope,
        pending,
        bundle_path,
        **_evidence,
    ):
        if terminal_scope and component == "NSX_EDGE":
            return Assessment("COMPLETED", bundle_path)
        try:
            return _nsx(
                provider.client,
                domain,
                bundle_id,
                self.nsx_resources(component),
                edge_cluster_id=edge_cluster_id,
            )
        except SddcHttpError as exc:
            if exc.error_code != "BUNDLE_NOT_APPLICABLE":
                raise
            if pending:
                return pending
            if terminal_scope:
                return Assessment("COMPLETED", bundle_path)
            raise

    def nsx_reports_system_version(self, component, report):
        return component == "NSX" and report


class UpgradeApi91(UpgradeApi):
    """SDDC Manager 9.1."""

    vcenter_draft_mode = None

    def host_vsan_hcl_options(self, silence):
        return {"silenceVsanHclDuringUpgrade": boolean(silence)}

    def nsx_upgrade_spec(
        self, fqdn, component, *, host_parallel, edge_parallel, edge_cluster_id=None
    ):
        return _nsx_spec(
            fqdn,
            self._phase(component),
            host_parallel,
            edge_parallel,
            edge_cluster_id,
        )

    @staticmethod
    def _phase(component):
        return {
            "isMpUpgrade": component == "NSX_T_MANAGER",
            "isDatapathApplianceUpgrade": component == "NSX_EDGE",
            "isEdgeOnlyUpgrade": False,
        }

    def nsx_phase_matches(self, upgrade_id, nsx, component_type, options):
        phase = nsx.get("nsxtUpgradeOptions") or {}
        expected = self._phase(component_type)
        if not all(isinstance(phase.get(k), bool) for k in expected):
            raise CommandExecutionError(f"Cannot confirm NSX phase for upgrade {upgrade_id}")
        return not (
            any(phase[k] != v for k, v in expected.items())
            or not _edge_scope_matches(nsx, options)
            or nsx.get("nsxtHostClusterUpgradeSpecs")
        )

    def nsx_bundle_type(self, component):
        return "NSX_T_DATAPLANE" if component == "NSX_EDGE" else "NSX_T_MANAGER"

    def nsx_resources(self, component):
        if component == "NSX_EDGE":
            return ("nsxtEdgeClusters", "nsxtFinalize")
        if component == "NSX":
            return ("nsxtManagerCluster", "nsxtEdgeClusters")
        return ("nsxtManagerCluster",)

    def nsx_requires_resource_status(self, component):
        return component != "NSX_T_MANAGER"

    def assess_nsx_resources(
        self,
        provider,
        component,
        domain,
        bundle_id,
        *,
        edge_cluster_id,
        terminal_scope,
        pending,
        row,
        available,
        completed,
        bundle_path,
    ):
        if terminal_scope and component == "NSX_T_MANAGER":
            return Assessment("COMPLETED", bundle_path)
        try:
            return _nsx(
                provider.client,
                domain,
                bundle_id,
                self.nsx_resources(component),
                edge_cluster_id=edge_cluster_id,
            )
        except SddcHttpError as exc:
            if exc.error_code != "BUNDLE_NOT_APPLICABLE":
                raise
            if pending:
                return pending
            if terminal_scope:
                return _final_version(provider, domain, bundle_id, bundle_path)
            if component != "NSX_EDGE" or edge_cluster_id is not None:
                raise
            # A completed datapath task can outlive the bundle's applicability records.
            status = row.get("applicabilityStatus", "no matching NSX_T_DATAPLANE row")
            terminal_row = status in {"SUCCESS", "NOT_NEEDED"} and not row.get(
                "isPartiallyUpgraded"
            )
            if completed and not available and (not row or terminal_row):
                return _final_version(provider, domain, bundle_id, "matching datapath upgrade")
            raise CommandExecutionError(
                f"{component} bundle {bundle_id} in domain {domain}: "
                f"BUNDLE_NOT_APPLICABLE; {bundle_path} reports {status}, "
                f"isPartiallyUpgraded={row.get('isPartiallyUpgraded')}, "
                f"system upgradables AVAILABLE={available}. NSX finalization could not be confirmed."
            ) from exc

    def nsx_reports_system_version(self, component, report):
        return component == "NSX" and report


VERSIONS = {(9, 0): UpgradeApi90, (9, 1): UpgradeApi91}


def for_version(version):
    """Return the API for a (major, minor) version; other versions use the newest one."""
    return (VERSIONS.get(tuple(version[:2])) or VERSIONS[max(VERSIONS)])()
