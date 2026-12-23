"""SDDC Manager version selection and per-version upgrade API behaviour."""

from unittest.mock import Mock

import pytest

from saltext.vcf.clients import vcf_upgrade as api
from saltext.vcf.clients import vcf_upgrade_api as versions
from saltext.vcf.utils import vcf_upgrade_transport as transport

ERROR = transport.CommandExecutionError


@pytest.fixture
def provider():
    obj = api.VcfUpgradeProvider("manager.test", "user", "secret")
    obj.client = Mock(base_url="https://manager.test")
    return obj


@pytest.mark.parametrize("host", ["192.0.2.1", "alias.test"])
def test_manager_version_accepts_alias_for_one_manager(provider, host):
    provider.client.base_url = f"https://{host}:443"
    provider.client.elements.return_value = [{"fqdn": "manager.test", "version": "9.0.0.0.123"}]
    assert provider.manager_version() == (9, 0)
    provider.client.elements.assert_called_once_with("/v1/sddc-managers")


def test_manager_version_rejects_ambiguous_alias(provider):
    provider.client.base_url = "https://alias.test"
    provider.client.elements.return_value = [
        {"fqdn": "manager1.test", "version": "9.0.0.0.123"},
        {"fqdn": "manager2.test", "version": "9.1.0.0.456"},
    ]
    with pytest.raises(ERROR, match="Cannot determine SDDC Manager API version"):
        provider.manager_version()


def test_manager_version_prefers_exact_match_in_multiple_managers(provider):
    provider.client.elements.return_value = [
        {"fqdn": "manager.test", "version": "9.0.0.0.123"},
        {"fqdn": "other.test", "version": "9.1.0.0.456"},
    ]
    assert provider.manager_version() == (9, 0)


def test_manager_version_requires_a_version(provider):
    provider.client.elements.return_value = [{"fqdn": "manager.test"}]
    with pytest.raises(ERROR, match="Cannot determine SDDC Manager API version"):
        provider.manager_version()


@pytest.mark.parametrize(
    "version, expected",
    [
        ((9, 0), versions.UpgradeApi90),
        ((9, 1), versions.UpgradeApi91),
        # Versions without their own class use the newest class.
        ((9, 2), versions.UpgradeApi91),
        ((5, 2), versions.UpgradeApi91),
    ],
)
def test_version_selects_api_class(version, expected):
    assert type(versions.for_version(version)) is expected


def test_api_reads_the_manager_version_for_each_use(provider):
    provider.manager_version = Mock(side_effect=[(9, 0), (9, 1)])
    assert type(provider.api) is versions.UpgradeApi90
    assert type(provider.api) is versions.UpgradeApi91


def test_version_classes_implement_the_interface():
    with pytest.raises(TypeError):
        versions.UpgradeApi()  # pylint: disable=abstract-class-instantiated
    for cls in versions.VERSIONS.values():
        # A version class must not inherit from another version class.
        assert cls.__bases__ == (versions.UpgradeApi,)
        cls()


UPGRADE_OPTIONS_90 = {
    "NSX": {
        "isEdgeOnlyUpgrade": False,
        "isHostClustersUpgradeParallel": False,
        "isEdgeClustersUpgradeParallel": False,
    },
    "NSX_EDGE": {
        "isEdgeOnlyUpgrade": True,
        "isHostClustersUpgradeParallel": False,
        "isEdgeClustersUpgradeParallel": False,
    },
}

UPGRADE_OPTIONS_91 = {
    "NSX_T_MANAGER": {
        "isMpUpgrade": True,
        "isDatapathApplianceUpgrade": False,
        "isEdgeOnlyUpgrade": False,
        "isHostClustersUpgradeParallel": False,
        "isEdgeClustersUpgradeParallel": False,
    },
    "NSX_EDGE": {
        "isMpUpgrade": False,
        "isDatapathApplianceUpgrade": True,
        "isEdgeOnlyUpgrade": False,
        "isHostClustersUpgradeParallel": False,
        "isEdgeClustersUpgradeParallel": False,
    },
}


@pytest.mark.parametrize(
    "version, component, flags",
    [
        ((9, 1), "NSX_T_MANAGER", UPGRADE_OPTIONS_91["NSX_T_MANAGER"]),
        ((9, 1), "NSX_EDGE", UPGRADE_OPTIONS_91["NSX_EDGE"]),
        ((9, 0), "NSX", UPGRADE_OPTIONS_90["NSX"]),
        ((9, 1), "NSX", {**UPGRADE_OPTIONS_91["NSX_T_MANAGER"], "isMpUpgrade": False}),
        ((9, 0), "NSX_EDGE", UPGRADE_OPTIONS_90["NSX_EDGE"]),
    ],
)
def test_nsx_payload_for_each_version(provider, version, component, flags):
    provider.manager_version = Mock(return_value=version)
    provider.client.get.return_value = {"nsxtCluster": {"vipFqdn": "nsx.test"}}
    payload = provider.build_upgrade_payload("domain-1", "bundle-1", "9.0.0-123", component)
    assert payload["nsxtUpgradeUserInputSpecs"] == [
        {"nsxtId": "nsx.test", "nsxtUpgradeOptions": flags}
    ]


