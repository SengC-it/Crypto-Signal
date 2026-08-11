from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from collections import deque
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import Candle, FundingRate


class MarketDataError(RuntimeError):
    """An error returned by the public Binance Futures market-data API."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class RequestBudget:
    """Conservative IP request-weight budget shared by worker threads."""

    def __init__(self, max_weight_per_minute: int = 1800):
        self.max_weight_per_minute = max(1, max_weight_per_minute)
        self._events: deque[tuple[float, int]] = deque()
        self._lock = Lock()

    def reserve(self, weight: int) -> None:
        weight = max(1, weight)
        while True:
            wait_seconds = 0.0
            now = time.monotonic()
            with self._lock:
                while self._events and now - self._events[0][0] >= 60.0:
                    self._events.popleft()
                used = sum(item[1] for item in self._events)
                if used + weight <= self.max_weight_per_minute:
                    self._events.append((now, weight))
                    return
                wait_seconds = max(0.1, 60.0 - (now - self._events[0][0]))
            time.sleep(min(wait_seconds, 60.0))


@dataclass(frozen=True)
class MarkSnapshot:
    symbol: str
    mark_price: float
    funding_rate: float
    next_funding_time_ms: int
    observed_time_ms: int


@dataclass(frozen=True)
class KlineFetchResult:
    candles: dict[str, list[Candle]]
    errors: dict[str, str]


class BinanceFuturesPublicClient:
    """Small dependency-free client for Binance USDⓈ-M public endpoints.

    The scanner intentionally uses REST polling for the first live MVP.  It is
    easy to run on a small host, has no websocket dependency, and keeps all
    exchange access in one replaceable adapter for deterministic tests.
    """

    def __init__(
        self,
        base_url: str = "https://fapi.binance.com",
        timeout_seconds: float = 15.0,
        retries: int = 2,
        user_agent: str = "cryptosignal-shadow-scanner/0.1",
        max_weight_per_minute: int = 1800,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.retries = max(0, retries)
        self.user_agent = user_agent
        self.request_budget = RequestBudget(max_weight_per_minute)
        self.last_used_weight = 0

    @staticmethod
    def _request_weight(path: str, params: dict[str, object] | None) -> int:
        limit = int((params or {}).get("limit") or 500)
        if path.endswith("/klines") or path.endswith("/markPriceKlines"):
            if limit < 100:
                return 1
            if limit < 500:
                return 2
            if limit <= 1000:
                return 5
            return 10
        if path.endswith("/premiumIndex"):
            return 10
        if path.endswith("/ticker/24hr") and not (params or {}).get("symbol"):
            return 40
        return 1

    def _get_json(
        self,
        path: str,
        params: dict[str, object] | None = None,
    ) -> object:
        query = urlencode({key: value for key, value in (params or {}).items() if value is not None})
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{query}"
        self.request_budget.reserve(self._request_weight(path, params))
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": self.user_agent,
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                used_weight = response.headers.get("X-MBX-USED-WEIGHT-1M")
                if used_weight:
                    try:
                        self.last_used_weight = int(used_weight)
                    except ValueError:
                        pass
                payload = response.read()
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            retry_after = exc.headers.get("Retry-After")
            retry_after_seconds = None
            if retry_after:
                try:
                    retry_after_seconds = float(retry_after)
                except ValueError:
                    retry_after_seconds = None
            suffix = f" retry_after={retry_after}" if retry_after else ""
            raise MarketDataError(
                f"GET {path} failed status={exc.code}{suffix}: {body}",
                status_code=exc.code,
                retry_after_seconds=retry_after_seconds,
            ) from exc
        except URLError as exc:
            raise MarketDataError(f"GET {path} network error: {exc.reason}") from exc
        except TimeoutError as exc:
            raise MarketDataError(f"GET {path} timed out") from exc

        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketDataError(f"GET {path} returned invalid JSON") from exc

    def fetch_exchange_info(self) -> dict[str, object]:
        payload = self._get_json("/fapi/v1/exchangeInfo")
        if not isinstance(payload, dict):
            raise MarketDataError("exchangeInfo response is not an object")
        return payload

    def fetch_server_time(self) -> int:
        payload = self._get_json("/fapi/v1/time")
        if not isinstance(payload, dict) or "serverTime" not in payload:
            raise MarketDataError("server time response is invalid")
        return int(payload["serverTime"])

    def fetch_24hr_tickers(self) -> list[dict[str, object]]:
        payload = self._get_json("/fapi/v1/ticker/24hr")
        if not isinstance(payload, list):
            raise MarketDataError("24hr ticker response is not a list")
        return [item for item in payload if isinstance(item, dict)]

    def list_usdt_perpetual_symbols(
        self,
        min_listing_age_days: int = 0,
        min_quote_volume: float = 0.0,
        top_n: int | None = None,
        as_of_ms: int | None = None,
    ) -> list[str]:
        payload = self.fetch_exchange_info()
        raw_symbols = payload.get("symbols")
        if not isinstance(raw_symbols, list):
            raise MarketDataError("exchangeInfo response has no symbols list")
        reference_ms = as_of_ms or int(time.time() * 1000)
        candidates = [
            item
            for item in raw_symbols
            if isinstance(item, dict)
            and item.get("status") == "TRADING"
            and item.get("contractType") == "PERPETUAL"
            and item.get("quoteAsset") == "USDT"
            and item.get("symbol")
        ]
        if min_listing_age_days > 0:
            candidates = [
                item
                for item in candidates
                if reference_ms - int(item.get("onboardDate", 0))
                >= min_listing_age_days * 86_400_000
            ]
        ticker_by_symbol: dict[str, float] = {}
        if min_quote_volume > 0 or top_n:
            for item in self.fetch_24hr_tickers():
                try:
                    ticker_by_symbol[str(item["symbol"])] = float(item.get("quoteVolume", 0.0))
                except (KeyError, TypeError, ValueError):
                    continue
            candidates = [
                item
                for item in candidates
                if ticker_by_symbol.get(str(item["symbol"]), 0.0) >= min_quote_volume
            ]
            candidates.sort(
                key=lambda item: ticker_by_symbol.get(str(item["symbol"]), 0.0),
                reverse=True,
            )
        else:
            candidates.sort(key=lambda item: str(item["symbol"]))
        if top_n is not None:
            if top_n <= 0:
                raise ValueError("top_n must be positive")
            candidates = candidates[:top_n]
        return [str(item["symbol"]) for item in candidates]

    @staticmethod
    def parse_kline(symbol: str, row: list[object]) -> Candle:
        if len(row) < 9:
            raise MarketDataError(f"invalid kline row for {symbol}: expected 9 fields")
        try:
            return Candle(
                symbol=symbol,
                open_time_ms=int(row[0]),
                close_time_ms=int(row[6]),
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
                quote_volume=float(row[7]),
                trade_count=int(row[8]),
            )
        except (TypeError, ValueError, IndexError) as exc:
            raise MarketDataError(f"invalid numeric kline row for {symbol}") from exc

    def fetch_klines(
        self,
        symbol: str,
        interval: str = "5m",
        limit: int = 1000,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list[Candle]:
        if limit <= 0 or limit > 1500:
            raise ValueError("Binance kline limit must be between 1 and 1500")
        payload = self._get_json(
            "/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": interval,
                "limit": limit,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
            },
        )
        if not isinstance(payload, list):
            raise MarketDataError(f"klines response for {symbol} is not a list")
        candles = [self.parse_kline(symbol, row) for row in payload if isinstance(row, list)]
        candles.sort(key=lambda candle: candle.open_time_ms)
        return candles

    def fetch_mark_price_klines(
        self,
        symbol: str,
        interval: str = "5m",
        limit: int = 1000,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list[Candle]:
        if limit <= 0 or limit > 1500:
            raise ValueError("Binance kline limit must be between 1 and 1500")
        payload = self._get_json(
            "/fapi/v1/markPriceKlines",
            {
                "symbol": symbol,
                "interval": interval,
                "limit": limit,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
            },
        )
        if not isinstance(payload, list):
            raise MarketDataError(f"markPriceKlines response for {symbol} is not a list")
        candles = [self.parse_kline(symbol, row) for row in payload if isinstance(row, list)]
        candles.sort(key=lambda candle: candle.open_time_ms)
        return candles

    def fetch_klines_bulk(
        self,
        symbols: list[str],
        interval: str = "5m",
        limit: int = 1000,
        workers: int = 8,
        start_times_ms: dict[str, int] | None = None,
    ) -> KlineFetchResult:
        unique_symbols = list(dict.fromkeys(symbols))
        candles: dict[str, list[Candle]] = {}
        errors: dict[str, str] = {}

        def fetch_one(symbol: str) -> tuple[str, list[Candle]]:
            last_error: Exception | None = None
            for attempt in range(self.retries + 1):
                try:
                    return symbol, self.fetch_klines(
                        symbol,
                        interval,
                        limit,
                        start_time_ms=(start_times_ms or {}).get(symbol),
                    )
                except MarketDataError as exc:
                    last_error = exc
                    retryable = exc.status_code in {418, 429, 500, 502, 503, 504}
                    if not retryable or attempt >= self.retries:
                        break
                    time.sleep(
                        min(
                            exc.retry_after_seconds or 2.0 ** attempt,
                            60.0,
                        )
                    )
            raise last_error or MarketDataError(f"failed to fetch {symbol}")

        worker_count = max(1, min(workers, len(unique_symbols) or 1))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(fetch_one, symbol): symbol
                for symbol in unique_symbols
            }
            for future in as_completed(futures):
                requested_symbol = futures[future]
                try:
                    symbol, series = future.result()
                except Exception as exc:  # preserve one-symbol failure and continue
                    errors[requested_symbol] = str(exc)
                    continue
                candles[symbol] = series
        return KlineFetchResult(candles=candles, errors=errors)

    def fetch_premium_index_all(self) -> list[dict[str, object]]:
        payload = self._get_json("/fapi/v1/premiumIndex")
        if isinstance(payload, dict):
            return [payload]
        if not isinstance(payload, list):
            raise MarketDataError("premiumIndex response is not a list")
        return [item for item in payload if isinstance(item, dict)]

    def fetch_mark_snapshots(self, observed_time_ms: int | None = None) -> dict[str, MarkSnapshot]:
        observed = observed_time_ms or int(time.time() * 1000)
        snapshots: dict[str, MarkSnapshot] = {}
        for item in self.fetch_premium_index_all():
            try:
                symbol = str(item["symbol"])
                snapshots[symbol] = MarkSnapshot(
                    symbol=symbol,
                    mark_price=float(item["markPrice"]),
                    funding_rate=float(item.get("lastFundingRate", 0.0)),
                    next_funding_time_ms=int(item.get("nextFundingTime", 0)),
                    observed_time_ms=observed,
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise MarketDataError("premiumIndex contains an invalid record") from exc
        return snapshots

    def fetch_funding_rates(
        self,
        symbol: str,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[FundingRate]:
        payload = self._get_json(
            "/fapi/v1/fundingRate",
            {
                "symbol": symbol,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
                "limit": limit,
            },
        )
        if not isinstance(payload, list):
            raise MarketDataError(f"fundingRate response for {symbol} is not a list")
        result: list[FundingRate] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            try:
                result.append(
                    FundingRate(
                        symbol=str(item["symbol"]),
                        funding_time_ms=int(item["fundingTime"]),
                        rate=float(item["fundingRate"]),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise MarketDataError(f"fundingRate contains an invalid record for {symbol}") from exc
        result.sort(key=lambda item: item.funding_time_ms)
        return result
