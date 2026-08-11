from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .models import Candle, FundingRate


_INTERVAL_PATTERN = re.compile(r"-(?P<interval>\d+[smhdwM])-\d{4}-\d{2}")
_PERIOD_PATTERN = re.compile(
    r"-(?P<interval>\d+[smhdwM])-(?P<period>\d{4}-\d{2})\.(?:csv|zip)$"
)


@dataclass
class DataAudit:
    root: str
    file_count: int = 0
    bytes_by_extension: dict[str, int] = field(default_factory=dict)
    interval_file_counts: dict[str, int] = field(default_factory=dict)
    sample_paths: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "root": self.root,
            "file_count": self.file_count,
            "bytes_by_extension": dict(sorted(self.bytes_by_extension.items())),
            "interval_file_counts": dict(sorted(self.interval_file_counts.items())),
            "sample_paths": self.sample_paths,
        }


@dataclass(frozen=True)
class CandleQuality:
    """Basic quality facts for a loaded candle series.

    Gaps are reported but are not treated as invalid: Binance may omit a
    candle when there are no trades. Duplicate timestamps, non-monotonic data,
    and impossible OHLC values are invalid for the backtest.
    """

    symbol: Optional[str]
    count: int
    first_open_time_ms: Optional[int]
    last_open_time_ms: Optional[int]
    duplicate_open_times: int
    non_monotonic: int
    invalid_ohlc: int
    gap_count: int
    max_gap_ms: int

    @property
    def valid(self) -> bool:
        return not (
            self.duplicate_open_times
            or self.non_monotonic
            or self.invalid_ohlc
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "count": self.count,
            "first_open_time_ms": self.first_open_time_ms,
            "last_open_time_ms": self.last_open_time_ms,
            "duplicate_open_times": self.duplicate_open_times,
            "non_monotonic": self.non_monotonic,
            "invalid_ohlc": self.invalid_ohlc,
            "gap_count": self.gap_count,
            "max_gap_ms": self.max_gap_ms,
            "valid": self.valid,
        }


def _infer_symbol(path: Path) -> str:
    for parent in path.parents:
        name = parent.name
        if re.fullmatch(r"[A-Za-z0-9_]+USDT", name):
            return name
    match = re.match(r"(?P<symbol>.+?)-\d+[smhdwM]-\d{4}-\d{2}", path.stem)
    return match.group("symbol") if match else path.stem


def _to_float(row: dict[str, str], key: str) -> float:
    value = row.get(key, "")
    return float(value) if value not in (None, "") else 0.0


def _parse_kline_reader(
    reader: csv.DictReader,
    source: Path,
    symbol: Optional[str],
) -> list[Candle]:
    resolved_symbol = symbol or _infer_symbol(source)
    candles: list[Candle] = []
    required = {"open_time", "open", "high", "low", "close", "volume", "close_time"}
    missing = required.difference(reader.fieldnames or [])
    if missing:
        raise ValueError(f"{source} is missing kline columns: {sorted(missing)}")
    for row in reader:
        candles.append(
            Candle(
                symbol=resolved_symbol,
                open_time_ms=int(row["open_time"]),
                close_time_ms=int(row["close_time"]),
                open=_to_float(row, "open"),
                high=_to_float(row, "high"),
                low=_to_float(row, "low"),
                close=_to_float(row, "close"),
                volume=_to_float(row, "volume"),
                quote_volume=_to_float(row, "quote_volume"),
                trade_count=int(float(row.get("count") or 0)),
            )
        )
    return sorted(candles, key=lambda item: item.open_time_ms)