@pytest.mark.parametrize(
    "version, flags", [((9, 0), UPGRADE_OPTIONS_90), ((9, 1), UPGRADE_OPTIONS_91)]
)
def test_nsx_edge_scope_is_sent_and_recovers_only_the_selected_cluster(provider, version, flags):
    provider.manager_version = Mock(return_value=version)
    provider.client.get.return_value = {"nsxtCluster": {"vipFqdn": "nsx.test"}}
    options = {"cluster_id": "nsx.test:edge-a"}
    payload = provider.build_upgrade_payload(
        "domain-1", "bundle-1", "9.0.0-123", "NSX_EDGE", **options
    )
    nsx = payload["nsxtUpgradeUserInputSpecs"][0]
    assert nsx["nsxtUpgradeOptions"] == flags["NSX_EDGE"]
    assert nsx["nsxtEdgeClusterUpgradeSpecs"] == [{"edgeClusterId": "nsx.test:edge-a"}]
    returned = {
        **nsx,
        "nsxtEdgeClusterUpgradeSpecs": [
            {"edgeClusterId": "nsx.test:edge-a", "edgeParallelUpgrade": False}
        ],
    }
    detail = {"id": "edge-upgrade", "nsxtUpgradeUserInputSpec": returned}
    provider.validate_recovered_options(detail, payload)
    assert provider.api.nsx_phase_matches("edge-upgrade", returned, "NSX_EDGE", options)
    assert not provider.api.nsx_phase_matches(
        "edge-upgrade", returned, "NSX_EDGE", {"cluster_id": "nsx.test:edge-b"}
    )
    assert not provider.api.nsx_phase_matches("edge-upgrade", returned, "NSX_EDGE", {})


def _nsx_detail(status="COMPLETED_WITH_SUCCESS", component="NSX", uid="upgrade-1"):
    return {
        "id": uid,
        "bundleId": "bundle-1",
        "status": status,
        "resourceType": "DOMAIN",
        "resourceUpgradeSpecs": [{"resourceId": "domain-1"}],
        "nsxtUpgradeUserInputSpec": {
            "nsxtId": "nsx.test",
            "nsxtEdgeClusterUpgradeSpecs": [],
            "nsxtHostClusterUpgradeSpecs": [],
            "nsxtUpgradeOptions": dict(UPGRADE_OPTIONS_90[component]),
        },
    }


def _recover_nsx(provider, version, detail, component="NSX"):
    provider.manager_version = Mock(return_value=version)
    provider.client.elements.side_effect = [[detail], []]
    provider.client.get.return_value = detail
    return provider.find_upgrade("domain-1", "bundle-1", component, {})


@pytest.mark.parametrize("status", ["COMPLETED_WITH_SUCCESS", "INPROGRESS", "DRAFT"])
def test_90_recovers_combined_nsx_upgrade_from_90_options(provider, status):
    assert _recover_nsx(provider, (9, 0), _nsx_detail(status))["id"] == "upgrade-1"


def test_91_does_not_recover_nsx_manager_upgrade_from_90_options(provider):
    with pytest.raises(ERROR, match="Cannot confirm NSX phase"):
        _recover_nsx(provider, (9, 1), _nsx_detail(), "NSX_T_MANAGER")


def test_recovered_90_nsx_upgrade_must_match_requested_nsx(provider):
    recovered = _recover_nsx(provider, (9, 0), _nsx_detail())
    payload = {"nsxtUpgradeUserInputSpecs": [{"nsxtId": "nsx.test"}]}
    provider.validate_recovered_options(recovered, payload)
    payload["nsxtUpgradeUserInputSpecs"][0]["nsxtId"] = "other.test"
    with pytest.raises(ERROR, match="NSX options.nsxtId"):
        provider.validate_recovered_options(recovered, payload)


def test_90_recovers_edge_draft_without_reusing_manager_upgrade(provider):
    manager = _nsx_detail(uid="manager-upgrade")
    edge = _nsx_detail("DRAFT", component="NSX_EDGE", uid="edge-upgrade")
    provider.manager_version = Mock(return_value=(9, 0))
    provider.client.elements.side_effect = [[manager, edge], []]
    provider.client.get.side_effect = [manager, edge]
    assert provider.find_upgrade("domain-1", "bundle-1", "NSX_EDGE", {})["id"] == "edge-upgrade"


def test_90_nsx_recovery_requires_requested_parallel_options():
    nsx = _nsx_detail()["nsxtUpgradeUserInputSpec"]
    options = {"nsx_host_clusters_upgrade_parallel": True}
    with pytest.raises(ERROR, match="Cannot confirm NSX phase"):
        versions.UpgradeApi90().nsx_phase_matches("u", nsx, "NSX", options)


@pytest.mark.parametrize("component", ["NSX_T_MANAGER", "NSX_EDGE"])
def test_90_nsx_recovery_rejects_91_options(component):
    nsx = {"nsxtUpgradeOptions": UPGRADE_OPTIONS_91[component]}
    with pytest.raises(ERROR, match="Cannot confirm NSX phase"):
        versions.UpgradeApi90().nsx_phase_matches("u", nsx, "NSX", {})


@pytest.mark.parametrize(
    "version, component, groups",
    [
        ((9, 0), "NSX", ("nsxtManagerCluster", "nsxtEdgeClusters")),
        ((9, 0), "NSX_EDGE", ("nsxtEdgeClusters",)),
        ((9, 1), "NSX_T_MANAGER", ("nsxtManagerCluster",)),
        ((9, 1), "NSX_EDGE", ("nsxtEdgeClusters", "nsxtFinalize")),
    ],
)
def test_requested_nsx_resource_groups(version, component, groups):
    assert versions.for_version(version).nsx_resources(component) == groups


def test_90_cannot_submit_manager_only_as_a_combined_upgrade(provider):
    provider.manager_version = Mock(return_value=(9, 0))
    provider.client.get.return_value = {"nsxtCluster": {"vipFqdn": "nsx.test"}}
    with pytest.raises(ERROR, match="9.0 cannot encode NSX_T_MANAGER"):
        provider.build_upgrade_payload("domain-1", "bundle-1", "9.0.0-123", "NSX_T_MANAGER")
    provider.client.post.assert_not_called()
