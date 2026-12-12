from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import pyotp

from app.config import Settings
from app.models import OptionContract

logger = logging.getLogger(__name__)


class SmartAPIError(RuntimeError):
    pass


class SmartAPIRateLimitedError(SmartAPIError):
    """Raised when a call is still rate-limited after the full backoff
    retry -- distinct from a generic SmartAPIError specifically so callers
    (and this class itself) never conflate it with a fatal auth/session
    failure. Unlike an expired token, this recovers on its own; the broker
    connection is deliberately left CONNECTED so the very next call gets a
    clean attempt rather than every subsequent call failing instantly until a
    manual process restart. See _retry_rate_limited's docstring for the
    incident this was added to fix."""


BROKER_CONNECTED = "CONNECTED"
BROKER_RECONNECTING = "RECONNECTING"
BROKER_FAILED = "FAILED"

# Angel One's /quote (ltpData) endpoint is rate-limited to 1 request/second.
# This app now has several independent callers that can all want a quote in
# the same moment -- the 30s trade monitor (once per open trade, including
# AI_ALT_*/AI_ORIGIN_* shadow trades), the 5-min AI origination check (once
# per enabled index), webhook-triggered entries/exits, and manual dashboard
# actions.
#
# 12 Aug incident: a get_ltp and a get_candles call landed 1.073s apart --
# already ABOVE the 1.05 margin this constant used to hold -- and Angel still
# rejected the second one with "exceeding access rate". Confirmed this isn't
# a scheduling gap: get_candles already goes through this same throttle
# (_throttle_quote_call, below), and every caller shares the ONE SmartAPIClient
# instance built in app/main.py, so the lock/last-call-timestamp here is
# already process-wide, not per-call-site. The margin itself was just too
# thin -- 50ms of headroom over Angel's nominal 1.0s window doesn't survive
# real network/processing jitter. Widened with real room to spare rather than
# nudged to the exact number that would have avoided one specific incident.
_MIN_QUOTE_INTERVAL_SECONDS = 1.3

# 9 Sep 2026, Phase 2 item 6 of the "portal unresponsive during market
# hours" investigation: a wait THIS long inside _throttle_quote_call means
# real contention has built up in the queue behind this shared lock, not
# just the ordinary 0-1.3s spacing every call pays. Distinct from the
# per-call INFO log below (which fires on every wait, however small) --
# this is a WARNING specifically for "something is piling up here."
_THROTTLE_WAIT_WARN_SECONDS = 3.0

# Default freshness window for get_index_spot()'s LiveFeedStore preference
# (Phase 2 item 1) -- a feed reading older than this many seconds is
# treated the same as no reading at all, falling back to a fresh REST call
# through the throttle. Deliberately much tighter than LiveFeedStore's own
# _STALE_AFTER_SECONDS (30s, which only governs the dashboard's "stale"
# badge) -- a trading decision needs a genuinely current price, not merely
# "the feed hasn't been disconnected for half a minute."
_DEFAULT_SPOT_FEED_FRESHNESS_SECONDS = 3.0

# Rate-limit recovery backoff. Deliberately much more patient than the
# generic 3-attempt/~3.5s retry used elsewhere in this file for auth/token
# issues: those are software-side and either fix immediately (refresh) or
# don't (dead session). "Access denied because of exceeding access rate" is
# an externally-imposed cooldown that can run for minutes, often triggered by
# something else entirely (an analysis script sharing this account's quota)
# rather than anything wrong with this session -- so it deserves more patience
# before giving up on a given call, without ever touching self._status.
_RATE_LIMIT_MAX_ATTEMPTS = 6
_RATE_LIMIT_BACKOFF_CAP_SECONDS = 15.0


