from unittest.mock import Mock

import pytest

from saltext.vcf.clients.vcf_upgrade import VcfUpgradeProvider
from saltext.vcf.utils.vcf_upgrade_orchestrator import VcfUpgradeOrchestrator
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError


def test_resolve_cluster_name_in_selected_domain():
    provider = VcfUpgradeProvider("manager.test", "user", "secret")
    provider.client = Mock()
    provider.client.elements.return_value = [
        {"name": "first", "id": "id-1"},
        {"name": "second", "id": "id-2"},
    ]
    assert provider.resolve_cluster_id("domain-1", "second") == "id-2"
    provider.client.elements.assert_called_once_with(
        "/v1/clusters", {"domainId": "domain-1"}
    )


def test_resolve_cluster_name_across_inventory_pages():
    provider = VcfUpgradeProvider("manager.test", "user", "secret")
    provider.client.get = Mock(side_effect=[
        {"elements": [{"name": "first", "id": "id-1"}], "pageMetadata": {"totalPages": 2}},
        {"elements": [{"name": "second", "id": "id-2"}], "pageMetadata": {"totalPages": 2}},
    ])
    assert provider.resolve_cluster_id("domain-1", "second") == "id-2"
    provider.client.get.assert_called_with(
        "/v1/clusters", params={"domainId": "domain-1", "pageNumber": 1}
    )


@pytest.mark.parametrize(
    "name,clusters",
    [
        ("", []),
        ("missing", []),
        ("dup", [{"name": "dup", "id": "a"}, {"name": "dup", "id": "b"}]),
    ],
)
def test_cluster_name_must_be_unique_and_nonempty(name, clusters):
    provider = VcfUpgradeProvider("manager.test", "user", "secret")
    provider.client = Mock()
    provider.client.elements.return_value = clusters
    with pytest.raises(CommandExecutionError):
        provider.resolve_cluster_id("domain-1", name)


def test_host_name_is_resolved_before_resource_selection():
    provider = Mock()
    provider.resolve_domain_id.return_value = "domain-1"
    provider.resolve_cluster_id.return_value = "id-2"
    provider.resolve_upgrade_resource.side_effect = RuntimeError("stop after selection")
    orch = VcfUpgradeOrchestrator(provider)
    with pytest.raises(RuntimeError, match="stop after selection"):
        orch._sequence(
            [
                {
                    "type": "HOST",
                    "target_version": "9.0.0-123",
                    "host_image": {},
                    "options": {"cluster_name": "second"},
                }
            ],
            domain_id="domain-1",
            stage="validate",
        )
    provider.resolve_cluster_id.assert_called_once_with("domain-1", "second")
    provider.resolve_upgrade_resource.assert_called_once_with(
        "domain-1", "HOST", "id-2"
    )


def test_cluster_id_takes_precedence_over_name():
    provider = Mock()
    provider.resolve_domain_id.return_value = "domain-1"
    provider.resolve_upgrade_resource.side_effect = RuntimeError("stop after selection")
    orch = VcfUpgradeOrchestrator(provider)
    with pytest.raises(RuntimeError, match="stop after selection"):
        orch._sequence(
            [
                {
                    "type": "HOST",
                    "target_version": "9.0.0-123",
                    "host_image": {},
                    "options": {"cluster_id": "id-1", "cluster_name": "other"},
                }
            ],
            domain_id="domain-1",
            stage="validate",
        )
    provider.resolve_cluster_id.assert_not_called()
    provider.resolve_upgrade_resource.assert_called_once_with(
        "domain-1", "HOST", "id-1"
    )
