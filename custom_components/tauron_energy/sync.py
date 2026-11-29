"""Scheduling, backoff, request spreading and issue reporting for Tauron syncs."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import zlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import TauronAuthError, TauronError, TauronRateLimitError
from .const import (
    BACKOFF_BASE,
    BACKOFF_MAX,
    DOMAIN,
    JITTER_RATIO,
    MIN_REQUEST_GAP,
    OUTDATED_AFTER,
    RATE_LIMIT_MIN_BACKOFF,
    START_SPREAD,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


def backoff_delay(failures: int, retry_after: float | None = None, rate_limited: bool = False) -> timedelta:
    """Delay before retry number ``failures`` (1-based), without jitter."""
    delay = min(BACKOFF_BASE * 2 ** min(max(failures - 1, 0), 20), BACKOFF_MAX)
    if rate_limited:
        delay = max(delay, RATE_LIMIT_MIN_BACKOFF)
    if retry_after:
        delay = max(delay, timedelta(seconds=retry_after))
    return min(delay, BACKOFF_MAX)


def with_jitter(delay: timedelta) -> timedelta:
    return delay * random.uniform(1 - JITTER_RATIO, 1 + JITTER_RATIO)


def start_offset(entry_id: str) -> timedelta:
    """Stable per-entry offset so several entries do not hit Tauron together."""
    return START_SPREAD * (zlib.crc32(entry_id.encode()) % 1000) / 1000


class RequestGate:
    """Serialises Tauron access across all entries, with a minimum gap."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def __aenter__(self) -> None:
        await self._lock.acquire()
        wait = self._last + MIN_REQUEST_GAP.total_seconds() - time.monotonic()
        if self._last and wait > 0:
            _LOGGER.debug("Waiting %.0fs to space out Tauron requests", wait)
            await asyncio.sleep(wait)

    async def __aexit__(self, *exc) -> None:
        self._last = time.monotonic()
        self._lock.release()


def get_gate(hass: HomeAssistant) -> RequestGate:
    return hass.data.setdefault(DOMAIN, {}).setdefault("gate", RequestGate())


class TauronSync:
    """Runs ``job`` periodically with backoff, logging and a Repairs issue on trouble."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        job: Callable[[], Awaitable[None]],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._job = job
        self._gate = get_gate(hass)
        self._lock = asyncio.Lock()
        self._cancel: CALLBACK_TYPE | None = None
        self._stopped = False
        self.failures = 0
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self._started_at = dt_util.utcnow()
        self._issue_id = f"sync_failing_{entry.entry_id}"

    @property
    def _label(self) -> str:
        return self._entry.title

    def start(self) -> None:
        first = start_offset(self._entry.entry_id)
        _LOGGER.debug("[%s] First Tauron import in %s", self._label, first)
        self._schedule(first)
        self._entry.async_on_unload(self.stop)

    def stop(self) -> None:
        self._stopped = True
        if self._cancel:
            self._cancel()
            self._cancel = None
        ir.async_delete_issue(self._hass, DOMAIN, self._issue_id)

    def _schedule(self, delay: timedelta) -> None:
        if self._stopped:
            return
        self._cancel = async_call_later(self._hass, delay.total_seconds(), self._run)

    async def _run(self, _now: datetime | None = None) -> None:
        self._cancel = None
        if self._lock.locked():
            return
        async with self._lock:
            try:
                async with self._gate:
                    await self._job()
            except TauronAuthError as err:
                self._on_auth_error(err)
                return
            except (TauronError, aiohttp.ClientError, TimeoutError) as err:
                self._on_failure(err)
            else:
                self._on_success()

    def _on_success(self) -> None:
        if self.failures:
            _LOGGER.info(
                "[%s] Tauron sync recovered after %d failed attempt(s)", self._label, self.failures
            )
        self.failures = 0
        self.last_error = None
        self.last_success = dt_util.utcnow()
        ir.async_delete_issue(self._hass, DOMAIN, self._issue_id)
        self._schedule(with_jitter(UPDATE_INTERVAL))

    def _on_failure(self, err: Exception) -> None:
        self.failures += 1
        self.last_error = str(err) or type(err).__name__
        rate_limited = isinstance(err, TauronRateLimitError)
        delay = with_jitter(
            backoff_delay(
                self.failures, getattr(err, "retry_after", None), rate_limited
            )
        )
        msg = "[%s] Tauron sync failed (%s); attempt %d, retrying in %s"
        args = (self._label, self.last_error, self.failures, timedelta(seconds=int(delay.total_seconds())))
        # Warn at the start of an outage and when the backoff cap is reached;
        # keep the rest at debug so long outages do not flood the log.
        capped = backoff_delay(self.failures) >= BACKOFF_MAX
        if self.failures == 1 or (capped and backoff_delay(self.failures - 1) < BACKOFF_MAX):
            _LOGGER.warning(msg, *args)
        else:
            _LOGGER.debug(msg, *args)

        since = self.last_success or self._started_at
        if dt_util.utcnow() - since >= OUTDATED_AFTER:
            self._raise_issue("sync_failing")
        self._schedule(delay)

    def _on_auth_error(self, err: Exception) -> None:
        self.last_error = str(err)
        _LOGGER.error(
            "[%s] Tauron rejected the credentials (%s). Syncing is stopped; "
            "remove and re-add the integration with the correct password",
            self._label,
            err,
        )
        self._raise_issue("auth_failed", severity=ir.IssueSeverity.ERROR)

    def _raise_issue(self, key: str, severity: ir.IssueSeverity = ir.IssueSeverity.WARNING) -> None:
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            severity=severity,
            translation_key=key,
            translation_placeholders={
                "name": self._label,
                "error": self.last_error or "unknown",
                "last_success": dt_util.as_local(self.last_success).strftime("%Y-%m-%d %H:%M")
                if self.last_success
                else "never",
            },
        )
