from copy import deepcopy
from unittest.mock import Mock

import pytest

from saltext.vcf.clients.vcf_upgrade import VcfUpgradeProvider
from saltext.vcf.utils.vcf_upgrade_transport import CommandExecutionError


@pytest.fixture
def provider():
    provider = VcfUpgradeProvider("manager.test", "user", "secret")
    provider.client = Mock()
    provider.client.get.return_value = {"domain": {"id": "domain"}}
    return provider


def payload(provider, **options):
    return provider.build_upgrade_payload(
        "domain", "bundle", "9.0.0-24755229", "HOST",
        cluster_id="cluster", personality_id="personality", **options,
    )


def live_draft():
    return {
        "id": "upgrade", "parallelUpgrade": True,
        "resourceUpgradeSpecs": [{
            "resourceId": "cluster",
            "personalitySpec": {"personalityId": "personality"},
            "esxUpgradeOptionsSpec": {
                "disableDpm": True, "disableHac": False,
                "enableQuickboot": True, "enableQuickPatch": True,
                "evacuateOfflineVms": True, "enforceHclValidation": False,
                "esxUpgradeFailureAction": {"action": "RETRY", "retryCount": 3, "retryDelay": 300},
                "preRemediationPowerAction": "DO_NOT_CHANGE_VMS_POWER_STATE",
            },
        }],
    }


def test_saved_host_draft_matches_supported_defaults(provider):
    requested = payload(provider)
    options = requested["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]
    assert options["enforceHclValidation"] is False
    assert "silenceVsanHclDuringUpgrade" not in options
    assert "quickPatchOptions" not in options
    provider.validate_recovered_options(live_draft(), requested)


def test_explicit_hcl_and_quick_patch_require_confirmation(provider):
    requested = payload(provider, esx_enforce_hcl_validation=True, esx_quick_patch_mode="ENFORCE")
    draft = live_draft()
    with pytest.raises(CommandExecutionError, match="enforceHclValidation"):
        provider.validate_recovered_options(draft, requested)
    draft["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]["enforceHclValidation"] = True
    with pytest.raises(CommandExecutionError, match="quickPatchOptions"):
        provider.validate_recovered_options(draft, requested)
    confirmed = deepcopy(draft)
    confirmed["resourceUpgradeSpecs"][0]["esxUpgradeOptionsSpec"]["quickPatchOptions"] = {"quickPatchMode": "ENFORCE"}
    provider.validate_recovered_options(confirmed, requested)


def test_unsupported_silence_option_is_not_silently_ignored(provider):
    with pytest.raises(CommandExecutionError, match="unsupported"):
        payload(provider, esx_silence_vsan_hcl_during_upgrade=True)
