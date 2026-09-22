import pytest
from avito_collector.config import CollectorConfig

def test_config_validation():
    with pytest.raises(ValueError):CollectorConfig(catalog_stable_rounds=0).validate()
    assert CollectorConfig().validate().max_catalog_iterations==100


def test_manual_access_wait_config_ranges():
    cfg = CollectorConfig(manual_access_timeout_seconds=900, manual_access_poll_seconds=1.0).validate()
    assert cfg.manual_access_timeout_seconds == 900
    with pytest.raises(ValueError, match="manual_access_timeout_seconds"):
        CollectorConfig(manual_access_timeout_seconds=10).validate()
    with pytest.raises(ValueError, match="manual_access_poll_seconds"):
        CollectorConfig(manual_access_poll_seconds=0.1).validate()


def test_navigation_and_access_confirmation_config_ranges():
    cfg = CollectorConfig(navigation_retries=3, navigation_retry_delay_seconds=2.0, access_clear_confirmations=3).validate()
    assert cfg.access_clear_confirmations == 3
    with pytest.raises(ValueError, match="navigation_retries"):
        CollectorConfig(navigation_retries=11).validate()
    with pytest.raises(ValueError, match="access_clear_confirmations"):
        CollectorConfig(access_clear_confirmations=0).validate()