def load_kline_csv(path: str | Path, symbol: Optional[str] = None) -> list[Candle]:
    path = Path(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return _parse_kline_reader(csv.DictReader(handle), path, symbol)


def load_kline_zip(path: str | Path, symbol: Optional[str] = None) -> list[Candle]:
    path = Path(path)
    with zipfile.ZipFile(path) as archive:
        members = [
            name
            for name in archive.namelist()
            if name.lower().endswith(".csv") and not name.endswith("/")
        ]
        if not members:
            raise ValueError(f"{path} does not contain a kline CSV")
        if len(members) > 1:
            raise ValueError(f"{path} contains multiple CSV files: {members}")
        member = Path(members[0])
        with archive.open(members[0], "r") as raw:
            with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as handle:
                return _parse_kline_reader(csv.DictReader(handle), member, symbol)


def load_kline_file(path: str | Path, symbol: Optional[str] = None) -> list[Candle]:
    """Load either a Binance Vision CSV or its monthly ZIP archive."""

    path = Path(path)
    if path.suffix.lower() == ".zip":
        return load_kline_zip(path, symbol)
    if path.suffix.lower() == ".csv":
        return load_kline_csv(path, symbol)
    raise ValueError(f"unsupported kline file type: {path}")


def load_funding_json(path: str | Path, symbol: Optional[str] = None) -> list[FundingRate]:
    path = Path(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    records = raw if isinstance(raw, list) else raw.get("data", raw.get("rows", []))
    if not isinstance(records, list):
        raise ValueError(f"unsupported funding JSON shape: {path}")
    result: list[FundingRate] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        resolved_symbol = symbol or str(record.get("symbol") or _infer_symbol(path))
        time_value = record.get("fundingTime", record.get("funding_time", record.get("timestamp")))
        rate_value = record.get("fundingRate", record.get("funding_rate", record.get("rate")))
        if time_value is None or rate_value is None:
            continue
        result.append(
            FundingRate(
                symbol=resolved_symbol,
                funding_time_ms=int(time_value),
                rate=float(rate_value),
            )
        )
    return sorted(result, key=lambda item: item.funding_time_ms)


def load_funding_csv(path: str | Path, symbol: Optional[str] = None) -> list[FundingRate]:
    """Load Binance REST or Vision funding-rate CSV output."""

    path = Path(path)
    resolved_symbol = symbol or _infer_symbol(path)
    result: list[FundingRate] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or [])
        time_key = next(
            (key for key in ("fundingTime", "funding_time", "timestamp") if key in fields),
            None,
        )
        rate_key = next(
            (key for key in ("fundingRate", "funding_rate", "rate") if key in fields),
            None,
        )
        if not time_key or not rate_key:
            raise ValueError(f"unsupported funding CSV shape: {path}")
        for row in reader:
            if not row.get(time_key) or not row.get(rate_key):
                continue
            result.append(
                FundingRate(
                    symbol=str(row.get("symbol") or resolved_symbol),
                    funding_time_ms=int(float(row[time_key])),
                    rate=float(row[rate_key]),
                )
            )
    return sorted(result, key=lambda item: item.funding_time_ms)


def find_kline_files(root: str | Path, interval: str) -> list[Path]:
    root = Path(root)
    marker = f"-{interval}-"
    result: list[Path] = []
    for pattern in ("*.csv", "*.zip"):
        result.extend(
            path
            for path in root.rglob(pattern)
            if marker in path.name and path.is_file()
        )
    return sorted(set(result))


def has_kline_series(
    root: str | Path,
    symbol: str,
    interval: str = "5m",
    start_period: Optional[str] = None,
    end_period: Optional[str] = None,
) -> bool:
    """Return whether a symbol has at least one matching period file."""

    prefix = f"{symbol}-{interval}-"
    direct_root = Path(root) / symbol / interval
    paths = (
        sorted(
            set(direct_root.glob(f"{prefix}*.csv"))
            | set(direct_root.glob(f"{prefix}*.zip"))
        )
        if direct_root.is_dir()
        else find_kline_files(root, interval)
    )
    for path in paths:
        if not path.name.startswith(prefix):
            continue
        match = _PERIOD_PATTERN.search(path.name)
        if not match:
            continue
        period = match.group("period")
        if start_period and period < start_period:
            continue
        if end_period and period > end_period:
            continue
        return True
    return False


def load_kline_series(
    root: str | Path,
    symbol: str,
    interval: str = "5m",
    start_period: Optional[str] = None,
    end_period: Optional[str] = None,
) -> list[Candle]:
    """Load and merge monthly kline files for one symbol.

    ``start_period`` and ``end_period`` use the inclusive ``YYYY-MM`` form.
    """

    candidates: list[tuple[str, Path]] = []
    prefix = f"{symbol}-{interval}-"
    direct_root = Path(root) / symbol / interval
    if direct_root.is_dir():
        paths = sorted(
            set(direct_root.glob(f"{prefix}*.csv"))
            | set(direct_root.glob(f"{prefix}*.zip"))
        )
    else:
        paths = find_kline_files(root, interval)
    for path in paths:
        if not path.name.startswith(prefix):
            continue
        match = _PERIOD_PATTERN.search(path.name)
        if not match:
            continue
        period = match.group("period")
        if start_period and period < start_period:
            continue
        if end_period and period > end_period:
            continue
        candidates.append((period, path))

    if not candidates:
        raise FileNotFoundError(
            f"no {interval} kline files found for {symbol} under {root}"
        )

    series = [load_kline_file(path, symbol) for _, path in sorted(candidates)]
    return merge_candles(*series)


def validate_candles(
    candles: Iterable[Candle],
    expected_interval_minutes: Optional[int] = None,
) -> CandleQuality:
    """Return basic quality facts without fabricating missing candles."""

    items = list(candles)
    symbol = items[0].symbol if items else None
    seen: set[int] = set()
    duplicate_open_times = 0
    non_monotonic = 0
    invalid_ohlc = 0
    gap_count = 0
    max_gap_ms = 0
    previous_time: Optional[int] = None
    expected_interval_ms = (
        expected_interval_minutes * 60_000
        if expected_interval_minutes
        else None
    )

    for item in items:
        if item.open_time_ms in seen:
            duplicate_open_times += 1
        seen.add(item.open_time_ms)
        if item.high < max(item.open, item.close) or item.low > min(item.open, item.close):
            invalid_ohlc += 1
        if item.low > item.high:
            invalid_ohlc += 1
        if previous_time is not None:
            delta = item.open_time_ms - previous_time
            if delta <= 0:
                non_monotonic += 1
            elif expected_interval_ms and delta > expected_interval_ms:
                gap_count += 1
                max_gap_ms = max(max_gap_ms, delta)
        previous_time = item.open_time_ms

    return CandleQuality(
        symbol=symbol,
        count=len(items),
        first_open_time_ms=items[0].open_time_ms if items else None,
        last_open_time_ms=items[-1].open_time_ms if items else None,
        duplicate_open_times=duplicate_open_times,
        non_monotonic=non_monotonic,
        invalid_ohlc=invalid_ohlc,
        gap_count=gap_count,
        max_gap_ms=max_gap_ms,
    )


def audit_data_root(root: str | Path, sample_limit: int = 20) -> DataAudit:
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(root)

    audit = DataAudit(root=str(root))
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        audit.file_count += 1
        extension = path.suffix.lower() or "[none]"
        audit.bytes_by_extension[extension] = audit.bytes_by_extension.get(extension, 0) + path.stat().st_size
        if path.suffix.lower() in {".csv", ".zip"}:
            match = _INTERVAL_PATTERN.search(path.name)
            if match:
                interval = match.group("interval")
                audit.interval_file_counts[interval] = audit.interval_file_counts.get(interval, 0) + 1
        if len(audit.sample_paths) < sample_limit:
            audit.sample_paths.append(str(path))
    return audit


def merge_candles(*series: Iterable[Candle]) -> list[Candle]:
    """Merge candle series while rejecting duplicate open timestamps."""

    merged: dict[tuple[str, int], Candle] = {}
    for candles in series:
        for candle in candles:
            key = (candle.symbol, candle.open_time_ms)
            if key in merged:
                raise ValueError(f"duplicate candle: {key}")
            merged[key] = candle
    return sorted(merged.values(), key=lambda item: (item.symbol, item.open_time_ms))
