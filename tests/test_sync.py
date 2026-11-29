"""Backoff, spreading and issue reporting."""

import logging
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.tauron_energy.api import TauronError, TauronRateLimitError
from custom_components.tauron_energy.const import BACKOFF_BASE, BACKOFF_MAX, DOMAIN, START_SPREAD
from custom_components.tauron_energy.sync import backoff_delay, start_offset

USER = {"username": "jan@example.com", "password": "secret", "meter_id": ""}


def test_backoff_grows_and_caps():
    assert backoff_delay(1) == BACKOFF_BASE
    assert backoff_delay(2) == BACKOFF_BASE * 2
    assert backoff_delay(3) == BACKOFF_BASE * 4
    assert backoff_delay(50) == BACKOFF_MAX


def test_rate_limit_waits_at_least_an_hour():
    assert backoff_delay(1, rate_limited=True) >= timedelta(hours=1)
    assert backoff_delay(1, retry_after=7200, rate_limited=True) == timedelta(hours=2)


def test_start_offset_is_stable_and_bounded():
    assert start_offset("abc") == start_offset("abc")
    assert timedelta(0) <= start_offset("abc") < START_SPREAD
    assert start_offset("abc") != start_offset("abd")


async def _tick(hass, minutes):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done()


async def test_failures_log_once_raise_issue_and_recover(
    recorder_mock, enable_custom_integrations, hass, caplog
):
    caplog.set_level(logging.INFO)
    get_hourly = AsyncMock(side_effect=TauronError("boom"))
    with patch("custom_components.tauron_energy.api.TauronClient.login", new=AsyncMock()), patch(
        "custom_components.tauron_energy.api.TauronClient.get_hourly", new=get_hourly
    ), patch("custom_components.tauron_energy.sync.MIN_REQUEST_GAP", timedelta(0)), patch(
        "custom_components.tauron_energy.sync.OUTDATED_AFTER", timedelta(0)
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        await hass.config_entries.flow.async_configure(result["flow_id"], USER)
        await hass.async_block_till_done()

        await _tick(hass, 11)  # first run, fails
        await _tick(hass, 30)  # second run, fails again
        assert get_hourly.await_count >= 2
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "sync failed" in r.message]
        assert len(warnings) == 1
        assert ir.async_get(hass).async_get_issue(
            DOMAIN, f"sync_failing_{hass.config_entries.async_entries(DOMAIN)[0].entry_id}"
        )

        get_hourly.side_effect = None
        get_hourly.return_value = []
        await _tick(hass, 120)
        assert "recovered" in caplog.text
        assert not list(ir.async_get(hass).issues)


async def test_rate_limit_error_carries_retry_after():
    err = TauronRateLimitError("x", 12.0)
    assert err.retry_after == 12.0