class SmartAPIClient:
    def __init__(self, settings: Settings, spot_feed_freshness_seconds: float = _DEFAULT_SPOT_FEED_FRESHNESS_SECONDS) -> None:
        self.settings = settings
        # Set post-construction by app/main.py's lifespan once LiveFeedStore
        # exists (app.live_feed.IndexFeed's own single persistent WebSocket
        # connection) -- None until then, and in most test contexts, which
        # is exactly "no feed available" and falls straight through to REST.
        self.feed_store: Any = None
        self._spot_feed_freshness_seconds = spot_feed_freshness_seconds
        self._client: Any = None
        self._jwt_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._auth_lock = threading.RLock()
        self._quote_rate_lock = threading.Lock()
        self._last_quote_call_monotonic: float = 0.0
        self._status = BROKER_RECONNECTING
        self._last_login: Optional[datetime] = None
        self._last_refresh: Optional[datetime] = None
        self._last_login_monotonic: float = 0.0
        self._last_refresh_monotonic: float = 0.0
        self._last_error: str = ""
        self._ltp_status: str = "UNKNOWN"
        self._auth_status: str = "DISCONNECTED"
        self._jwt_status: str = "MISSING"
        self._feed_status: str = "MISSING"
        self._recovery_count_total = 0
        self._recovery_count = 0
        self._recovery_date = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        # Rate-limit visibility, tracked separately from _recovery_count
        # (which is auth/token recovery only) -- see _retry_rate_limited.
        self._last_rate_limited: Optional[datetime] = None
        self._rate_limit_hits_total = 0
        self._rate_limit_hits_today = 0
        self._rate_limit_date = datetime.now(ZoneInfo("Asia/Kolkata")).date()

    @property
    def jwt_token(self) -> Optional[str]:
        """Current session JWT, or None if not (yet) authenticated. Read-only
        access for callers outside this class -- app/live_feed.py's
        reconnect loop reads this fresh on every attempt rather than caching
        it, since _call_with_reauth can rotate it independently while a feed
        connection is running."""
        return self._jwt_token

    @property
    def feed_token(self) -> Optional[str]:
        """Current market-data feed token, or None if not (yet) authenticated.
        Required by SmartWebSocketV2 alongside jwt_token -- see jwt_token's
        docstring."""
        return self._feed_token

    @staticmethod
    def _now_ist() -> datetime:
        return datetime.now(ZoneInfo("Asia/Kolkata"))

    @staticmethod
    def _strip_bearer(token: str | None) -> str | None:
        if not token:
            return token
        if token.lower().startswith("bearer "):
            return token[7:].strip()
        return token

    def _mark_failed(self, reason: str) -> None:
        self._status = BROKER_FAILED
        self._auth_status = "FAILED"
        self._last_error = reason
        logger.error("[AUTH] Broker FAILED")

    def _apply_tokens(self, jwt: str | None, refresh: str | None, feed: str | None) -> None:
        self._jwt_token = self._strip_bearer(jwt)
        self._refresh_token = refresh
        self._feed_token = feed
        if self._client is not None:
            if self._jwt_token:
                self._client.setAccessToken(self._jwt_token)
            if self._refresh_token:
                self._client.setRefreshToken(self._refresh_token)
            if self._feed_token:
                self._client.setFeedToken(self._feed_token)
        self._jwt_status = "VALID" if self._jwt_token else "MISSING"
        self._feed_status = "VALID" if self._feed_token else "MISSING"
        self._auth_status = "OK" if self._jwt_token and self._feed_token else "FAILED"

    def get_broker_health(self) -> dict[str, object]:
        return {
            "status": self._status,
            "authentication_status": self._auth_status,
            "last_login": self._last_login,
            "last_refresh": self._last_refresh,
            "last_error": self._last_error,
            "recovery_count": self._recovery_count,
            "recovery_count_total": self._recovery_count_total,
            "jwt_status": self._jwt_status,
            "feed_token_status": self._feed_status,
            "ltp_status": self._ltp_status,
            "last_rate_limited": self._last_rate_limited,
            "rate_limit_hits_today": self._rate_limit_hits_today,
            "rate_limit_hits_total": self._rate_limit_hits_total,
        }

    def authenticate(self) -> None:
        missing = [
            key
            for key, value in {
                "SMARTAPI_API_KEY": self.settings.smartapi_api_key,
                "SMARTAPI_CLIENT_ID": self.settings.smartapi_client_id,
                "SMARTAPI_PIN": self.settings.smartapi_pin,
                "SMARTAPI_TOTP_SECRET": self.settings.smartapi_totp_secret,
            }.items()
            if not value
        ]
        if missing:
            if self.settings.live_trading:
                raise SmartAPIError(f"Missing SmartAPI environment variables: {', '.join(missing)}")
            logger.warning(
                "SmartAPI credentials missing; market data will be unavailable until .env is configured"
            )
            return

        try:
            from SmartApi import SmartConnect
        except ImportError as exc:
            raise SmartAPIError("SmartAPI SDK is not installed. Run pip install -r requirements.txt") from exc

        with self._auth_lock:
            if self._status == BROKER_FAILED:
                raise SmartAPIError(f"Broker in FAILED state: {self._last_error}")
            if self._client is not None and self._jwt_token and self._feed_token and self._status == BROKER_CONNECTED:
                return
            if (
                self._client is not None
                and self._jwt_token
                and self._feed_token
                and time.monotonic() - self._last_login_monotonic < 2.0
            ):
                return
            self._status = BROKER_RECONNECTING
            self._auth_status = "RECONNECTING"
            last_error = ""
            for attempt in range(3):
                try:
                    logger.info("[AUTH] Login started")
                    self._client = SmartConnect(self.settings.smartapi_api_key)
                    totp = pyotp.TOTP(self.settings.smartapi_totp_secret).now()
                    logger.info("[AUTH] TOTP generated")
                    session = self._client.generateSession(
                        self.settings.smartapi_client_id,
                        self.settings.smartapi_pin,
                        totp,
                    )
                    if not session or session.get("status") is False:
                        raise SmartAPIError(f"SmartAPI login failed: {session}")
                    data = session.get("data", {})
                    jwt = self._strip_bearer(data.get("jwtToken"))
                    refresh = data.get("refreshToken")
                    feed = data.get("feedToken") or self._client.getfeedToken()
                    if not jwt or not feed:
                        raise SmartAPIError("SmartAPI login failed: missing session tokens")
                    self._apply_tokens(jwt, refresh, feed)
                    self._last_login = self._now_ist()
                    self._last_login_monotonic = time.monotonic()
                    self._last_error = ""
                    self._status = BROKER_CONNECTED
                    logger.info("[AUTH] Login successful")
                    logger.info("[AUTH] JWT updated")
                    logger.info("[AUTH] Feed token updated")
                    return
                except Exception as exc:
                    last_error = str(exc)
                    logger.exception("[AUTH] Recovery failed")
                    if attempt < 2:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                    self._mark_failed(last_error)
                    raise SmartAPIError(last_error) from exc

    def _token_expired(self, response: object) -> bool:
        if not isinstance(response, dict):
            return False
        message = str(response.get("message", "")).lower()
        return response.get("errorCode") in {"AG8001", "AG8003", "AB8050"} or ("token" in message and ("expired" in message or "missing" in message))

    def _rate_limited(self, response: object) -> bool:
        if not isinstance(response, dict):
            return False
        message = str(response.get("message", "")).lower()
        return "access rate" in message or "rate limit" in message

    @staticmethod
    def _is_rate_limit_error_text(text: str) -> bool:
        """14 Aug: Angel's rate-limit rejection is not always the well-formed
        {"status": false, "message": "..."} dict _rate_limited() checks --
        confirmed live, getCandleData rejections come back as a plain-text
        body ("Access denied because of exceeding access rate") that isn't
        valid JSON at all. The SDK's own _request() then raises
        SmartApi.smartExceptions.DataException("Couldn't parse the JSON
        response received from the server: b'...'") instead of returning a
        dict -- which _call_with_reauth's response = func(*args, **kwargs)
        never caught, so this exception sailed straight past _rate_limited/
        _retry_rate_limited to whichever caller's generic except Exception
        happened to be waiting (originator.py's candle-refresh fallback, in
        the confirmed case) and silently fell back to stale data instead of
        ever being retried. This is why _retry_rate_limited's own "Retrying
        rate-limited request" log line never appeared despite the daily
        rejection count being unchanged by two earlier fixes to the throttle
        margin and the retry-bypass -- neither could matter for a failure
        that never reached the code they touched. Checked against the raw
        exception text for the same substrings _rate_limited checks in the
        dict case, so a genuine unrelated JSON-parse failure (a real outage,
        a malformed response for some other reason) still propagates as
        before rather than being misrouted into the rate-limit retry path."""
        lowered = text.lower()
        return "access rate" in lowered or "rate limit" in lowered

    def _refresh_session(self) -> None:
        with self._auth_lock:
            if self._status == BROKER_FAILED:
                raise SmartAPIError(f"Broker in FAILED state: {self._last_error}")
            if not self._client or not self._refresh_token:
                self.authenticate()
                return
            if self._jwt_token and self._feed_token and time.monotonic() - self._last_refresh_monotonic < 2.0:
                return
            self._status = BROKER_RECONNECTING
            self._auth_status = "RECONNECTING"
            last_error = ""
            for attempt in range(3):
                try:
                    logger.info("[AUTH] Refresh started")
                    response = self._client.generateToken(self._refresh_token)
                    if not response or response.get("status") is False:
                        raise SmartAPIError(f"SmartAPI refresh failed: {response}")
                    data = response.get("data", {})
                    jwt = self._strip_bearer(data.get("jwtToken") or self._jwt_token)
                    refresh = data.get("refreshToken") or self._refresh_token
                    feed = data.get("feedToken") or self._client.getfeedToken() or self._feed_token
                    if not jwt or not feed:
                        raise SmartAPIError("SmartAPI refresh failed: missing refreshed tokens")
                    self._apply_tokens(jwt, refresh, feed)
                    self._last_refresh = self._now_ist()
                    self._last_refresh_monotonic = time.monotonic()
                    self._last_error = ""
                    self._status = BROKER_CONNECTED
                    logger.info("[AUTH] Refresh successful")
                    logger.info("[AUTH] JWT updated")
                    logger.info("[AUTH] Feed token updated")
                    return
                except Exception as exc:
                    last_error = str(exc)
                    logger.exception("[AUTH] Recovery failed")
                    if attempt < 2:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                    logger.exception("[AUTH] Refresh failed; performing full TOTP login")
                    self._client = None
                    self._jwt_token = None
                    self._refresh_token = None
                    self._feed_token = None
                    self._jwt_status = "MISSING"
                    self._feed_status = "MISSING"
                    self.authenticate()
                    return
            self._mark_failed(last_error)
            raise SmartAPIError(last_error)

    def _retry_rate_limited(
        self,
        func,
        method_name: str | None,
        *args,
        throttle: Callable[[], None] | None = None,
        **kwargs,
    ):
        """Retries a rate-limited call with capped exponential backoff and
        never marks the broker FAILED on exhaustion.

        Root cause of the Friday 11:48-14:33 outage: the previous version of
        this logic gave a rate-limited call exactly 3 quick attempts (~3.5s
        total) before calling _mark_failed, which latches self._status to
        BROKER_FAILED -- and every subsequent call, on ANY endpoint, then
        fails instantly (see the BROKER_FAILED guards in authenticate/
        _refresh_session/_call_with_reauth/client) until the process is
        manually restarted. "Access denied because of exceeding access rate"
        is an externally-imposed, self-clearing cooldown, not a broken
        session -- it does not mean the JWT/refresh token are bad, so it must
        never be treated the same as an auth failure. This retries for
        longer, and on exhaustion raises SmartAPIRateLimitedError while
        leaving self._status untouched, so the very next call (30s/5min
        later, whatever the caller's own cadence is) gets a clean attempt
        instead of a bricked connection.

        13 Aug: each retry attempt is a real HTTP dispatch to the same
        rate-limited endpoint, but until now it fired straight after the
        backoff sleep with no relation at all to _throttle_quote_call's
        shared lock/timestamp -- neither waiting on it nor updating it. A
        quote-family retry could therefore land inside another thread's
        legitimately-throttled 1.3s window (that thread computes its wait
        from a timestamp this retry never touched), and the collision
        produces exactly the "still rejected despite the widened margin"
        symptom seen in production after the 12 Aug fix: widening
        _MIN_QUOTE_INTERVAL_SECONDS does nothing for a dispatch this loop
        never gates through it. `throttle`, when the caller is part of the
        quote family, is now invoked before every retry dispatch so it both
        waits its turn and records itself as the last call, closing that
        gap. Callers outside the quote family (order placement) pass no
        throttle and are unaffected.
        """
        total_wait = 0.0
        for attempt in range(_RATE_LIMIT_MAX_ATTEMPTS):
            delay = min(0.5 * (2 ** attempt), _RATE_LIMIT_BACKOFF_CAP_SECONDS)
            total_wait += delay
            time.sleep(delay)
            if throttle is not None:
                throttle()
            retry_func = getattr(self._client, method_name, func) if method_name and self._client is not None else func
            logger.info("[AUTH] Retrying rate-limited request (attempt %s/%s)", attempt + 1, _RATE_LIMIT_MAX_ATTEMPTS)
            try:
                retry_response = retry_func(*args, **kwargs)
                still_limited = self._rate_limited(retry_response)
            except Exception as exc:
                # A retry can hit the same non-JSON rejection shape as the
                # initial call (see _is_rate_limit_error_text) -- treat it as
                # "still rate-limited, keep retrying" rather than aborting the
                # loop. Anything else re-raises, same as an uncaught exception
                # always has here.
                if not self._is_rate_limit_error_text(str(exc)):
                    raise
                retry_response = None
                still_limited = True
            if not still_limited:
                logger.info("[AUTH] Rate limit recovered after %s attempt(s)", attempt + 1)
                return retry_response
            today = self._now_ist().date()
            if self._rate_limit_date != today:
                self._rate_limit_hits_today = 0
                self._rate_limit_date = today
            self._rate_limit_hits_today += 1
            self._rate_limit_hits_total += 1
            self._last_rate_limited = self._now_ist()
        logger.error(
            "[AUTH] Rate limit still in effect after %s attempts (%.1fs total) -- leaving broker session "
            "intact for the next call rather than marking it FAILED",
            _RATE_LIMIT_MAX_ATTEMPTS, total_wait,
        )
        raise SmartAPIRateLimitedError(
            "SmartAPI rate limit recovery failed for this call; broker session left active for retry"
        )

    def _call_with_reauth(self, func, *args, throttle: Callable[[], None] | None = None, **kwargs):
        """throttle, when passed, is a quote-family caller's own
        _throttle_quote_call bound method. It gates and records every retry
        dispatch below (rate-limit backoff and post-reauth alike), not just
        the initial call above -- see _retry_rate_limited's docstring for why
        that matters. Non-quote callers (order placement) pass none and
        retry exactly as before."""
        if self._status == BROKER_FAILED:
            raise SmartAPIError(f"Broker in FAILED state: {self._last_error}")
        method_name = getattr(func, "__name__", None)
        try:
            response = func(*args, **kwargs)
        except Exception as exc:
            # See _is_rate_limit_error_text's docstring: a non-JSON rate-limit
            # rejection surfaces as an exception, not a response dict, and
            # must be routed into the same retry path a dict-shaped rejection
            # gets below -- otherwise it never reaches _retry_rate_limited at
            # all. Anything else (a real parse failure, a network error)
            # re-raises unchanged.
            if not self._is_rate_limit_error_text(str(exc)):
                raise
            logger.warning("[AUTH] Access rate limit detected (non-JSON rejection): %s", exc)
            return self._retry_rate_limited(func, method_name, *args, throttle=throttle, **kwargs)
        auth_error = self._token_expired(response)
        rate_limited = self._rate_limited(response)
        if not auth_error and not rate_limited:
            return response

        code = ""
        if isinstance(response, dict):
            code = str(response.get("errorCode") or "")
            if code == "AG8001":
                logger.info("[AUTH] AG8001 detected")
            elif code == "AG8003":
                logger.info("[AUTH] AG8003 detected")
            elif code == "AB8050":
                logger.info("[AUTH] AB8050 detected")
            elif rate_limited:
                logger.warning("[AUTH] Access rate limit detected")

        if rate_limited and not auth_error:
            # Pure rate limiting: handled entirely by the backoff retry above,
            # which never touches auth/session state. Let SmartAPIRateLimitedError
            # propagate as-is rather than folding it into the generic except
            # below -- callers that care can distinguish "try again shortly"
            # from a real recovery failure.
            return self._retry_rate_limited(func, method_name, *args, throttle=throttle, **kwargs)

        try:
            self._refresh_session()
        except Exception:
            logger.exception("[AUTH] Recovery failed")
            raise

        if throttle is not None:
            throttle()
        retry_func = getattr(self._client, method_name, func) if method_name and self._client is not None else func
        logger.info("[AUTH] Retrying original request")
        retry_response = retry_func(*args, **kwargs)
        if self._rate_limited(retry_response):
            # The freshly-refreshed session is itself being rate-limited --
            # still the same transient, non-fatal condition, so it gets the
            # same patient backoff rather than an immediate _mark_failed.
            return self._retry_rate_limited(func, method_name, *args, throttle=throttle, **kwargs)
        if self._token_expired(retry_response):
            self._mark_failed(f"Recovery failed: {retry_response}")
            logger.error("[AUTH] Recovery failed; API response: %s", retry_response)
            raise SmartAPIError(f"SmartAPI recovery failed: {retry_response}")
        logger.info("[AUTH] Recovery successful")
        today = self._now_ist().date()
        if self._recovery_date != today:
            self._recovery_count = 0
            self._recovery_date = today
        self._recovery_count += 1
        self._recovery_count_total += 1
        return retry_response

    @property
    def client(self) -> Any:
        if self._client is None:
            self.authenticate()
        if self._status == BROKER_FAILED:
            raise SmartAPIError(f"Broker in FAILED state: {self._last_error}")
        return self._client

    def _throttle_quote_call(self) -> None:
        """Serializes every ltpData call (from any thread) to at least
        _MIN_QUOTE_INTERVAL_SECONDS apart, process-wide -- see the constant's
        comment for why this matters now that several independent loops share
        this one rate-limited endpoint.

        13 Aug: logs the measured gap and computed wait on every call, at
        INFO level. Temporary ground-truth instrumentation -- production
        kept rejecting calls (55/day, worse than the pre-fix 38/day
        baseline) after the 12 Aug margin widening, which should have been
        impossible if every quote-family dispatch actually went through this
        gate. It didn't: _retry_rate_limited's own retries bypassed it
        entirely (fixed in this same change, see its docstring). This log
        line is what would have made that visible directly instead of by
        static analysis -- keep it deployed for a few sessions after the fix
        ships to confirm gaps never fall meaningfully under the 1.3s
        minimum, then remove it once that's established.

        9 Sep 2026: the >3s WARNING measures total elapsed time from BEFORE
        this call attempts to acquire self._quote_rate_lock, not just the
        in-lock sleep computed below -- that sleep alone can never exceed
        _MIN_QUOTE_INTERVAL_SECONDS (1.3s), so it could never itself cross a
        3s threshold. Real contention shows up as callers queued waiting to
        ACQUIRE the lock in the first place (several threads wanting a quote
        at once, each serialized 1.3s apart) -- that queueing time happens
        entirely before the `with` block below, so it has to be measured
        from outside it."""
        waiting_since = time.monotonic()
        with self._quote_rate_lock:
            gap = time.monotonic() - self._last_quote_call_monotonic
            wait = _MIN_QUOTE_INTERVAL_SECONDS - gap
            if wait > 0:
                logger.info(
                    "[THROTTLE] gap=%.3fs since last quote call, sleeping %.3fs to reach %.2fs minimum",
                    gap, wait, _MIN_QUOTE_INTERVAL_SECONDS,
                )
                time.sleep(wait)
            else:
                logger.info(
                    "[THROTTLE] gap=%.3fs since last quote call, no wait needed (minimum %.2fs)",
                    gap, _MIN_QUOTE_INTERVAL_SECONDS,
                )
            self._last_quote_call_monotonic = time.monotonic()
        total_waited = time.monotonic() - waiting_since
        if total_waited > _THROTTLE_WAIT_WARN_SECONDS:
            logger.warning(
                "[THROTTLE] Call waited %.2fs total (lock queue + spacing) before proceeding -- "
                "exceeds the %.1fs warn threshold, real contention is queued behind the shared throttle",
                total_waited, _THROTTLE_WAIT_WARN_SECONDS,
            )

    def get_ltp(self, exchange: str, tradingsymbol: str, symboltoken: str) -> float:
        self._throttle_quote_call()
        started = time.perf_counter()
        if self._client is None:
            self.authenticate()
        if self._client is None:
            raise SmartAPIError("SmartAPI is not authenticated; configure credentials for market data")
        response = self._call_with_reauth(
    	    self.client.ltpData,
    	    exchange,
    	    tradingsymbol,
    	    symboltoken,
    	    throttle=self._throttle_quote_call,
	)
        if not response or response.get("status") is False:
            self._ltp_status = "FAILED"
            raise SmartAPIError(f"LTP request failed for {tradingsymbol}: {response}")
        try:
            value = float(response["data"]["ltp"])
            self._ltp_status = "OK"
            logger.info("SmartAPI ltpData latency_ms=%.2f", (time.perf_counter() - started) * 1000)
            return value
        except (KeyError, TypeError, ValueError) as exc:
            self._ltp_status = "FAILED"
            raise SmartAPIError(f"Unexpected LTP response for {tradingsymbol}: {response}") from exc

    def get_banknifty_spot(self) -> float:
        return self.get_ltp(
            self.settings.banknifty_spot_exchange,
            self.settings.banknifty_spot_symbol,
            self.settings.banknifty_spot_token,
        )

    def get_index_spot(self, index: Any) -> float:
        """Generalized spot-price fetch for any configured index (BankNifty/Nifty/Sensex/...).

        9 Sep 2026, Phase 2 item 1 of the "portal unresponsive during market
        hours" investigation: consults self.feed_store (app.live_feed.
        LiveFeedStore, set once by app/main.py's lifespan once the WebSocket
        feed exists) first. A reading fresher than self._spot_feed_
        freshness_seconds (default 3s -- deliberately far tighter than the
        feed's own is_live flag, which only flips false after 30s of no
        ticks and exists for the dashboard's staleness badge, a different
        concern) is returned directly, at zero SmartAPI/throttle cost.
        Every high-frequency spot-price caller (Quick Scalp's and Validated
        Signal's exit polls included) benefits automatically just by calling
        this method -- none of them need their own feed-store plumbing.
        Falls straight through to the original REST-via-throttle path when
        feed_store is unset (most test contexts) or has no reading fresh
        enough for this index."""
        if not index.spot_token:
            raise SmartAPIError(
                f"{index.symbol} spot token is not configured. Set it in Settings > Instruments before trading this index."
            )
        if self.feed_store is not None:
            entry = self.feed_store.get(index.symbol)
            if entry is not None:
                age = entry.get("age_seconds")
                if age is not None and age < self._spot_feed_freshness_seconds:
                    logger.debug(
                        "[SPOT] %s: using LiveFeedStore price %.2f (age %.2fs < %.1fs freshness window)",
                        index.symbol, entry["price"], age, self._spot_feed_freshness_seconds,
                    )
                    return entry["price"]
        logger.debug(
            "[SPOT] %s: LiveFeedStore reading absent or stale, falling back to REST via the quote throttle",
            index.symbol,
        )
        return self.get_ltp(index.spot_exchange, index.spot_symbol, index.spot_token)

    def get_index_ohlc(self, index: Any) -> dict[str, float] | None:
        """Real exchange-reported day open/high/low/close for an index, via
        getMarketData's OHLC mode -- same /quote rate-limit family as get_ltp,
        so it shares the same throttle. Angel One's index feed has been
        reported (SmartAPI forum, NIFTY OHLC request) to sometimes return 0 for
        open/high/low on pure index instruments even when close/ltp are
        populated -- so this returns None rather than zeros when that happens,
        letting the caller fall back to its own data instead of trusting a
        broken reading. Best-effort only: any failure here should never block
        a caller that has other data to fall back on."""
        if not index.spot_token:
            return None
        self._throttle_quote_call()
        try:
            response = self._call_with_reauth(
                self.client.getMarketData,
                "OHLC",
                {index.spot_exchange: [index.spot_token]},
                throttle=self._throttle_quote_call,
            )
        except Exception as exc:
            logger.info("SmartAPI getMarketData(OHLC) failed for %s: %s", index.symbol, exc)
            return None
        if not response or response.get("status") is False:
            return None
        try:
            fetched = response["data"]["fetched"]
            if not fetched:
                return None
            row = fetched[0]
            values = {
                "open": float(row.get("open") or 0),
                "high": float(row.get("high") or 0),
                "low": float(row.get("low") or 0),
                "close": float(row.get("close") or 0),
            }
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            logger.info("Unexpected getMarketData(OHLC) response for %s: %s (%s)", index.symbol, response, exc)
            return None
        # Angel's index feed sometimes reports open/high/low as 0 while close
        # is populated -- treat that as "not really available" rather than
        # real zeros a trading decision could act on.
        if values["open"] <= 0 or values["high"] <= 0 or values["low"] <= 0:
            logger.info("SmartAPI getMarketData(OHLC) returned incomplete data for %s: %s", index.symbol, values)
            return None
        return values

    def get_market_data(self, mode: str, exchange_tokens: dict[str, list[str]]) -> list[dict[str, Any]]:
        """Batched quotes via getMarketData. Returns the 'fetched' rows.

        mode is LTP, OHLC or FULL. FULL is the only one carrying open interest
        and traded volume, which is what the option-chain archive needs.

        Batching is the point: getMarketData takes up to 50 tokens per request,
        so a 168-strike chain costs 4 slots against the throttle where 168
        ltpData calls would cost 168 and take nearly three minutes to serialise.

        Same /quote rate-limit family as get_ltp, so it shares the throttle.
        Returns [] rather than raising when the response is unusable -- callers
        are archival or best-effort, and a bad quote payload should never take
        down a loop that has other work to do.
        """
        self._throttle_quote_call()
        try:
            response = self._call_with_reauth(
                self.client.getMarketData,
                mode,
                {exchange: [str(token) for token in tokens] for exchange, tokens in exchange_tokens.items()},
                throttle=self._throttle_quote_call,
            )
        except Exception as exc:
            logger.info("SmartAPI getMarketData(%s) failed: %s", mode, exc)
            return []
        if not response or response.get("status") is False:
            logger.info("SmartAPI getMarketData(%s) returned no data: %s", mode, response)
            return []
        try:
            fetched = response["data"]["fetched"]
        except (KeyError, TypeError):
            logger.info("Unexpected getMarketData(%s) response shape: %s", mode, response)
            return []
        if not isinstance(fetched, list):
            return []
        unfetched = (response.get("data") or {}).get("unfetched") or []
        if unfetched:
            # Not an error: Angel returns partial results rather than failing
            # the batch. Logged because a token that never fetches is usually a
            # delisted or wrongly-normalised instrument, not a transient.
            logger.info("getMarketData(%s): %s token(s) unfetched", mode, len(unfetched))
        return fetched

    def get_option_greeks(self, name: str, expirydate: str) -> list[dict[str, Any]]:
        """Per-strike greeks including implied volatility, via optionGreek.

        Optional by design. The endpoint is not present in every SmartAPI SDK
        version, so its absence is detected rather than assumed and reported as
        an empty result. The option-chain archive treats IV as nullable for
        exactly this reason -- losing IV is acceptable, losing the OI and
        volume alongside it would not be.

        name is the underlying (e.g. "BANKNIFTY"), expirydate is DDMMMYYYY.
        """
        method = getattr(self.client, "optionGreek", None)
        if method is None:
            logger.info(
                "SmartAPI SDK has no optionGreek method; implied volatility will not be "
                "recorded. Everything else in the option-chain snapshot is unaffected."
            )
            return []
        self._throttle_quote_call()
        try:
            response = self._call_with_reauth(
                method, {"name": name, "expirydate": expirydate}, throttle=self._throttle_quote_call
            )
        except Exception as exc:
            logger.info("SmartAPI optionGreek failed for %s %s: %s", name, expirydate, exc)
            return []
        if not response or response.get("status") is False:
            return []
        data = response.get("data") or []
        return data if isinstance(data, list) else []

    def get_candles(
        self,
        exchange: str,
        symboltoken: str,
        interval: str,
        from_dt: str,
        to_dt: str,
    ) -> list[list[Any]]:
        """Historical OHLCV candles via getCandleData.

        from_dt/to_dt are IST strings in SmartAPI's required "YYYY-MM-DD HH:MM"
        format. Returns raw rows: [timestamp_ist, open, high, low, close, volume].

        Shares the same throttle as the quote calls. That's deliberately
        conservative -- getCandleData sits in a different rate-limit bucket to
        /quote, but this method runs alongside live trading loops that already
        contend for the quote budget, and a historical backfill is never worth
        starving an entry/exit check.

        Note for option contracts specifically: Angel One only serves candles
        for instruments still present in the live scrip master. Once a contract
        expires it drops out and its history becomes permanently unretrievable,
        which is why the 20-24 Jul option pull has to happen before the 28-Jul
        expiry rather than whenever convenient.
        """
        self._throttle_quote_call()
        params = {
            "exchange": exchange,
            "symboltoken": str(symboltoken),
            "interval": interval,
            "fromdate": from_dt,
            "todate": to_dt,
        }
        response = self._call_with_reauth(self.client.getCandleData, params, throttle=self._throttle_quote_call)
        if not response or response.get("status") is False:
            raise SmartAPIError(f"getCandleData failed for {symboltoken}: {response}")
        data = response.get("data") or []
        if not isinstance(data, list):
            raise SmartAPIError(f"Unexpected getCandleData response for {symboltoken}: {response}")
        return data

    def place_market_order(
        self,
        contract: OptionContract,
        transaction_type: str,
        quantity: int,
    ) -> Optional[str]:
        if not self.settings.live_trading:
            logger.info(
                "Paper %s order: %s qty=%s",
                transaction_type,
                contract.tradingsymbol,
                quantity,
            )
            return "PAPER_ORDER"

        orderparams = {
            "variety": self.settings.order_variety,
            "tradingsymbol": contract.tradingsymbol,
            "symboltoken": contract.symboltoken,
            "transactiontype": transaction_type,
            "exchange": contract.exchange,
            "ordertype": "MARKET",
            "producttype": self.settings.product_type,
            "duration": "DAY",
            "price": "0",
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(quantity),
        }
        response = self._call_with_reauth(
    	    self.client.placeOrder,
    	    orderparams,
	)
        if isinstance(response, str):
            return response
        if response and response.get("status") is not False:
            return str(response.get("data", {}).get("orderid") or response.get("orderid"))
        raise SmartAPIError(f"Order placement failed: {response}")

    def get_order_status(self, order_id: str) -> Optional[dict[str, Any]]:
        """One order's row from Angel's order book, or None when the book
        doesn't (yet) list it. Read-only. Used by app.live_orders to confirm a
        real fill -- placeOrder only returns an order id, never a fill price,
        so without this a live trade's entry/exit price would be the LTP the
        bot saw, not what the broker actually filled at. Order-book calls are
        a different rate-limit bucket from the quote family, so no quote
        throttle here (same as place_market_order)."""
        response = self._call_with_reauth(self.client.orderBook)
        if not response or not isinstance(response, dict) or response.get("status") is False:
            raise SmartAPIError(f"orderBook failed: {response}")
        for row in response.get("data") or []:
            if str(row.get("orderid")) == str(order_id):
                return row
        return None

    def close_position(self, contract: OptionContract, quantity: int) -> Optional[str]:
        return self.place_market_order(contract, "SELL", quantity)
