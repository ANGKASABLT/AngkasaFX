from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import os
from types import SimpleNamespace


class _CloudMT5Adapter:
    """
    Adapter Linux Cloud pengganti MetaTrader5:
    - BTCUSDm -> Binance Public REST API (gratis, tanpa API key)
    - XAUUSDm -> OANDA v20 Practice REST API (memakai env var OANDA_API_KEY & OANDA_ACCOUNT_ID)
    """
    TIMEFRAME_M1 = "M1"
    TIMEFRAME_M3 = "M3"
    TIMEFRAME_M5 = "M5"
    TIMEFRAME_M15 = "M15"
    TIMEFRAME_M30 = "M30"
    TIMEFRAME_H1 = "H1"
    TIMEFRAME_H4 = "H4"
    TIMEFRAME_D1 = "D1"

    _BINANCE_INTERVAL = {
        "M1": "1m", "M3": "3m", "M5": "5m", "M15": "15m",
        "M30": "30m", "H1": "1h", "H4": "4h", "D1": "1d",
    }
    _OANDA_GRAN = {
        "M1": "M1", "M3": "M5", "M5": "M5", "M15": "M15",
        "M30": "M30", "H1": "H1", "H4": "H4", "D1": "D1",
    }

    def __init__(self):
        self._last_error = ""
        self._cache = {}
        self._ttl_candles = 10  # detik cache ringan agar hemat kuota API
        self._ttl_tick = 4

    def initialize(self) -> bool:
        return True

    def last_error(self) -> str:
        return self._last_error or "OK"

    def symbol_select(self, symbol: str, enable: bool = True) -> bool:
        return symbol in {"BTCUSDm", "XAUUSDm"}

    def symbol_info(self, symbol: str):
        return SimpleNamespace(point=0.01, digits=2)

    def _http_json(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 10):
        hdrs = {"User-Agent": "AngkasaFX-Cloud/1.0"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _oanda_cfg(self):
        key = os.getenv("OANDA_API_KEY", "").strip()
        acc = os.getenv("OANDA_ACCOUNT_ID", "").strip()
        base = os.getenv("OANDA_BASE_URL", "https://api-fxpractice.oanda.com").strip().rstrip("/")
        return key, acc, base

    def _fetch_binance_candles(self, tf_key: str, count: int):
        interval = self._BINANCE_INTERVAL.get(tf_key, "15m")
        lim = max(1, min(1000, int(count)))
        url = f"https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval={interval}&limit={lim}"
        data = self._http_json(url)
        rows = []
        for k in data:
            rows.append({
                "time": int(k[0] // 1000),
                "open": float(k[1]),
                "high": float(k[2]),
                "low": float(k[3]),
                "close": float(k[4]),
                "tick_volume": float(k[5]),
            })
        return rows

    def _fetch_oanda_candles(self, tf_key: str, count: int):
        key, _, base = self._oanda_cfg()
        if not key:
            self._last_error = "OANDA_API_KEY belum diisi di environment hosting."
            return None
        gran = self._OANDA_GRAN.get(tf_key, "M15")
        lim = max(1, min(500, int(count)))
        url = f"{base}/v3/instruments/XAU_USD/candles?price=M&granularity={gran}&count={lim}"
        data = self._http_json(url, headers={"Authorization": f"Bearer {key}"})
        rows = []
        for c in data.get("candles", []):
            mid = c.get("mid") or {}
            if not mid:
                continue
            dt = datetime.fromisoformat(str(c["time"]).replace("Z", "+00:00"))
            rows.append({
                "time": int(dt.timestamp()),
                "open": float(mid["o"]),
                "high": float(mid["h"]),
                "low": float(mid["l"]),
                "close": float(mid["c"]),
                "tick_volume": float(c.get("volume", 0)),
            })
        return rows

    def copy_rates_from_pos(self, symbol: str, timeframe: str, start_pos: int, count: int):
        ck = ("c", symbol, timeframe, min(count, 600))
        now = time.time()
        cached = self._cache.get(ck)
        if cached and (now - cached[0]) < self._ttl_candles:
            return cached[1]
        try:
            if symbol == "BTCUSDm":
                rows = self._fetch_binance_candles(timeframe, count)
            elif symbol == "XAUUSDm":
                rows = self._fetch_oanda_candles(timeframe, count)
            else:
                self._last_error = f"Simbol {symbol} tidak didukung di mode cloud."
                return None
            if rows is None:
                return None
            self._cache[ck] = (now, rows)
            return rows
        except Exception as exc:
            self._last_error = f"Gagal memuat candle {symbol}: {exc}"
            return cached[1] if cached else None

    def symbol_info_tick(self, symbol: str):
        ck = ("t", symbol)
        now = time.time()
        cached = self._cache.get(ck)
        if cached and (now - cached[0]) < self._ttl_tick:
            return cached[1]
        try:
            if symbol == "BTCUSDm":
                d = self._http_json("https://api.binance.com/api/v3/ticker/bookTicker?symbol=BTCUSDT")
                tick = SimpleNamespace(bid=float(d["bidPrice"]), ask=float(d["askPrice"]), time=int(now))
                self._cache[ck] = (now, tick)
                return tick
            if symbol == "XAUUSDm":
                key, acc, base = self._oanda_cfg()
                if not key or not acc:
                    self._last_error = "OANDA_API_KEY / OANDA_ACCOUNT_ID belum diisi."
                    return None
                url = f"{base}/v3/accounts/{acc}/pricing?instruments=XAU_USD"
                d = self._http_json(url, headers={"Authorization": f"Bearer {key}"})
                prices = d.get("prices") or []
                if not prices:
                    return None
                p0 = prices[0]
                bid = float(p0["bids"][0]["price"])
                ask = float(p0["asks"][0]["price"])
                tick = SimpleNamespace(bid=bid, ask=ask, time=int(now))
                self._cache[ck] = (now, tick)
                return tick
        except Exception as exc:
            self._last_error = f"Gagal memuat harga {symbol}: {exc}"
            return cached[1] if cached else None
        return None


mt5 = _CloudMT5Adapter()

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

DEFAULT_SYMBOL = "BTCUSDm"
SUPPORTED_SYMBOLS: Dict[str, Dict[str, str]] = {
    "XAUUSDm": {"label": "XAUUSDm", "desc": "Gold vs US Dollar (Exness MT5)"},
    "BTCUSDm": {"label": "BTCUSDm", "desc": "Bitcoin vs US Dollar (Exness MT5 • 24/7)"},
}
BARS = 600

TIMEFRAME_CONFIG: Dict[str, Dict[str, Any]] = {
    "M1": {"tf": mt5.TIMEFRAME_M1, "seconds": 60, "label": "M1", "hold": "1 – 10 menit", "lookback": 60},
    "M3": {"tf": mt5.TIMEFRAME_M3, "seconds": 180, "label": "M3", "hold": "5 – 30 menit", "lookback": 40},
    "M5": {"tf": mt5.TIMEFRAME_M5, "seconds": 300, "label": "M5", "hold": "10 – 60 menit", "lookback": 36},
    "M15": {"tf": mt5.TIMEFRAME_M15, "seconds": 900, "label": "M15", "hold": "15 menit – 3 jam", "lookback": 96},
    "M30": {"tf": mt5.TIMEFRAME_M30, "seconds": 1800, "label": "M30", "hold": "1 – 6 jam", "lookback": 48},
    "H1": {"tf": mt5.TIMEFRAME_H1, "seconds": 3600, "label": "H1", "hold": "2 – 12 jam", "lookback": 24},
    "H4": {"tf": mt5.TIMEFRAME_H4, "seconds": 14400, "label": "H4", "hold": "1 – 5 hari", "lookback": 6},
    "D1": {"tf": mt5.TIMEFRAME_D1, "seconds": 86400, "label": "D1", "hold": "3 – 14 hari", "lookback": 5},
}

HTF_MAP = {
    "M1": "M15",
    "M3": "M15",
    "M5": "M30",
    "M15": "H1",
    "M30": "H4",
    "H1": "H4",
    "H4": "D1",
    "D1": "D1",
}

MULTI_HTF_MAP: Dict[str, List[str]] = {
    "M1": ["M15", "M30", "H1"],
    "M3": ["M15", "M30", "H1"],
    "M5": ["M15", "M30", "H1", "H4"],
    "M15": ["M30", "H1", "H4"],
    "M30": ["H1", "H4", "D1"],
    "H1": ["H4", "D1"],
    "H4": ["D1"],
    "D1": [],
}


def _fmt_candle_wib(ts_sec: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts_sec), tz=timezone.utc).astimezone(WIB).strftime("%d %b, %H:%M WIB")
    except Exception:
        return "—"


STYLE_TO_TF = {
    "scalping": "M15",
    "day_trade": "H1",
    "swing": "H4",
}

app = FastAPI(title="AngkasaFX Cloud — Zona Entry, Signal Instan & News (OANDA + Binance)")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent
NEWS_HISTORY_FILE = BASE_DIR / "news_history.json"
WIB = timezone(timedelta(hours=7))
NEWS_CACHE_TTL_SECONDS = 900  # 15 menit
_NEWS_LOCK = threading.Lock()
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AngkasaFX/1.0"

CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
RSS_FEEDS = [
    {"topic": "BTC", "source": "Cointelegraph", "url": "https://cointelegraph.com/rss"},
    {"topic": "BTC", "source": "CoinDesk", "url": "https://www.coindesk.com/arc/outboundfeeds/rss/"},
    {"topic": "XAU", "source": "FXStreet", "url": "https://www.fxstreet.com/rss/news"},
    {"topic": "XAU", "source": "DailyFX", "url": "https://www.dailyfx.com/feeds/market-news"},
]

# Jadwal resmi BLS & Federal Reserve (ET dikonversi ke WIB / UTC+7 saat musim dingin EST = UTC-5)
OFFICIAL_MAJOR_SCHEDULE: List[Dict[str, str]] = [
    {
        "title": "JOLTS Job Openings (Nov 2026)",
        "impact": "Medium",
        "utc_iso": "2027-01-05T15:00:00+00:00",
        "source": "BLS.gov",
        "note": "Jumlah lowongan kerja AS — indikator pendahulu sebelum NFP.",
    },
    {
        "title": "Non-Farm Payrolls / NFP (Dec 2026)",
        "impact": "High",
        "utc_iso": "2027-01-08T13:30:00+00:00",
        "source": "BLS.gov",
        "note": "Rilis di Jumat ke-2 karena libur Tahun Baru 1 Jan 2027.",
    },
    {
        "title": "Consumer Price Index / CPI (Dec 2026)",
        "impact": "High",
        "utc_iso": "2027-01-13T13:30:00+00:00",
        "source": "BLS.gov",
        "note": "Data inflasi konsumen AS — penggerak kuat XAUUSDm & BTCUSDm.",
    },
    {
        "title": "Producer Price Index / PPI (Dec 2026)",
        "impact": "Medium",
        "utc_iso": "2027-01-14T13:30:00+00:00",
        "source": "BLS.gov",
        "note": "Inflasi produsen AS — petunjuk tren tekanan inflasi ke depan.",
    },
    {
        "title": "FOMC Rate Decision (Jan 2027)",
        "impact": "High",
        "utc_iso": "2027-01-27T19:00:00+00:00",
        "source": "FederalReserve.gov",
        "note": "Keputusan suku bunga The Fed (rapat 26–27 Jan; rilis dini hari WIB 28 Jan).",
    },
    {
        "title": "Non-Farm Payrolls / NFP (Jan 2027)",
        "impact": "High",
        "utc_iso": "2027-02-05T13:30:00+00:00",
        "source": "BLS.gov",
        "note": "Laporan ketenagakerjaan AS periode Januari 2027.",
    },
    {
        "title": "Consumer Price Index / CPI (Jan 2027)",
        "impact": "High",
        "utc_iso": "2027-02-11T13:30:00+00:00",
        "source": "BLS.gov",
        "note": "Data inflasi konsumen AS periode Januari 2027.",
    },
]

NEGATIVE_FOR_USD_KEYWORDS = [
    "unemployment rate",
    "jobless claims",
    "continuing claims",
    "challenger job cuts",
    "unemployment claims",
]

POSITIVE_FOR_USD_KEYWORDS = [
    "cpi",
    "ppi",
    "pce",
    "non-farm",
    "nonfarm",
    "nfp",
    "adp",
    "gdp",
    "retail sales",
    "ism",
    "pmi",
    "jolts",
    "federal funds rate",
    "interest rate",
    "average hourly earnings",
    "consumer confidence",
    "fomc",
    "durable goods",
]

BULLISH_HEADLINE_WORDS = [
    "rate cut", "dovish", "weak dollar", "dollar weakens", "dollar falls",
    "safe haven", "safe-haven", "etf inflow", "inflows", "breakout", "rally",
    "rallies", "surge", "surges", "bullish", "record high", "all-time high",
    "soars", "jumps", "rebound", "buying", "accumulation", "gains",
]

BEARISH_HEADLINE_WORDS = [
    "rate hike", "hawkish", "strong dollar", "dollar rises", "dollar surges",
    "tariff shock", "outflow", "outflows", "sell-off", "selloff", "plunge",
    "plunges", "bearish", "crash", "drops", "falls", "slumps", "pressure",
    "liquidations", "inflation jumps", "hotter inflation", "tumbles",
]


def resolve_tf_key(tf: Optional[str] = None, style: Optional[str] = None) -> str:
    if tf and tf.upper() in TIMEFRAME_CONFIG:
        return tf.upper()
    if style and style in STYLE_TO_TF:
        return STYLE_TO_TF[style]
    return "H1"


def get_symbol_point(symbol: str) -> float:
    info = mt5.symbol_info(symbol)
    if info is not None and getattr(info, "point", 0) and info.point > 0:
        return float(info.point)
    return 0.01


def ensure_mt5_connected(symbol: str) -> None:
    if not mt5.initialize():
        raise HTTPException(
            status_code=503,
            detail=f"MT5 gagal terhubung: {mt5.last_error()}. Pastikan aplikasi MT5 terbuka dan sudah login.",
        )
    if not mt5.symbol_select(symbol, True):
        raise HTTPException(
            status_code=404,
            detail=f"Simbol '{symbol}' tidak ditemukan di MT5. Cek Market Watch (aktifkan 'Tampilkan Semua' jika perlu).",
        )


def calc_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


def calc_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift(1)).abs()
    low_close = (df["low"] - df["close"].shift(1)).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


# ---------------------------------------------------------------------------
# NEWS STORAGE, FETCHING & ANALYSIS (tanpa API key, cache lokal 15 menit)
# ---------------------------------------------------------------------------

def _load_news_store() -> Dict[str, Any]:
    if NEWS_HISTORY_FILE.exists():
        try:
            data = json.loads(NEWS_HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("calendar_events", [])
                data.setdefault("headlines", [])
                data.setdefault("indicator_archive", {})
                data.setdefault("last_calendar_fetch", 0)
                data.setdefault("last_headlines_fetch", 0)
                return data
        except Exception:
            pass
    return {
        "calendar_events": [],
        "headlines": [],
        "indicator_archive": {},
        "last_calendar_fetch": 0,
        "last_headlines_fetch": 0,
    }


def _save_news_store(store: Dict[str, Any]) -> None:
    try:
        NEWS_HISTORY_FILE.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _http_get_text(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _parse_numeric_value(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if not s or s in {"-", "—", "N/A"}:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    val = float(m.group(0))
    suffix = s[m.end():].strip().upper()
    if suffix.startswith("B"):
        val *= 1_000_000_000
    elif suffix.startswith("M"):
        val *= 1_000_000
    elif suffix.startswith("K"):
        val *= 1_000
    return val


def _classify_impact_type(title: str) -> str:
    low = (title or "").lower()
    for kw in NEGATIVE_FOR_USD_KEYWORDS:
        if kw in low:
            return "negative_for_usd"
    for kw in POSITIVE_FOR_USD_KEYWORDS:
        if kw in low:
            return "positive_for_usd"
    return "neutral"


def _compute_event_bias(title: str, forecast: str, previous: str, actual: str = "") -> Dict[str, Any]:
    """
    Menghitung bias dampak untuk XAUUSDm (dan konteks USD):
    - positive_for_usd (CPI, NFP, GDP, PPI, Suku Bunga, dll.): angka naik -> USD kuat -> Bearish XAUUSDm
    - negative_for_usd (Unemployment Rate, Jobless Claims): angka naik -> USD lemah -> Bullish XAUUSDm
    """
    impact_type = _classify_impact_type(title)
    f_val = _parse_numeric_value(forecast)
    p_val = _parse_numeric_value(previous)
    a_val = _parse_numeric_value(actual)

    result = {
        "impact_type": impact_type,
        "bias_stage": "none",
        "xau_bias": "NETRAL",
        "label": "Menunggu Data",
        "reason": "Aturan dampak otomatis belum tersedia atau angka pembanding belum lengkap.",
        "score_for_usd": 0,
    }

    if impact_type == "neutral":
        result["label"] = "Netral / Konteks"
        result["reason"] = "Berita ini tidak termasuk daftar rumus otomatis penguat/pelemah USD langsung."
        return result

    sign = 1 if impact_type == "positive_for_usd" else -1

    # 1) Setelah rilis: bandingkan Actual vs Forecast (paling menentukan)
    if a_val is not None and f_val is not None:
        diff = a_val - f_val
        result["bias_stage"] = "post"
        if abs(diff) < 1e-9:
            result["xau_bias"] = "NETRAL"
            result["label"] = "Sesuai Perkiraan"
            result["score_for_usd"] = 0
            result["reason"] = f"Actual ({actual}) sama dengan Forecast ({forecast}), dampak cenderung terbatas / dua arah."
            return result

        usd_strength = 1 if diff * sign > 0 else -1
        result["score_for_usd"] = usd_strength
        if usd_strength > 0:
            result["xau_bias"] = "BEARISH"
            result["label"] = "Bearish Kuat (XAU)"
            result["reason"] = (
                f"Actual ({actual}) melampaui ekspektasi ({forecast}) yang menguatkan USD "
                f"→ tekanan turun (Bearish) untuk XAUUSDm & sering menekan BTCUSDm."
            )
        else:
            result["xau_bias"] = "BULLISH"
            result["label"] = "Bullish Kuat (XAU)"
            result["reason"] = (
                f"Actual ({actual}) lebih lemah dari ekspektasi ({forecast}) bagi USD "
                f"→ dorongan naik (Bullish) untuk XAUUSDm."
            )
        return result

    # 2) Sebelum rilis: bandingkan Forecast vs Previous
    if f_val is not None and p_val is not None:
        diff = f_val - p_val
        result["bias_stage"] = "pre"
        if abs(diff) < 1e-9:
            result["xau_bias"] = "NETRAL"
            result["label"] = "Bias Awal: Netral"
            result["score_for_usd"] = 0
            result["reason"] = f"Forecast ({forecast}) sama dengan bulan lalu ({previous})."
            return result

        usd_strength = 1 if diff * sign > 0 else -1
        result["score_for_usd"] = usd_strength
        if usd_strength > 0:
            result["xau_bias"] = "BEARISH"
            result["label"] = "Bias Awal: Bearish (XAU)"
            result["reason"] = (
                f"Perkiraan ({forecast}) dibanding sebelumnya ({previous}) cenderung menguatkan USD "
                f"→ bias awal Bearish untuk XAUUSDm."
            )
        else:
            result["xau_bias"] = "BULLISH"
            result["label"] = "Bias Awal: Bullish (XAU)"
            result["reason"] = (
                f"Perkiraan ({forecast}) dibanding sebelumnya ({previous}) cenderung melemahkan USD "
                f"→ bias awal Bullish untuk XAUUSDm."
            )
        return result

    return result


def _normalize_impact(raw: str) -> str:
    low = (raw or "").strip().lower()
    if low == "high":
        return "High"
    if low == "medium":
        return "Medium"
    if low == "holiday":
        return "Holiday"
    return "Low"


def _parse_ff_date_to_utc(date_str: str) -> Optional[datetime]:
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _archive_nfp_related_indicators(store: Dict[str, Any], events: List[Dict[str, Any]]) -> None:
    archive: Dict[str, Dict[str, Any]] = store.setdefault("indicator_archive", {})

    def match_group(title: str) -> Optional[str]:
        low = title.lower()
        if "adp non-farm" in low or "adp employment" in low:
            return "adp"
        if "unemployment claims" in low or "initial jobless claims" in low:
            return "claims"
        if "jolts job openings" in low:
            return "jolts"
        if "ism services pmi" in low:
            return "ism_services"
        if "non-farm employment change" in low or "nonfarm payroll" in low:
            return "nfp"
        if "unemployment rate" in low:
            return "unemployment_rate"
        return None

    for ev in events:
        if ev.get("currency") != "USD":
            continue
        group = match_group(ev.get("title", ""))
        if not group:
            continue
        key = f"{group}_{ev.get('date_wib', '')[:10]}"
        archive[key] = {
            "group": group,
            "title": ev.get("title", ""),
            "timestamp_utc": ev.get("timestamp_utc", 0),
            "wib_label": ev.get("wib_label", ""),
            "previous": ev.get("previous", ""),
            "forecast": ev.get("forecast", ""),
            "actual": ev.get("actual", ""),
            "bias": ev.get("bias", {}),
        }

    # Batasi ukuran arsip agar tetap ringan
    if len(archive) > 120:
        sorted_keys = sorted(archive.keys(), key=lambda k: archive[k].get("timestamp_utc", 0), reverse=True)
        store["indicator_archive"] = {k: archive[k] for k in sorted_keys[:120]}


def _fetch_calendar_events(store: Dict[str, Any], force: bool = False) -> Tuple[List[Dict[str, Any]], str]:
    now_ts = int(time.time())
    if not force and store.get("calendar_events") and (now_ts - store.get("last_calendar_fetch", 0) < NEWS_CACHE_TTL_SECONDS):
        return store["calendar_events"], "cache"

    try:
        raw_text = _http_get_text(CALENDAR_URL, timeout=10)
        payload = json.loads(raw_text)
        if not isinstance(payload, list):
            raise ValueError("Format kalender tidak dikenali.")

        parsed: List[Dict[str, Any]] = []
        for item in payload:
            country = str(item.get("country", "")).upper()
            if country != "USD":
                continue
            title = str(item.get("title", "")).strip()
            if not title:
                continue
            dt_utc = _parse_ff_date_to_utc(str(item.get("date", "")))
            if not dt_utc:
                continue
            dt_wib = dt_utc.astimezone(WIB)
            forecast = str(item.get("forecast") or "").strip()
            previous = str(item.get("previous") or "").strip()
            actual = str(item.get("actual") or "").strip()
            bias = _compute_event_bias(title, forecast, previous, actual)

            parsed.append({
                "id": f"{country}_{int(dt_utc.timestamp())}_{re.sub(r'[^a-z0-9]+', '_', title.lower())[:28]}",
                "currency": country,
                "title": title,
                "impact": _normalize_impact(str(item.get("impact", "Low"))),
                "timestamp_utc": int(dt_utc.timestamp()),
                "date_wib": dt_wib.strftime("%Y-%m-%d"),
                "wib_label": dt_wib.strftime("%a, %d %b • %H:%M WIB"),
                "previous": previous,
                "forecast": forecast,
                "actual": actual,
                "bias": bias,
            })

        parsed.sort(key=lambda x: x["timestamp_utc"])
        store["calendar_events"] = parsed
        store["last_calendar_fetch"] = now_ts
        _archive_nfp_related_indicators(store, parsed)
        _save_news_store(store)
        return parsed, "live"
    except Exception as exc:
        if store.get("calendar_events"):
            return store["calendar_events"], f"fallback_cache ({exc})"
        return [], f"error ({exc})"


def _score_headline_sentiment(title: str) -> str:
    low = (title or "").lower()
    pos = sum(1 for w in BULLISH_HEADLINE_WORDS if w in low)
    neg = sum(1 for w in BEARISH_HEADLINE_WORDS if w in low)
    if pos > neg:
        return "BULLISH"
    if neg > pos:
        return "BEARISH"
    return "NETRAL"


def _fetch_headlines(store: Dict[str, Any], force: bool = False) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
    now_ts = int(time.time())
    if not force and store.get("headlines") and (now_ts - store.get("last_headlines_fetch", 0) < NEWS_CACHE_TTL_SECONDS):
        items = store["headlines"]
        return items, _summarize_headlines(items), "cache"

    collected: List[Dict[str, Any]] = []
    seen_titles = set()
    ok_count = 0

    for feed in RSS_FEEDS:
        try:
            xml_text = _http_get_text(feed["url"], timeout=8)
            root = ET.fromstring(xml_text)
            ok_count += 1
            for node in root.findall(".//item")[:8]:
                title = (node.findtext("title") or "").strip()
                link = (node.findtext("link") or "").strip()
                pub = (node.findtext("pubDate") or "").strip()
                if not title or title.lower() in seen_titles:
                    continue
                seen_titles.add(title.lower())
                sentiment = _score_headline_sentiment(title)
                collected.append({
                    "topic": feed["topic"],
                    "source": feed["source"],
                    "title": title,
                    "link": link,
                    "published": pub,
                    "sentiment": sentiment,
                })
        except Exception:
            continue

    if collected:
        collected = collected[:24]
        store["headlines"] = collected
        store["last_headlines_fetch"] = now_ts
        _save_news_store(store)
        return collected, _summarize_headlines(collected), f"live ({ok_count}/{len(RSS_FEEDS)} feed)"

    cached = store.get("headlines", [])
    return cached, _summarize_headlines(cached), "fallback_cache" if cached else "unavailable"


def _summarize_headlines(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not items:
        return {"total": 0, "bullish": 0, "bearish": 0, "neutral": 0, "pct_bullish": 0, "label": "Belum ada data"}
    bull = sum(1 for i in items if i.get("sentiment") == "BULLISH")
    bear = sum(1 for i in items if i.get("sentiment") == "BEARISH")
    neut = len(items) - bull - bear
    pct_bull = int(round((bull / len(items)) * 100))
    if bull > bear + 1:
        label = "Condong Bullish"
    elif bear > bull + 1:
        label = "Condong Bearish"
    else:
        label = "Netral / Campuran"
    return {
        "total": len(items),
        "bullish": bull,
        "bearish": bear,
        "neutral": neut,
        "pct_bullish": pct_bull,
        "label": label,
    }


def _build_nfp_summary(store: Dict[str, Any], events: List[Dict[str, Any]]) -> Dict[str, Any]:
    archive = store.get("indicator_archive", {})
    now_ts = int(time.time())

    # Cari jadwal NFP berikutnya di kalender saat ini
    upcoming_nfp = None
    for ev in events:
        low = ev.get("title", "").lower()
        if ("non-farm employment change" in low or "nonfarm payroll" in low) and ev["timestamp_utc"] >= now_ts - 3600:
            upcoming_nfp = ev
            break

    groups_meta = [
        ("adp", "ADP Employment Change", "data pekerjaan sektor swasta (ADP)"),
        ("claims", "Initial Jobless Claims", "klaim pengangguran mingguan"),
        ("jolts", "JOLTS Job Openings", "lowongan kerja terbuka (JOLTS)"),
        ("ism_services", "ISM Services PMI", "indeks sektor jasa (ISM Services)"),
        ("unemployment_rate", "Unemployment Rate", "tingkat pengangguran AS"),
        ("nfp", "NFP Sebelumnya", "rilis NFP sebelumnya"),
    ]

    indicators: List[Dict[str, Any]] = []
    reasons_weaker_usd: List[str] = []
    reasons_stronger_usd: List[str] = []
    total_usd_score = 0
    scored_count = 0

    for g_key, g_label, g_phrase in groups_meta:
        matches = [v for v in archive.values() if v.get("group") == g_key]
        matches.sort(key=lambda x: x.get("timestamp_utc", 0), reverse=True)
        latest = matches[0] if matches else None

        if not latest:
            indicators.append({
                "group": g_key,
                "label": g_label,
                "status": "waiting",
                "wib_label": "—",
                "actual": "—",
                "forecast": "—",
                "previous": "—",
                "score_for_usd": 0,
                "note": "Menunggu data rilis otomatis dari feed kalender.",
            })
            continue

        bias = latest.get("bias") or _compute_event_bias(
            latest.get("title", g_label),
            latest.get("forecast", ""),
            latest.get("previous", ""),
            latest.get("actual", ""),
        )
        usd_score = int(bias.get("score_for_usd", 0))
        has_actual = bool(latest.get("actual"))

        # Khusus NFP sebelumnya: jangan dipakai jadi skor utama kalau itu jadwal NFP yang belum rilis
        if g_key == "nfp" and not has_actual:
            indicators.append({
                "group": g_key,
                "label": g_label,
                "status": "waiting",
                "wib_label": latest.get("wib_label", "—"),
                "actual": "—",
                "forecast": latest.get("forecast") or "—",
                "previous": latest.get("previous") or "—",
                "score_for_usd": 0,
                "note": "Menunggu rilis NFP.",
            })
            continue

        if usd_score != 0:
            total_usd_score += usd_score
            scored_count += 1
            if usd_score < 0:
                val_txt = latest.get("actual") or latest.get("forecast") or ""
                reasons_weaker_usd.append(f"{g_phrase} menunjukkan pelemahan ({val_txt})")
            else:
                val_txt = latest.get("actual") or latest.get("forecast") or ""
                reasons_stronger_usd.append(f"{g_phrase} masih kuat ({val_txt})")

        indicators.append({
            "group": g_key,
            "label": g_label,
            "status": "released" if has_actual else "forecast",
            "wib_label": latest.get("wib_label", "—"),
            "actual": latest.get("actual") or "—",
            "forecast": latest.get("forecast") or "—",
            "previous": latest.get("previous") or "—",
            "score_for_usd": usd_score,
            "note": bias.get("reason", ""),
        })

    if total_usd_score < 0:
        bias_label = "BULLISH (XAUUSDm)"
        tone = "BUY"
        narrative = (
            f"Dikarenakan sejak siklus sebelumnya hingga hari ini sebelum rilis: "
            f"{', '.join(reasons_weaker_usd)}, maka pasar tenaga kerja AS menunjukkan tanda mendingin. "
            f"Kondisi ini cenderung melemahkan USD dan memberi dorongan naik (Bullish) pada XAUUSDm."
        )
    elif total_usd_score > 0:
        bias_label = "BEARISH (XAUUSDm)"
        tone = "SELL"
        narrative = (
            f"Dikarenakan sejak siklus sebelumnya hingga hari ini sebelum rilis: "
            f"{', '.join(reasons_stronger_usd)}, maka pasar tenaga kerja AS masih terlihat solid. "
            f"Kondisi ini cenderung menguatkan USD dan memberi tekanan turun (Bearish) pada XAUUSDm."
        )
    else:
        bias_label = "NETRAL / CAMPURAN"
        tone = "WAIT"
        if scored_count == 0:
            narrative = (
                "Sistem sudah aktif memantau dan menyimpan data ADP, Jobless Claims, JOLTS, dan ISM secara otomatis. "
                "Begitu rilis terbaru masuk dari feed kalender, ringkasan narasi pra-NFP akan terisi otomatis di sini."
            )
        else:
            narrative = (
                "Indikator tenaga kerja AS sejak siklus lalu masih terbagi dua arah (sinyal menguat dan melemah seimbang). "
                "Sebaiknya tunggu angka Actual rilis dan konfirmasi candle MT5 5–15 menit setelahnya."
            )

    return {
        "upcoming_nfp": upcoming_nfp,
        "bias_label": bias_label,
        "tone": tone,
        "scored_count": scored_count,
        "total_usd_score": total_usd_score,
        "narrative": narrative,
        "indicators": indicators,
    }


def _find_banner_alert(events: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    now_ts = int(time.time())
    # Prioritas 1: Berita merah akan rilis dalam 30 menit ke depan
    for ev in events:
        if ev.get("impact") != "High":
            continue
        diff = ev["timestamp_utc"] - now_ts
        if 0 <= diff <= 1800:
            return {
                "kind": "upcoming",
                "title": ev["title"],
                "wib_label": ev["wib_label"],
                "timestamp_utc": ev["timestamp_utc"],
                "minutes_left": max(1, int(round(diff / 60))),
                "bias_label": ev.get("bias", {}).get("label", "Waspada Spike"),
                "message": "Tahan entry baru — risiko spread melebar & spike dua arah saat rilis.",
            }
    # Prioritas 2: Berita merah baru rilis dalam 15 menit terakhir
    for ev in reversed(events):
        if ev.get("impact") != "High":
            continue
        elapsed = now_ts - ev["timestamp_utc"]
        if 0 < elapsed <= 900:
            return {
                "kind": "recent",
                "title": ev["title"],
                "wib_label": ev["wib_label"],
                "timestamp_utc": ev["timestamp_utc"],
                "minutes_ago": max(1, int(round(elapsed / 60))),
                "xau_bias": ev.get("bias", {}).get("xau_bias", "NETRAL"),
                "bias_label": ev.get("bias", {}).get("label", "Cek Konfirmasi MT5"),
                "message": "Berita merah baru saja rilis — tunggu konfirmasi close candle M5/M15 di MT5.",
            }
    return None


def _get_upcoming_major_events() -> List[Dict[str, Any]]:
    now_ts = int(time.time())
    out: List[Dict[str, Any]] = []
    for item in OFFICIAL_MAJOR_SCHEDULE:
        dt_utc = _parse_ff_date_to_utc(item["utc_iso"])
        if not dt_utc:
            continue
        ts_utc = int(dt_utc.timestamp())
        if ts_utc < now_ts - 3600:
            continue
        dt_wib = dt_utc.astimezone(WIB)
        out.append({
            "title": item["title"],
            "impact": item["impact"],
            "timestamp_utc": ts_utc,
            "date_wib": dt_wib.strftime("%Y-%m-%d"),
            "wib_label": dt_wib.strftime("%a, %d %b %Y • %H:%M WIB"),
            "source": item["source"],
            "note": item["note"],
        })
    out.sort(key=lambda x: x["timestamp_utc"])
    return out


def _get_news_overview_internal(force: bool = False) -> Dict[str, Any]:
    with _NEWS_LOCK:
        store = _load_news_store()
        events, cal_status = _fetch_calendar_events(store, force=force)
        headlines, hl_summary, hl_status = _fetch_headlines(store, force=force)
        upcoming_major = _get_upcoming_major_events()
        nfp_summary = _build_nfp_summary(store, events)
        if not nfp_summary.get("upcoming_nfp"):
            for m in upcoming_major:
                if "nfp" in m["title"].lower():
                    nfp_summary["upcoming_nfp"] = {
                        "title": m["title"],
                        "wib_label": m["wib_label"],
                        "timestamp_utc": m["timestamp_utc"],
                    }
                    break
        banner = _find_banner_alert(events)
        return {
            "updated_wib": datetime.now(WIB).strftime("%d %b %Y, %H:%M WIB"),
            "calendar_status": cal_status,
            "headlines_status": hl_status,
            "banner": banner,
            "events": events,
            "upcoming_major": upcoming_major,
            "nfp_summary": nfp_summary,
            "headlines": headlines,
            "headlines_summary": hl_summary,
        }


# ---------------------------------------------------------------------------
# DETEKSI ZONA ENTRY TEKNIKAL
# ---------------------------------------------------------------------------

def _scan_raw_htf_zones(df: pd.DataFrame, current_price: float, atr: float, tf_label: str) -> List[Dict[str, Any]]:
    raw: List[Dict[str, Any]] = []
    n = len(df)
    times = df["time"].values
    opens = df["open"].values
    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    bodies = np.abs(closes - opens)
    min_impulse = max(atr * 1.3, current_price * 0.0004)
    zone_pad = max(atr * 0.18, current_price * 0.0002)

    # MSNR body A/V-shape fresh
    pivot_win = 3
    for i in range(max(pivot_win, n - 140), n - pivot_win):
        body_top = max(opens[i], closes[i])
        body_bot = min(opens[i], closes[i])
        if all(min(opens[j], closes[j]) >= body_bot for j in range(i - pivot_win, i + pivot_win + 1)):
            if body_bot < current_price and not bool(np.any(closes[i + pivot_win :] < body_bot - zone_pad)):
                raw.append({"type": "BUY", "method": "MSNR", "low": float(body_bot - zone_pad * 0.5), "high": float(body_bot + zone_pad * 0.5), "tf": tf_label, "time": int(times[i])})
        if all(max(opens[j], closes[j]) <= body_top for j in range(i - pivot_win, i + pivot_win + 1)):
            if body_top > current_price and not bool(np.any(closes[i + pivot_win :] > body_top + zone_pad)):
                raw.append({"type": "SELL", "method": "MSNR", "low": float(body_top - zone_pad * 0.5), "high": float(body_top + zone_pad * 0.5), "tf": tf_label, "time": int(times[i])})

    # OB / SND
    for i in range(max(3, n - 120), n - 2):
        if bodies[i] < min_impulse:
            continue
        if closes[i] > opens[i] and closes[i - 1] <= opens[i - 1]:
            zl, zh = float(lows[i - 1]), float(max(opens[i - 1], closes[i - 1]))
            if zh < current_price and not bool(np.any(closes[i + 1 :] < zl)):
                raw.append({"type": "BUY", "method": "SMC OB / SND", "low": zl, "high": max(zh, zl + zone_pad), "tf": tf_label, "time": int(times[i - 1])})
        elif closes[i] < opens[i] and closes[i - 1] >= opens[i - 1]:
            zl, zh = float(min(opens[i - 1], closes[i - 1])), float(highs[i - 1])
            if zl > current_price and not bool(np.any(closes[i + 1 :] > zh)):
                raw.append({"type": "SELL", "method": "SMC OB / SND", "low": min(zl, zh - zone_pad), "high": zh, "tf": tf_label, "time": int(times[i - 1])})

    return raw


def detect_entry_zones(
    df: pd.DataFrame,
    current_price: float,
    atr: float,
    structure_bias: str = "Bullish",
    point: float = 0.01,
    max_sl_points: int = 5000,
    source_tf: str = "M15",
    htf_tf: Optional[str] = None,
    htf_zones: Optional[List[Dict[str, Any]]] = None,
    spread: float = 0.2,
    news_safe: bool = True,
) -> Dict[str, Any]:
    zones: List[Dict[str, Any]] = []
    n = len(df)
    times = df["time"].values
    time_to_idx = {int(t): idx for idx, t in enumerate(times)}
    opens = df["open"].values
    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    bodies = np.abs(closes - opens)

    min_impulse = max(atr * 1.35, current_price * 0.0004)
    zone_pad = max(atr * 0.18, current_price * 0.0002)

    # 1) Fair Value Gap (ICT FVG)
    start_idx = max(2, n - 260)
    for i in range(start_idx, n - 1):
        if lows[i] > highs[i - 2] and (lows[i] - highs[i - 2]) >= atr * 0.2:
            z_low, z_high = float(highs[i - 2]), float(lows[i])
            if z_high < current_price:
                fresh = bool(np.all(lows[i + 1 :] > z_low))
                if fresh:
                    zones.append({
                        "type": "BUY",
                        "method": "ICT FVG",
                        "low": z_low,
                        "high": z_high,
                        "time": int(times[i - 1]),
                        "weight": 2,
                        "detail": (
                            f"ICT FVG ({source_tf}, {_fmt_candle_wib(times[i - 1])}): Celah harga naik cepat di "
                            f"{z_low:.2f} – {z_high:.2f} yang masih fresh (belum tertutup)."
                        ),
                    })
        elif highs[i] < lows[i - 2] and (lows[i - 2] - highs[i]) >= atr * 0.2:
            z_low, z_high = float(highs[i]), float(lows[i - 2])
            if z_low > current_price:
                fresh = bool(np.all(highs[i + 1 :] < z_high))
                if fresh:
                    zones.append({
                        "type": "SELL",
                        "method": "ICT FVG",
                        "low": z_low,
                        "high": z_high,
                        "time": int(times[i - 1]),
                        "weight": 2,
                        "detail": (
                            f"ICT FVG ({source_tf}, {_fmt_candle_wib(times[i - 1])}): Celah harga turun cepat di "
                            f"{z_low:.2f} – {z_high:.2f} yang masih fresh (belum terisi)."
                        ),
                    })

    # 2) Order Block / Supply & Demand (SMC OB / SND)
    for i in range(max(3, n - 300), n - 2):
        body_i = bodies[i]
        if body_i < min_impulse:
            continue

        if closes[i] > opens[i]:
            base_idx = i - 1
            if closes[base_idx] <= opens[base_idx]:
                z_low = float(lows[base_idx])
                z_high = float(max(opens[base_idx], closes[base_idx]))
                if z_high <= z_low:
                    z_high = z_low + zone_pad
                if z_high < current_price:
                    broken = bool(np.any(closes[i + 1 :] < z_low))
                    if not broken:
                        touches = int(np.sum(lows[i + 1 :] <= z_high))
                        status = "masih fresh (belum disentuh ulang)" if touches == 0 else f"sudah pernah disentuh {touches}x"
                        zones.append({
                            "type": "BUY",
                            "method": "SMC OB / SND",
                            "low": z_low,
                            "high": z_high,
                            "time": int(times[base_idx]),
                            "weight": 3 if touches == 0 else 2,
                            "detail": (
                                f"SMC OB / Demand ({source_tf}, {_fmt_candle_wib(times[base_idx])}): Area kumpul order beli sebelum lonjakan naik "
                                f"di {z_low:.2f} – {z_high:.2f}, {status}."
                            ),
                        })

        elif closes[i] < opens[i]:
            base_idx = i - 1
            if closes[base_idx] >= opens[base_idx]:
                z_low = float(min(opens[base_idx], closes[base_idx]))
                z_high = float(highs[base_idx])
                if z_high <= z_low:
                    z_low = z_high - zone_pad
                if z_low > current_price:
                    broken = bool(np.any(closes[i + 1 :] > z_high))
                    if not broken:
                        touches = int(np.sum(highs[i + 1 :] >= z_low))
                        status = "masih fresh (belum disentuh ulang)" if touches == 0 else f"sudah pernah disentuh {touches}x"
                        zones.append({
                            "type": "SELL",
                            "method": "SMC OB / SND",
                            "low": z_low,
                            "high": z_high,
                            "time": int(times[base_idx]),
                            "weight": 3 if touches == 0 else 2,
                            "detail": (
                                f"SMC OB / Supply ({source_tf}, {_fmt_candle_wib(times[base_idx])}): Area kumpul order jual sebelum jatuh tajam "
                                f"di {z_low:.2f} – {z_high:.2f}, {status}."
                            ),
                        })

    # 3) MSNR (Body Open/Close V-shape & A-shape)
    pivot_win = 3
    for i in range(max(pivot_win, n - 360), n - pivot_win):
        body_top = max(opens[i], closes[i])
        body_bot = min(opens[i], closes[i])

        if all(min(opens[j], closes[j]) >= body_bot for j in range(i - pivot_win, i + pivot_win + 1)):
            if body_bot < current_price:
                broken = bool(np.any(closes[i + pivot_win :] < body_bot - zone_pad))
                if not broken:
                    z_low = float(body_bot - zone_pad * 0.5)
                    z_high = float(body_bot + zone_pad * 0.5)
                    zones.append({
                        "type": "BUY",
                        "method": "MSNR",
                        "low": z_low,
                        "high": z_high,
                        "time": int(times[i]),
                        "weight": 2,
                        "detail": (
                            f"MSNR Support V-shape ({source_tf}, {_fmt_candle_wib(times[i])}): Titik balik body di {body_bot:.2f} "
                            f"yang masih fresh (belum ditembus)."
                        ),
                    })

        if all(max(opens[j], closes[j]) <= body_top for j in range(i - pivot_win, i + pivot_win + 1)):
            if body_top > current_price:
                broken = bool(np.any(closes[i + pivot_win :] > body_top + zone_pad))
                if not broken:
                    z_low = float(body_top - zone_pad * 0.5)
                    z_high = float(body_top + zone_pad * 0.5)
                    zones.append({
                        "type": "SELL",
                        "method": "MSNR",
                        "low": z_low,
                        "high": z_high,
                        "time": int(times[i]),
                        "weight": 2,
                        "detail": (
                            f"MSNR Resistance A-shape ({source_tf}, {_fmt_candle_wib(times[i])}): Titik balik body di {body_top:.2f} "
                            f"yang masih fresh (belum ditembus)."
                        ),
                    })

    merge_tol = max(atr * 0.65, current_price * 0.0008)

    def cluster_side(side: str) -> List[Dict[str, Any]]:
        side_zones = [z for z in zones if z["type"] == side]
        side_zones.sort(key=lambda z: (z["low"] + z["high"]) / 2)
        clusters: List[Dict[str, Any]] = []

        for z in side_zones:
            mid = (z["low"] + z["high"]) / 2
            merged = False
            for c in clusters:
                if abs(mid - c["mid"]) <= merge_tol:
                    c["low"] = min(c["low"], z["low"])
                    c["high"] = max(c["high"], z["high"])
                    c["mid"] = (c["low"] + c["high"]) / 2
                    c["score"] += z["weight"]
                    if z["method"] not in c["methods"]:
                        c["methods"].append(z["method"])
                    c["details"].append(z["detail"])
                    c["sub_zones"].append({
                        "method": z["method"],
                        "low": round(z["low"], 2),
                        "high": round(z["high"], 2),
                        "time": z["time"],
                        "source_tf": source_tf,
                        "origin_wib": _fmt_candle_wib(z["time"]),
                    })
                    merged = True
                    break
            if not merged:
                clusters.append({
                    "type": side,
                    "low": z["low"],
                    "high": z["high"],
                    "mid": mid,
                    "score": z["weight"],
                    "methods": [z["method"]],
                    "details": [z["detail"]],
                    "sub_zones": [{
                        "method": z["method"],
                        "low": round(z["low"], 2),
                        "high": round(z["high"], 2),
                        "time": z["time"],
                        "source_tf": source_tf,
                        "origin_wib": _fmt_candle_wib(z["time"]),
                    }],
                })

        max_sl_price = max(max_sl_points * point, point * 10)
        trend_aligned_side = "BUY" if structure_bias == "Bullish" else "SELL"

        results = []
        for c in clusters:
            dist = abs(current_price - c["mid"])
            is_aligned = (side == trend_aligned_side)
            align_bonus = 2.5 if is_aligned else -1.0

            # Multi-HTF Top-Down check: cek semua timeframe induk yang bertumpuk
            matched_htf_list: List[Dict[str, Any]] = []
            matched_htf_tfs: List[str] = []
            if htf_zones:
                for hz in htf_zones:
                    if hz["type"] != side or hz["tf"] == source_tf:
                        continue
                    overlaps = (c["low"] <= hz["high"] + merge_tol * 0.5) and (c["high"] >= hz["low"] - merge_tol * 0.5)
                    if overlaps and hz["tf"] not in matched_htf_tfs:
                        matched_htf_list.append(hz)
                        matched_htf_tfs.append(hz["tf"])
            matched_htf = matched_htf_list[0] if matched_htf_list else None
            htf_bonus = min(4.0, len(matched_htf_tfs) * 1.8)
            confluence_bonus = len(c["methods"]) * 2.0
            proximity_bonus = max(0, 2.5 - (dist / max(atr * 2.5, 1e-6)))

            # Entry dipasang lebih aman: untuk BUY agak dekat sisi atas zona, SELL agak dekat sisi bawah zona
            # atau titik tengah bila zona sempit
            entry_mid = c["mid"]
            # Cari ujung wick (ekor) paling ekstrem dari candle asal zona (+/- 2 candle di sekitarnya)
            wick_anchor = c["low"] if side == "BUY" else c["high"]
            for sz in c["sub_zones"]:
                idx = time_to_idx.get(int(sz.get("time") or 0))
                if idx is None:
                    continue
                s_i = max(0, idx - 2)
                e_i = min(n, idx + 3)
                if side == "BUY":
                    wick_anchor = min(wick_anchor, float(np.min(lows[s_i:e_i])))
                else:
                    wick_anchor = max(wick_anchor, float(np.max(highs[s_i:e_i])))

            # Bantalan tipis di luar ujung wick: max(0.15 * ATR, 3 * spread)
            thin_buf = max(atr * 0.15, spread * 3.0, point * 10)

            if side == "BUY":
                raw_sl = wick_anchor - thin_buf
                raw_risk = max(entry_mid - raw_sl, point * 10)
            else:
                raw_sl = wick_anchor + thin_buf
                raw_risk = max(raw_sl - entry_mid, point * 10)

            # Gunakan SL struktur asli (tidak dipotong paksa di dalam zona) agar analisis tetap aman & valid
            risk = raw_risk
            if side == "BUY":
                sl = entry_mid - risk
                tp1, tp2, tp3 = entry_mid + risk * 2.0, entry_mid + risk * 3.0, entry_mid + risk * 4.0
            else:
                sl = entry_mid + risk
                tp1, tp2, tp3 = entry_mid - risk * 2.0, entry_mid - risk * 3.0, entry_mid - risk * 4.0

            sl_points = int(round(risk / point))
            raw_sl_points = sl_points
            sl_pips = round(sl_points / 100.0, 1)  # 5000 points = 50 pips di MT5 user
            sl_capped = False
            max_pips = round(max_sl_points / 100.0, 1)

            if 20.0 <= sl_pips <= max_pips:
                risk_tier = "IDEAL"
                risk_badge_label = f"Risk {sl_pips:g} pips"
                safe_fit = True
            elif sl_pips > max_pips:
                risk_tier = "HIGH"
                risk_badge_label = f"Risk {sl_pips:g} pips"
                safe_fit = False
            else:
                risk_tier = "TINY"
                risk_badge_label = f"Risk {sl_pips:g} pips"
                safe_fit = True

            is_valid_safe = (len(c["methods"]) >= 2 and is_aligned and risk_tier == "IDEAL")

            rank_score = (
                c["score"]
                + confluence_bonus
                + align_bonus
                + htf_bonus
                + proximity_bonus
                + (2.0 if risk_tier == "IDEAL" else (0.5 if risk_tier == "TINY" else -0.5))
            )
            conf_base = 40 + len(c["methods"]) * 12 + c["score"] * 2.5 + (8 if is_aligned else -6)
            conf_pct = int(min(92, max(40, conf_base)))

            reasons = list(dict.fromkeys(c["details"]))[:3]
            if matched_htf_list:
                tf_joined = " + ".join(matched_htf_tfs)
                reasons.insert(
                    0,
                    f"Multi-HTF Top-Down: Sejajar dengan POI di {tf_joined} (contoh: {matched_htf['method']} {matched_htf['tf']} "
                    f"{matched_htf['low']:.2f}–{matched_htf['high']:.2f}, {_fmt_candle_wib(matched_htf['time'])})."
                )
            else:
                checked_tfs = ", ".join(MULTI_HTF_MAP.get(source_tf, []))
                tf_hint = f" (belum ada POI fresh bertumpuk di {checked_tfs})" if checked_tfs else ""
                reasons.insert(0, f"Asal POI: Dipindai dari timeframe {source_tf}{tf_hint}.")

            if is_aligned:
                reasons.insert(1, f"Searah tren besar ({structure_bias}) — probabilitas lebih aman.")
            else:
                reasons.insert(1, f"Melawan tren besar ({structure_bias}) — kurangi risiko / tunggu konfirmasi candle.")

            if risk_tier == "IDEAL":
                reasons.append(f"SL di luar ujung wick ({wick_anchor:.2f}) + bantalan tipis ({thin_buf:.2f}) = {sl_pips:g} pips ({sl_points} pts) — ideal 20–{max_pips:g} pips.")
            elif risk_tier == "HIGH":
                reasons.append(f"SL di luar ujung wick ({wick_anchor:.2f}) + bantalan tipis ({thin_buf:.2f}) = {sl_pips:g} pips ({sl_points} pts, di atas {max_pips:g} pips) — kecilkan lot atau tunggu TF kecil.")
            else:
                reasons.append(f"SL di luar ujung wick ({wick_anchor:.2f}) + bantalan tipis ({thin_buf:.2f}) = {sl_pips:g} pips ({sl_points} pts) — zona sempit, waspada noise/spread.")

            if is_valid_safe:
                safety_label = "Valid & Aman"
                safety_class = "SAFE"
            elif not is_aligned:
                safety_label = "Melawan Tren"
                safety_class = "WARN"
            elif risk_tier == "HIGH":
                safety_label = f"Risk >{max_pips:g}p"
                safety_class = "TIGHT"
            else:
                safety_label = "1 Metode"
                safety_class = "SINGLE"

            # Skor Kualitas Zona (0–10 poin) objektif & transparan
            q_trend = 3 if is_aligned else 0
            q_conf = 2 if len(c["methods"]) >= 2 else 1
            q_htf = 2 if len(matched_htf_tfs) >= 2 else (1 if len(matched_htf_tfs) == 1 else 0)
            q_risk = 2 if risk_tier == "IDEAL" else (1 if risk_tier == "TINY" else 0)
            q_news = 1 if news_safe else 0
            quality_score = q_trend + q_conf + q_htf + q_risk + q_news
            if quality_score >= 8:
                quality_grade = "A+"
            elif quality_score >= 5:
                quality_grade = "B"
            else:
                quality_grade = "Lewati"
            quality_breakdown = f"Tren {q_trend}/3 • Konfluensi {q_conf}/2 • Multi-HTF {q_htf}/2 • SL {q_risk}/2 • News {q_news}/1"

            results.append({
                "type": side,
                "zone_low": round(c["low"], 2),
                "zone_high": round(c["high"], 2),
                "entry": round(entry_mid, 2),
                "stop_loss": round(sl, 2),
                "tp1": round(tp1, 2),
                "tp2": round(tp2, 2),
                "tp3": round(tp3, 2),
                "rr": "1:2.0",
                "distance": round(dist, 2),
                "sl_points": sl_points,
                "sl_pips": sl_pips,
                "risk_tier": risk_tier,
                "risk_badge_label": risk_badge_label,
                "raw_sl_points": raw_sl_points,
                "sl_capped": sl_capped,
                "max_sl_points": max_sl_points,
        "htf_tf": htf_tf,
                "point": point,
                "trend_aligned": is_aligned,
                "source_tf": source_tf,
                "htf_confirmed": bool(matched_htf_list),
                "htf_matched_tfs": matched_htf_tfs,
                "htf_label": " + ".join(matched_htf_tfs) if matched_htf_tfs else "",
                "quality_score": quality_score,
                "quality_grade": quality_grade,
                "quality_breakdown": quality_breakdown,
                "safety_label": safety_label,
                "safety_class": safety_class,
                "confluence_count": len(c["methods"]),
                "methods": c["methods"],
                "confidence": conf_pct,
                "rank_score": round(rank_score, 2),
                "reasons": reasons[:5],
                "sub_zones": c["sub_zones"],
            })

        # Prioritaskan zona Valid & Aman, lalu skor konfluensi tertinggi
        results.sort(key=lambda r: (
            0 if r["safety_class"] == "SAFE" else 1,
            -r["rank_score"],
            r["distance"],
        ))
        return results[:3]

    return {
        "buy_zones": cluster_side("BUY"),
        "sell_zones": cluster_side("SELL"),
    }


@app.on_event("startup")
def on_startup() -> None:
    try:
        mt5.initialize()
        for sym in SUPPORTED_SYMBOLS:
            mt5.symbol_select(sym, True)
    except Exception:
        pass


@app.on_event("shutdown")
def on_shutdown() -> None:
    try:
        mt5.shutdown()
    except Exception:
        pass


@app.get("/")
def serve_home():
    index_path = BASE_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="File index.html tidak ditemukan.")
    return FileResponse(index_path)


@app.get("/logo.png")
def serve_logo():
    logo_path = BASE_DIR / "logo.png"
    if not logo_path.exists():
        raise HTTPException(status_code=404, detail="File logo.png tidak ditemukan.")
    return FileResponse(logo_path, media_type="image/png")


@app.get("/api/ticker")
def get_ticker(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: Optional[str] = Query(None),
    style: Optional[str] = Query(None),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf, style)
    cfg = TIMEFRAME_CONFIG[tf_key]
    ensure_mt5_connected(sym)
    tick = mt5.symbol_info_tick(sym)
    if tick is None:
        raise HTTPException(status_code=503, detail=f"Gagal mengambil harga terbaru {sym} dari MT5.")

    last_candle = None
    rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, 1)
    if rates is not None and len(rates) > 0:
        row = rates[0]
        last_candle = {
            "time": int(row["time"]),
            "open": round(float(row["open"]), 2),
            "high": round(float(row["high"]), 2),
            "low": round(float(row["low"]), 2),
            "close": round(float(row["close"]), 2),
        }

    return {
        "symbol": sym,
        "tf": tf_key,
        "bid": round(float(tick.bid), 2),
        "ask": round(float(tick.ask), 2),
        "time": int(tick.time),
        "last_candle": last_candle,
    }


@app.get("/api/candles")
def get_candles(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: str = Query("M15"),
    count: int = Query(300, ge=50, le=600),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf)
    cfg = TIMEFRAME_CONFIG[tf_key]
    ensure_mt5_connected(sym)
    rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, count)
    if rates is None or len(rates) == 0:
        raise HTTPException(status_code=503, detail=f"Gagal mengambil candle {sym} ({tf_key}).")
    df = pd.DataFrame(rates)
    return {
        "symbol": sym,
        "tf": tf_key,
        "candles": [
            {
                "time": int(r["time"]),
                "open": round(float(r["open"]), 2),
                "high": round(float(r["high"]), 2),
                "low": round(float(r["low"]), 2),
                "close": round(float(r["close"]), 2),
            }
            for _, r in df.iterrows()
        ],
    }


@app.get("/api/mtf")
def get_mtf_bias(symbol: str = Query(DEFAULT_SYMBOL)):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    ensure_mt5_connected(sym)

    tf_list = ["M1", "M3", "M5", "M15", "M30", "H1", "H4", "D1"]
    results: List[Dict[str, Any]] = []
    bull_count = 0
    bear_count = 0

    for tf_key in tf_list:
        cfg = TIMEFRAME_CONFIG[tf_key]
        rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, 120)
        if rates is None or len(rates) < 55:
            results.append({
                "tf": tf_key,
                "bias": "SIDEWAYS",
                "label": "Netral",
                "symbol": "→",
                "note": "Data belum cukup",
            })
            continue

        df = pd.DataFrame(rates)
        df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
        df["atr14"] = calc_atr(df, 14)

        last = df.iloc[-1]
        close = float(last["close"])
        ema20 = float(last["ema20"])
        ema50 = float(last["ema50"])
        atr14 = float(last["atr14"])
        gap = abs(ema20 - ema50)
        sideways_thr = max(atr14 * 0.25, close * 0.0005)

        if gap <= sideways_thr:
            bias, label, arrow = "SIDEWAYS", "Sideways", "→"
        elif ema20 > ema50 and close >= ema50:
            bias, label, arrow = "BULLISH", "Naik", "↑"
            bull_count += 1
        elif ema20 < ema50 and close <= ema50:
            bias, label, arrow = "BEARISH", "Turun", "↓"
            bear_count += 1
        else:
            bias, label, arrow = "SIDEWAYS", "Sideways", "→"

        results.append({
            "tf": tf_key,
            "bias": bias,
            "label": label,
            "arrow": arrow,
            "ema20": round(ema20, 2),
            "ema50": round(ema50, 2),
        })

    if bull_count >= 5:
        overall = "Dominan Naik (Bullish)"
    elif bear_count >= 5:
        overall = "Dominan Turun (Bearish)"
    elif bull_count == 0 and bear_count == 0:
        overall = "Sideways / Netral"
    else:
        overall = "Campuran / Sideways"

    return {
        "symbol": sym,
        "overall": overall,
        "timeframes": results,
    }


def _bar_metrics(row) -> Tuple[float, float, float, float, float, float, float, float]:
    o, h, l, cl = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
    rng = max(h - l, 1e-6)
    body = abs(cl - o)
    upper_wick = h - max(o, cl)
    lower_wick = min(o, cl) - l
    return o, h, l, cl, rng, body, upper_wick, lower_wick


def _scan_candle_patterns(df: pd.DataFrame, start_idx: int, end_idx: int) -> List[Dict[str, Any]]:
    """
    Memindai seluruh pola konfirmasi candle:
    - 1 candle: Pin Bar, Marubozu, Doji, Spinning Top
    - 2 candle: Engulfing, Piercing Line / Dark Cloud Cover, Tweezer Top/Bottom, Harami, Inside Bar
    - 3 candle: Morning Star / Evening Star, 3 White Soldiers / 3 Black Crows, 3 Inside Up/Down, Fakey
    """
    events: List[Dict[str, Any]] = []
    for i in range(max(2, start_idx), min(len(df), end_idx)):
        c = df.iloc[i]
        p1 = df.iloc[i - 1]
        p2 = df.iloc[i - 2]
        t = int(c["time"])

        o, h, l, cl, rng, body, uw, lw = _bar_metrics(c)
        o1, h1, l1, cl1, rng1, body1, uw1, lw1 = _bar_metrics(p1)
        o2, h2, l2, cl2, rng2, body2, uw2, lw2 = _bar_metrics(p2)

        bull, bear = cl > o, cl < o
        bull1, bear1 = cl1 > o1, cl1 < o1
        bull2, bear2 = cl2 > o2, cl2 < o2

        # Prioritas tinggi: pola 3 candle
        # Morning Star / Evening Star
        if bear2 and body2 >= rng2 * 0.5 and body1 <= rng1 * 0.35 and bull and body >= rng * 0.5 and cl >= (o2 + cl2) / 2:
            events.append({
                "group": "MULTI", "priority": 10, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "Morn★",
                "signal": "BULLISH", "label": "Morning Star",
                "explain": "Pola 3 candle pembalikan naik (merah besar → kecil ragu → hijau besar menembus tengah body pertama).",
            })
            continue
        if bull2 and body2 >= rng2 * 0.5 and body1 <= rng1 * 0.35 and bear and body >= rng * 0.5 and cl <= (o2 + cl2) / 2:
            events.append({
                "group": "MULTI", "priority": 10, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "Even★",
                "signal": "BEARISH", "label": "Evening Star",
                "explain": "Pola 3 candle pembalikan turun (hijau besar → kecil ragu → merah besar menembus tengah body pertama).",
            })
            continue

        # Three White Soldiers / Three Black Crows
        if (
            bull2 and bull1 and bull
            and body2 >= rng2 * 0.55 and body1 >= rng1 * 0.55 and body >= rng * 0.55
            and cl1 > cl2 and cl > cl1 and o1 > o2 and o > o1
        ):
            events.append({
                "group": "MULTI", "priority": 9, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "3Sold↑",
                "signal": "BULLISH", "label": "Three White Soldiers",
                "explain": "3 candle hijau kuat beruntun — sinyal dorongan buyer yang sangat dominan.",
            })
            continue
        if (
            bear2 and bear1 and bear
            and body2 >= rng2 * 0.55 and body1 >= rng1 * 0.55 and body >= rng * 0.55
            and cl1 < cl2 and cl < cl1 and o1 < o2 and o < o1
        ):
            events.append({
                "group": "MULTI", "priority": 9, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "3Crow↓",
                "signal": "BEARISH", "label": "Three Black Crows",
                "explain": "3 candle merah kuat beruntun — sinyal tekanan seller yang sangat dominan.",
            })
            continue

        # Fakey (False Breakout Inside Bar)
        was_inside_bar = h1 <= h2 and l1 >= l2
        if was_inside_bar and l < l1 and cl > l1 and bull:
            events.append({
                "group": "MULTI", "priority": 9, "time": t, "position": "belowBar",
                "color": "#2dd4bf", "shape": "arrowUp", "text": "Fakey↑",
                "signal": "BULLISH", "label": "Bullish Fakey",
                "explain": "Inside bar ditembus palsu ke bawah lalu berbalik tutup naik — sering selaras dengan Liquidity Sweep.",
            })
            continue
        if was_inside_bar and h > h1 and cl < h1 and bear:
            events.append({
                "group": "MULTI", "priority": 9, "time": t, "position": "aboveBar",
                "color": "#fb7185", "shape": "arrowDown", "text": "Fakey↓",
                "signal": "BEARISH", "label": "Bearish Fakey",
                "explain": "Inside bar ditembus palsu ke atas lalu berbalik tutup turun — sering selaras dengan Liquidity Sweep.",
            })
            continue

        # Three Inside Up / Down (Harami terkonfirmasi)
        harami_bull_prev = bear2 and bull1 and max(o1, cl1) <= max(o2, cl2) and min(o1, cl1) >= min(o2, cl2) and body1 < body2 * 0.65
        harami_bear_prev = bull2 and bear1 and max(o1, cl1) <= max(o2, cl2) and min(o1, cl1) >= min(o2, cl2) and body1 < body2 * 0.65
        if harami_bull_prev and bull and cl > o2:
            events.append({
                "group": "MULTI", "priority": 8, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "3In↑",
                "signal": "BULLISH", "label": "Three Inside Up",
                "explain": "Harami bullish yang sudah terkonfirmasi candle ke-3 menutup di atas body candle pertama.",
            })
            continue
        if harami_bear_prev and bear and cl < o2:
            events.append({
                "group": "MULTI", "priority": 8, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "3In↓",
                "signal": "BEARISH", "label": "Three Inside Down",
                "explain": "Harami bearish yang sudah terkonfirmasi candle ke-3 menutup di bawah body candle pertama.",
            })
            continue

        # Pola 2 candle
        # Engulfing
        if bull and bear1 and cl >= o1 and o <= cl1 and body > body1 * 1.1:
            events.append({
                "group": "REACTION", "priority": 8, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "Engulf↑",
                "signal": "BULLISH", "label": "Bullish Engulfing",
                "explain": "Body candle hijau menelan penuh body candle merah sebelumnya — sinyal buyer mengambil alih.",
            })
            continue
        if bear and bull1 and cl <= o1 and o >= cl1 and body > body1 * 1.1:
            events.append({
                "group": "REACTION", "priority": 8, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "Engulf↓",
                "signal": "BEARISH", "label": "Bearish Engulfing",
                "explain": "Body candle merah menelan penuh body candle hijau sebelumnya — sinyal seller mengambil alih.",
            })
            continue

        # Piercing Line / Dark Cloud Cover
        mid1 = (o1 + cl1) / 2.0
        if bear1 and bull and body1 >= rng1 * 0.45 and o < cl1 and cl > mid1 and cl < o1:
            events.append({
                "group": "REACTION", "priority": 7, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "Pierce↑",
                "signal": "BULLISH", "label": "Piercing Line",
                "explain": "Candle hijau menembus lebih dari 50% body merah sebelumnya — tanda buyer mulai melawan naik.",
            })
            continue
        if bull1 and bear and body1 >= rng1 * 0.45 and o > cl1 and cl < mid1 and cl > o1:
            events.append({
                "group": "REACTION", "priority": 7, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "Dark↓",
                "signal": "BEARISH", "label": "Dark Cloud Cover",
                "explain": "Candle merah menembus lebih dari 50% body hijau sebelumnya — tanda seller mulai menekan turun.",
            })
            continue

        # Tweezer Top / Bottom
        tol = max(rng, rng1) * 0.08
        if bear1 and bull and abs(l - l1) <= tol and max(lw, lw1) >= max(rng, rng1) * 0.2:
            events.append({
                "group": "REACTION", "priority": 6, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "Twz↑",
                "signal": "BULLISH", "label": "Tweezer Bottom",
                "explain": "Dua candle berurutan memiliki ujung bawah sejajar — tanda area support menahan penurunan.",
            })
            continue
        if bull1 and bear and abs(h - h1) <= tol and max(uw, uw1) >= max(rng, rng1) * 0.2:
            events.append({
                "group": "REACTION", "priority": 6, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "Twz↓",
                "signal": "BEARISH", "label": "Tweezer Top",
                "explain": "Dua candle berurutan memiliki ujung atas sejajar — tanda area resistance menahan kenaikan.",
            })
            continue

        # Pola 1 candle kuat: Pin Bar & Marubozu
        if lw >= rng * 0.55 and body <= rng * 0.35:
            events.append({
                "group": "REACTION", "priority": 7, "time": t, "position": "belowBar",
                "color": "#16c784", "shape": "arrowUp", "text": "Pin Bull",
                "signal": "BULLISH", "label": "Bullish Rejection (Pin Bar)",
                "explain": "Ekor bawah panjang menandakan harga ditekan turun tapi langsung ditolak naik oleh buyer.",
            })
            continue
        if uw >= rng * 0.55 and body <= rng * 0.35:
            events.append({
                "group": "REACTION", "priority": 7, "time": t, "position": "aboveBar",
                "color": "#ea3943", "shape": "arrowDown", "text": "Pin Bear",
                "signal": "BEARISH", "label": "Bearish Rejection (Pin Bar)",
                "explain": "Ekor atas panjang menandakan harga sempat naik tapi langsung ditekan turun oleh seller.",
            })
            continue
        if body >= rng * 0.85 and rng >= rng1 * 1.1:
            if bull:
                events.append({
                    "group": "MULTI", "priority": 6, "time": t, "position": "belowBar",
                    "color": "#16c784", "shape": "arrowUp", "text": "Maru↑",
                    "signal": "BULLISH", "label": "Bullish Marubozu",
                    "explain": "Body hijau penuh hampir tanpa ekor — tanda dorongan naik / breakout sangat kuat.",
                })
            else:
                events.append({
                    "group": "MULTI", "priority": 6, "time": t, "position": "aboveBar",
                    "color": "#ea3943", "shape": "arrowDown", "text": "Maru↓",
                    "signal": "BEARISH", "label": "Bearish Marubozu",
                    "explain": "Body merah penuh hampir tanpa ekor — tanda tekanan turun / breakdown sangat kuat.",
                })
            continue

        # Harami (2 candle)
        if bear1 and bull and max(o, cl) <= max(o1, cl1) and min(o, cl) >= min(o1, cl1) and body < body1 * 0.6:
            events.append({
                "group": "REACTION", "priority": 5, "time": t, "position": "belowBar",
                "color": "#6ee7b7", "shape": "circle", "text": "Harami↑",
                "signal": "BULLISH", "label": "Bullish Harami",
                "explain": "Body hijau kecil di dalam body merah besar — tanda tekanan jual mulai mengerem.",
            })
            continue
        if bull1 and bear and max(o, cl) <= max(o1, cl1) and min(o, cl) >= min(o1, cl1) and body < body1 * 0.6:
            events.append({
                "group": "REACTION", "priority": 5, "time": t, "position": "aboveBar",
                "color": "#fca5a5", "shape": "circle", "text": "Harami↓",
                "signal": "BEARISH", "label": "Bearish Harami",
                "explain": "Body merah kecil di dalam body hijau besar — tanda laju beli mulai mengerem.",
            })
            continue

        # Inside Bar (konsolidasi)
        if h <= h1 and l >= l1:
            events.append({
                "group": "MULTI", "priority": 4, "time": t, "position": "aboveBar",
                "color": "#94a3b8", "shape": "square", "text": "IB",
                "signal": "NETRAL", "label": "Inside Bar",
                "explain": "Seluruh rentang candle berada di dalam candle sebelumnya — harga sedang mengumpulkan tenaga sebelum breakout.",
            })
            continue

        # Ragu-ragu: Doji & Spinning Top
        if body <= rng * 0.12:
            events.append({
                "group": "INDECISION", "priority": 3, "time": t, "position": "aboveBar",
                "color": "#f0b90b", "shape": "circle", "text": "Doji",
                "signal": "NETRAL", "label": "Doji",
                "explain": "Harga buka dan tutup hampir sama — pasar ragu-ragu / seimbang, tunggu candle berikutnya.",
            })
            continue
        if body <= rng * 0.30 and uw >= rng * 0.25 and lw >= rng * 0.25:
            events.append({
                "group": "INDECISION", "priority": 2, "time": t, "position": "aboveBar",
                "color": "#fbbf24", "shape": "circle", "text": "Spin",
                "signal": "NETRAL", "label": "Spinning Top",
                "explain": "Body kecil di tengah dengan ekor atas dan bawah mirip — tanda momentum mulai melemah.",
            })

    return events


def _detect_candle_reaction(df: pd.DataFrame) -> Dict[str, Any]:
    if len(df) < 4:
        return {"signal": "NETRAL", "label": "Belum Cukup Data", "explain": "Data candle belum cukup untuk membaca pola."}
    recent = _scan_candle_patterns(df, len(df) - 3, len(df) - 1)
    if recent:
        best = max(recent, key=lambda x: (x["time"], x["priority"]))
        return {"signal": best["signal"], "label": best["label"], "explain": best["explain"]}
    return {
        "signal": "NETRAL",
        "label": "Belum Ada Reaksi Kuat",
        "explain": "Candle close terakhir belum membentuk pola konfirmasi (Pin, Engulfing, Star, Marubozu, dll.) — tunggu reaksi berikutnya.",
    }

def _detect_liquidity_sweep(df: pd.DataFrame) -> Dict[str, Any]:
    if len(df) < 25:
        return {"signal": "NETRAL", "label": "Belum Cukup Data", "explain": "Data belum cukup untuk mengecek sweep."}
    ref = df.iloc[-23:-3]
    recent = df.iloc[-3:]
    prev_high = float(ref["high"].max())
    prev_low = float(ref["low"].min())
    rec_high = float(recent["high"].max())
    rec_low = float(recent["low"].min())
    last_close = float(recent["close"].iloc[-1])

    if rec_low < prev_low and last_close > prev_low:
        return {
            "signal": "BULLISH",
            "label": f"Sweep Low ({prev_low:.2f})",
            "explain": "Harga sempat menembus titik terendah lama untuk menyapu stop loss, lalu ditutup balik ke atas (peluang naik).",
        }
    if rec_high > prev_high and last_close < prev_high:
        return {
            "signal": "BEARISH",
            "label": f"Sweep High ({prev_high:.2f})",
            "explain": "Harga sempat menembus titik tertinggi lama untuk menyapu stop loss, lalu ditutup balik ke bawah (peluang turun).",
        }
    return {
        "signal": "NETRAL",
        "label": "Belum Ada Sweep",
        "explain": "Belum terlihat penyapuan high/low terdekat dalam 20 candle terakhir.",
    }


def _detect_structure_shift(df: pd.DataFrame) -> Dict[str, Any]:
    if len(df) < 40:
        return {"signal": "NETRAL", "label": "Belum Cukup Data", "explain": "Data belum cukup untuk membaca struktur."}
    half_old = df.iloc[-40:-15]
    half_new = df.iloc[-15:-1]
    old_h, old_l = float(half_old["high"].max()), float(half_old["low"].min())
    new_h, new_l = float(half_new["high"].max()), float(half_new["low"].min())
    last_close = float(df["close"].iloc[-1])

    if last_close > old_h:
        return {
            "signal": "BULLISH",
            "label": "BOS / CHoCH Naik",
            "explain": "Harga berhasil tutup di atas puncak struktur sebelumnya — tanda momentum naik menguat.",
        }
    if last_close < old_l:
        return {
            "signal": "BEARISH",
            "label": "BOS / CHoCH Turun",
            "explain": "Harga berhasil tutup di bawah lembah struktur sebelumnya — tanda momentum turun menguat.",
        }
    if new_h < old_h and new_l > old_l:
        return {
            "signal": "NETRAL",
            "label": "Konsolidasi / Menyempit",
            "explain": "Puncak makin rendah dan lembah makin tinggi — pasar sedang menunggu arah breakout.",
        }
    return {
        "signal": "NETRAL",
        "label": "Struktur Campuran",
        "explain": "Belum ada penembusan struktur tegas; lebih aman tunggu konfirmasi di zona.",
    }


def _check_usd_correlation() -> Dict[str, Any]:
    candidates = [
        ("DXYm", False),
        ("DXY", False),
        ("USDXm", False),
        ("EURUSDm", True),
        ("EURUSD", True),
    ]
    for sym_c, invert in candidates:
        try:
            if not mt5.symbol_select(sym_c, True):
                continue
            rates = mt5.copy_rates_from_pos(sym_c, mt5.TIMEFRAME_H1, 0, 60)
            if rates is None or len(rates) < 50:
                continue
            df = pd.DataFrame(rates)
            ema20 = float(df["close"].ewm(span=20, adjust=False).mean().iloc[-1])
            ema50 = float(df["close"].ewm(span=50, adjust=False).mean().iloc[-1])
            raw_up = ema20 > ema50
            usd_up = (not raw_up) if invert else raw_up
            if usd_up:
                return {
                    "available": True,
                    "source": sym_c,
                    "usd_bias": "STRONG",
                    "xau_effect": "BEARISH",
                    "label": "USD Menguat",
                    "explain": f"Berdasarkan {sym_c} (H1), Dolar AS cenderung kuat — biasanya memberi tekanan turun ke XAUUSDm.",
                }
            return {
                "available": True,
                "source": sym_c,
                "usd_bias": "WEAK",
                "xau_effect": "BULLISH",
                "label": "USD Melemah",
                "explain": f"Berdasarkan {sym_c} (H1), Dolar AS cenderung melemah — biasanya mendukung kenaikan XAUUSDm.",
            }
        except Exception:
            continue
    return {
        "available": False,
        "source": "—",
        "usd_bias": "NETRAL",
        "xau_effect": "NETRAL",
        "label": "Simbol USD Tidak Tersedia",
        "explain": "Aktifkan DXYm atau EURUSDm di Market Watch MT5 agar korelasi Dolar otomatis terbaca.",
    }



def _build_confirm_chart_visuals(df: pd.DataFrame) -> Dict[str, Any]:
    """
    Mode Edukasi untuk tab Konfirmasi (tanpa ajakan BUY/SELL):
    - Mengurung 1/2/3 candle yang membentuk pola konfirmasi dengan kotak rapi (maks. 6 contoh terbaik, anti-tumpuk).
    - Menyimpan warna arah edukasi: BULLISH (hijau), BEARISH (merah), NETRAL (kuning).
    - Menggunakan filter EMA50 & rentang swing 25 bar agar contoh lebih bermakna.
    """
    work_df = df.copy()
    work_df["ema50"] = work_df["close"].ewm(span=50, adjust=False).mean()
    tail_df = work_df.tail(150).reset_index(drop=True)

    candles = [
        {
            "time": int(row["time"]),
            "open": round(float(row["open"]), 2),
            "high": round(float(row["high"]), 2),
            "low": round(float(row["low"]), 2),
            "close": round(float(row["close"]), 2),
        }
        for _, row in tail_df.iterrows()
    ]

    pattern_span = {
        "Morning Star": 3,
        "Evening Star": 3,
        "Three White Soldiers": 3,
        "Three Black Crows": 3,
        "Bullish Fakey": 3,
        "Bearish Fakey": 3,
        "Three Inside Up": 3,
        "Three Inside Down": 3,
        "Bullish Engulfing": 2,
        "Bearish Engulfing": 2,
        "Piercing Line": 2,
        "Dark Cloud Cover": 2,
        "Tweezer Bottom": 2,
        "Tweezer Top": 2,
        "Bullish Harami": 2,
        "Bearish Harami": 2,
        "Inside Bar": 2,
    }

    display_title = {
        "Bullish Rejection (Pin Bar)": "Pin Bar",
        "Bearish Rejection (Pin Bar)": "Pin Bar",
        "Bullish Engulfing": "Engulfing",
        "Bearish Engulfing": "Engulfing",
        "Morning Star": "Morning Star",
        "Evening Star": "Evening Star",
        "Three White Soldiers": "3 Soldiers",
        "Three Black Crows": "3 Crows",
        "Bullish Fakey": "Fakey",
        "Bearish Fakey": "Fakey",
        "Three Inside Up": "3 Inside Up",
        "Three Inside Down": "3 Inside Down",
        "Bullish Marubozu": "Marubozu",
        "Bearish Marubozu": "Marubozu",
        "Piercing Line": "Piercing Line",
        "Dark Cloud Cover": "Dark Cloud",
        "Tweezer Bottom": "Tweezer",
        "Tweezer Top": "Tweezer",
        "Bullish Harami": "Harami",
        "Bearish Harami": "Harami",
        "Inside Bar": "Inside Bar",
        "Doji": "Doji",
        "Spinning Top": "Spinning Top",
    }

    n = len(tail_df)
    idx_by_time = {int(tail_df.iloc[i]["time"]): i for i in range(n)}
    scan_start = max(22, n - 125)
    candidates: List[Dict[str, Any]] = []

    all_pats = _scan_candle_patterns(tail_df, scan_start, n - 1)
    for e in all_pats:
        idx = idx_by_time.get(e["time"])
        if idx is None or idx < 3:
            continue
        span = pattern_span.get(e["label"], 1)
        s_idx = max(0, idx - span + 1)
        slice_df = tail_df.iloc[s_idx : idx + 1]
        box_h = float(slice_df["high"].max())
        box_l = float(slice_df["low"].min())
        close_now = float(tail_df.iloc[idx]["close"])
        ema50_now = float(tail_df.iloc[idx]["ema50"])
        trend_dir = "BULLISH" if close_now >= ema50_now else "BEARISH"

        bias = e["signal"]  # BULLISH, BEARISH, or NETRAL
        score = float(e["priority"])

        # Beri nilai lebih tinggi jika searah EMA50 atau benar-benar di ujung swing 25 bar
        win = tail_df.iloc[max(0, idx - 25) : idx + 1]
        win_h, win_l = float(win["high"].max()), float(win["low"].min())
        win_rng = max(win_h - win_l, 1e-6)
        at_extreme_low = (box_l - win_l) / win_rng <= 0.18
        at_extreme_high = (win_h - box_h) / win_rng <= 0.18

        if bias == "BULLISH":
            if trend_dir == "BULLISH":
                score += 2.0
            elif not at_extreme_low:
                score -= 2.5  # Hindari contoh bullish acak di tengah downtrend
        elif bias == "BEARISH":
            if trend_dir == "BEARISH":
                score += 2.0
            elif not at_extreme_high:
                score -= 2.5  # Hindari contoh bearish acak di tengah uptrend
        else:
            # Doji / IB hanya menarik jika di ujung swing
            if at_extreme_low or at_extreme_high:
                score += 3.0
            else:
                score -= 1.0

        # Jangan tampilkan contoh yang kualitasnya lemah di tengah tren
        if score < 6.0 and e["label"] not in ("Morning Star", "Evening Star", "Doji"):
            continue

        subtitle = (
            "Bullish (potensi naik)" if bias == "BULLISH"
            else "Bearish (potensi turun)" if bias == "BEARISH"
            else "Netral (tunggu arah)"
        )
        candidates.append({
            "idx": idx,
            "s_idx": s_idx,
            "score": score,
            "start_time": int(tail_df.iloc[s_idx]["time"]),
            "end_time": int(tail_df.iloc[idx]["time"]),
            "high": round(box_h, 2),
            "low": round(box_l, 2),
            "bias": bias,
            "title": display_title.get(e["label"], e["label"]),
            "subtitle": subtitle,
            "explain": e["explain"],
        })

    # Tambahkan juga contoh Liquidity Sweep yang bersih (rentang 25 bar)
    for idx in range(max(25, scan_start), n - 1):
        ref = tail_df.iloc[idx - 25 : idx]
        prev_h = float(ref["high"].max())
        prev_l = float(ref["low"].min())
        c = tail_df.iloc[idx]
        ch, clow, cclose = float(c["high"]), float(c["low"]), float(c["close"])
        t = int(c["time"])
        if clow < prev_l and cclose > prev_l:
            candidates.append({
                "idx": idx, "s_idx": idx, "score": 9.8,
                "start_time": t, "end_time": t,
                "high": round(ch, 2), "low": round(clow, 2),
                "bias": "BULLISH", "title": "Liquidity Sweep",
                "subtitle": "Bullish (sapu bawah)",
                "explain": "Ekor menembus batas bawah 25 candle lalu ditutup balik ke atas — tanda penolakan turun.",
            })
        elif ch > prev_h and cclose < prev_h:
            candidates.append({
                "idx": idx, "s_idx": idx, "score": 9.8,
                "start_time": t, "end_time": t,
                "high": round(ch, 2), "low": round(clow, 2),
                "bias": "BEARISH", "title": "Liquidity Sweep",
                "subtitle": "Bearish (sapu atas)",
                "explain": "Ekor menembus batas atas 25 candle lalu ditutup balik ke bawah — tanda penolakan naik.",
            })

    # Pilih maks. 6 kotak pola terbaik yang tidak saling menempel (jarak min 13 candle)
    candidates.sort(key=lambda x: (x["score"], x["idx"]), reverse=True)
    chosen: List[Dict[str, Any]] = []
    for cand in candidates:
        if all(cand["idx"] < ch["s_idx"] - 10 or cand["s_idx"] > ch["idx"] + 10 for ch in chosen):
            chosen.append(cand)
        if len(chosen) >= 6:
            break

    chosen.sort(key=lambda x: x["end_time"])
    pattern_boxes = [
        {
            "start_time": c["start_time"],
            "end_time": c["end_time"],
            "high": c["high"],
            "low": c["low"],
            "bias": c["bias"],
            "title": c["title"],
            "subtitle": c["subtitle"],
            "explain": c["explain"],
        }
        for c in chosen
    ]

    # Garis referensi sederhana (25 bar)
    confirm_lines: List[Dict[str, Any]] = []
    if n >= 30:
        ref25 = tail_df.iloc[-28:-3]
        confirm_lines.append({
            "group": "LEVELS",
            "price": round(float(ref25["high"].max()), 2),
            "title": "Batas Atas",
            "color": "#ea3943",
            "style": "dashed",
        })
        confirm_lines.append({
            "group": "LEVELS",
            "price": round(float(ref25["low"].min()), 2),
            "title": "Batas Bawah",
            "color": "#16c784",
            "style": "dashed",
        })

    # Kesimpulan edukatif (tanpa ajakan BUY/SELL)
    if chosen:
        latest = chosen[-1]
        bars_ago = (n - 1) - latest["idx"]
        when_txt = "baru saja terbentuk" if bars_ago <= 3 else f"terbentuk {bars_ago} candle lalu"
        best_summary = {
            "action": latest["bias"],
            "text": f"Pola terbaru: {latest['title']} — {latest['subtitle']} ({when_txt}). {latest['explain']}",
        }
    else:
        best_summary = {
            "action": "NETRAL",
            "text": "Belum ada pola konfirmasi candle yang menonjol pada rentang ini — amati pergerakan di dekat Batas Atas atau Batas Bawah.",
        }

    return {
        "candles": candles,
        "markers": [],
        "pattern_boxes": pattern_boxes,
        "confirm_lines": confirm_lines,
        "best_summary": best_summary,
    }

@app.get("/api/confirm-hub")
def get_confirm_hub(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: str = Query("M15"),
    max_sl_points: int = Query(5000, ge=100, le=500000),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf)
    cfg = TIMEFRAME_CONFIG[tf_key]
    ensure_mt5_connected(sym)

    rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, 200)
    if rates is None or len(rates) < 60:
        raise HTTPException(status_code=503, detail=f"Data candle {sym} ({tf_key}) belum cukup.")

    df = pd.DataFrame(rates)
    atr14 = float(calc_atr(df, 14).iloc[-1])
    price = float(df["close"].iloc[-1])
    point = get_symbol_point(sym)
    tick = mt5.symbol_info_tick(sym)
    spread_price = float(max(0.0, tick.ask - tick.bid)) if tick is not None else 0.0
    spread_points = int(round(spread_price / point)) if point > 0 else 0

    candle_react = _detect_candle_reaction(df)
    sweep = _detect_liquidity_sweep(df)
    structure = _detect_structure_shift(df)
    usd_corr = _check_usd_correlation() if "XAU" in sym else {
        "available": False,
        "source": "—",
        "usd_bias": "NETRAL",
        "xau_effect": "NETRAL",
        "label": "Khusus XAUUSDm",
        "explain": "Korelasi Dolar (DXY/EURUSDm) paling relevan saat memantau XAUUSDm.",
    }

    # Checklist pra-entry
    checklist: List[Dict[str, str]] = []

    # 1) MTF ringkas (M15/H1/H4/D1)
    mtf_data = get_mtf_bias(sym)
    major_tfs = [t for t in mtf_data["timeframes"] if t["tf"] in {"M15", "H1", "H4", "D1"}]
    bull_m = sum(1 for t in major_tfs if t["bias"] == "BULLISH")
    bear_m = sum(1 for t in major_tfs if t["bias"] == "BEARISH")
    if bull_m >= 3 or bear_m >= 3:
        checklist.append({
            "status": "PASS",
            "title": "Tren Besar (MTF)",
            "value": mtf_data["overall"],
            "note": "Mayoritas timeframe besar searah — kondisi lebih nyaman untuk entry mengikuti tren.",
        })
    else:
        checklist.append({
            "status": "WARN",
            "title": "Tren Besar (MTF)",
            "value": mtf_data["overall"],
            "note": "Arah timeframe besar masih campuran/sideways — kurangi ukuran risiko atau tunggu searah.",
        })

    # 2) Spread MT5 vs ATR
    spread_ratio = (spread_price / atr14) if atr14 > 0 else 0.0
    if spread_ratio <= 0.12:
        checklist.append({
            "status": "PASS",
            "title": "Spread MT5",
            "value": f"{spread_price:.2f} ({spread_points} pts)",
            "note": "Spread masih normal dibanding volatilitas candle saat ini.",
        })
    else:
        checklist.append({
            "status": "WARN",
            "title": "Spread MT5 Melebar",
            "value": f"{spread_price:.2f} ({spread_points} pts)",
            "note": "Spread cukup besar dibanding gerak candle — rawan tersentuh SL tipis.",
        })

    # 3) Berita merah (30 menit ke depan)
    news_overview = _get_news_overview_internal(force=False)
    banner = news_overview.get("banner")
    if banner and banner.get("kind") == "upcoming":
        checklist.append({
            "status": "FAIL",
            "title": "Jadwal Berita Merah",
            "value": f"{banner['title']} ({banner['minutes_left']} mnt)",
            "note": "Tahan entry baru sampai setelah rilis agar terhindar dari spike dan pelebaran spread.",
        })
    elif banner and banner.get("kind") == "recent":
        checklist.append({
            "status": "WARN",
            "title": "Berita Baru Rilis",
            "value": f"{banner['title']} ({banner['minutes_ago']} mnt lalu)",
            "note": "Tunggu close candle M5/M15 berikutnya untuk memastikan arah stabil.",
        })
    else:
        checklist.append({
            "status": "PASS",
            "title": "Jadwal Berita Merah",
            "value": "Aman (Tidak Ada < 30 mnt)",
            "note": "Tidak ada jadwal berita USD High Impact dalam 30 menit ke depan.",
        })

    # 4) Konfirmasi Candle / Sweep
    if candle_react["signal"] != "NETRAL" or sweep["signal"] != "NETRAL":
        checklist.append({
            "status": "PASS",
            "title": "Konfirmasi Price Action",
            "value": f"{candle_react['label']} • {sweep['label']}",
            "note": "Sudah terlihat reaksi candle atau penyapuan likuiditas sebagai konfirmasi tambahan.",
        })
    else:
        checklist.append({
            "status": "WARN",
            "title": "Konfirmasi Price Action",
            "value": "Menunggu Reaksi",
            "note": "Belum ada pin bar, engulfing, atau sweep yang jelas di candle terakhir.",
        })

    # 5) Batas Risiko
    checklist.append({
        "status": "PASS",
        "title": "Patokan Batas Risiko",
        "value": f"Target ≤ {round(max_sl_points / 100.0, 1):g} pips ({max_sl_points} pts)",
        "note": "Pilih zona berwarna hijau (20–50 pips) agar sesuai disiplin risiko harianmu.",
    })

    visuals = _build_confirm_chart_visuals(df)
    pass_count = sum(1 for c in checklist if c["status"] == "PASS")
    return {
        "symbol": sym,
        "timeframe": tf_key,
        "price": round(price, 2),
        "atr14": round(atr14, 2),
        "pass_count": pass_count,
        "total_checks": len(checklist),
        "checklist": checklist,
        "candle_reaction": candle_react,
        "liquidity_sweep": sweep,
        "structure_shift": structure,
        "usd_correlation": usd_corr,
        "candles": visuals["candles"],
        "markers": visuals["markers"],
        "pattern_boxes": visuals["pattern_boxes"],
        "confirm_lines": visuals["confirm_lines"],
        "best_summary": visuals["best_summary"],
    }


@app.get("/api/news/overview")
def get_news_overview(force: bool = Query(False)):
    return _get_news_overview_internal(force=force)


@app.get("/api/news/confirm")
def get_news_confirmation(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: str = Query("M15"),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf)
    cfg = TIMEFRAME_CONFIG[tf_key]

    overview = _get_news_overview_internal(force=False)
    banner = overview.get("banner")
    if not banner:
        return {"active": False, "status": "NONE", "message": ""}

    if banner["kind"] == "upcoming":
        return {
            "active": True,
            "status": "HOLD",
            "title": banner["title"],
            "minutes_left": banner["minutes_left"],
            "bias_label": banner["bias_label"],
            "message": f"Berita USD High Impact ({banner['title']}) rilis ±{banner['minutes_left']} menit lagi — tahan entry baru & waspadai spike.",
        }

    # Recent release: bandingkan bias berita dengan arah candle/EMA MT5
    news_bias = banner.get("xau_bias", "NETRAL")
    mt5_dir = "NETRAL"
    try:
        ensure_mt5_connected(sym)
        rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, 60)
        if rates is not None and len(rates) >= 50:
            df = pd.DataFrame(rates)
            ema20 = float(df["close"].ewm(span=20, adjust=False).mean().iloc[-1])
            ema50 = float(df["close"].ewm(span=50, adjust=False).mean().iloc[-1])
            last_c = df.iloc[-1]
            candle_dir = "BULLISH" if float(last_c["close"]) >= float(last_c["open"]) else "BEARISH"
            ema_dir = "BULLISH" if ema20 >= ema50 else "BEARISH"
            if candle_dir == ema_dir:
                mt5_dir = candle_dir
    except Exception:
        pass

    if news_bias == "NETRAL" or mt5_dir == "NETRAL":
        status = "WAIT_CONFIRM"
        msg = f"Berita {banner['title']} baru rilis ({banner['minutes_ago']} menit lalu). Tunggu close candle M5/M15 agar arah lebih jelas."
    elif news_bias == mt5_dir:
        status = "ALIGNED"
        msg = f"Bias Searah (Lebih Valid): {banner['title']} ({news_bias}) searah dengan momentum {sym} ({mt5_dir})."
    else:
        status = "OPPOSITE"
        msg = f"Waspada Berlawanan: {banner['title']} mengarah {news_bias}, tetapi chart {sym} masih {mt5_dir}."

    return {
        "active": True,
        "status": status,
        "title": banner["title"],
        "minutes_ago": banner["minutes_ago"],
        "news_bias": news_bias,
        "mt5_direction": mt5_dir,
        "message": msg,
    }


@app.get("/api/analyze")
def analyze(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: Optional[str] = Query(None),
    style: Optional[str] = Query(None),
    max_sl_points: int = Query(5000, ge=100, le=500000),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf, style)
    cfg = TIMEFRAME_CONFIG[tf_key]
    ensure_mt5_connected(sym)

    rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, BARS)
    if rates is None or len(rates) < 120:
        raise HTTPException(
            status_code=503,
            detail=f"Data candle {sym} ({tf_key}) belum cukup. Buka chart {sym} di MT5 sebentar lalu coba lagi.",
        )

    df = pd.DataFrame(rates)
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema100"] = df["close"].ewm(span=100, adjust=False).mean()
    df["rsi14"] = calc_rsi(df["close"], 14)
    df["atr14"] = calc_atr(df, 14)

    latest = df.iloc[-1]
    prev_idx = max(0, len(df) - 1 - cfg["lookback"])
    ref_close = float(df.iloc[prev_idx]["close"])

    price = float(latest["close"])
    ema20 = float(latest["ema20"])
    ema50 = float(latest["ema50"])
    ema100 = float(latest["ema100"])
    rsi14 = float(latest["rsi14"])
    atr14 = float(latest["atr14"])
    change_pct = ((price - ref_close) / ref_close) * 100 if ref_close > 0 else 0.0

    factors = []
    total_score = 0

    if ema20 > ema50:
        s_ema = 2
        f_ema = f"Trend {tf_key} naik (EMA20 di atas EMA50) (+2)"
    else:
        s_ema = -2
        f_ema = f"Trend {tf_key} turun (EMA20 di bawah EMA50) (-2)"
    total_score += s_ema
    factors.append({"name": "TREN", "score": s_ema, "text": f_ema})

    if price > ema100:
        s_ema100 = 1
        f_ema100 = f"Harga di atas EMA100 ({ema100:.2f}), mendukung arah naik (+1)"
    else:
        s_ema100 = -1
        f_ema100 = f"Harga di bawah EMA100 ({ema100:.2f}), mendukung arah turun (-1)"
    total_score += s_ema100
    factors.append({"name": "EMA100", "score": s_ema100, "text": f_ema100})

    if change_pct > 0.15:
        s_mom = 1
        f_mom = f"Harga menguat {change_pct:+.2f}% dibanding periode sebelumnya (+1)"
    elif change_pct < -0.15:
        s_mom = -1
        f_mom = f"Harga melemah {change_pct:+.2f}% dibanding periode sebelumnya (-1)"
    else:
        s_mom = 0
        f_mom = f"Harga bergerak datar {change_pct:+.2f}% (0)"
    total_score += s_mom
    factors.append({"name": "MOMENTUM", "score": s_mom, "text": f_mom})

    if 52 <= rsi14 <= 68:
        s_rsi = 1
        f_rsi = f"RSI14 di {rsi14:.1f} menunjukkan tenaga naik yang sehat (+1)"
    elif 32 <= rsi14 <= 48:
        s_rsi = -1
        f_rsi = f"RSI14 di {rsi14:.1f} menunjukkan tekanan turun (-1)"
    elif rsi14 > 68:
        s_rsi = -1
        f_rsi = f"RSI14 di {rsi14:.1f} sudah jenuh beli (rawan koreksi turun) (-1)"
    elif rsi14 < 32:
        s_rsi = 1
        f_rsi = f"RSI14 di {rsi14:.1f} sudah jenuh jual (rawan memantul naik) (+1)"
    else:
        s_rsi = 0
        f_rsi = f"RSI14 di {rsi14:.1f} masih netral (0)"
    total_score += s_rsi
    factors.append({"name": "RSI", "score": s_rsi, "text": f_rsi})

    if total_score >= 2:
        direction = "BUY"
        confidence = min(85, 48 + abs(total_score) * 7)
        headline = f"Sinyal BUY instan pada {sym} didukung skor teknikal {total_score:+d} ({tf_key})"
    elif total_score <= -2:
        direction = "SELL"
        confidence = min(85, 48 + abs(total_score) * 7)
        headline = f"Sinyal SELL instan pada {sym} didukung skor teknikal {total_score:+d} ({tf_key})"
    else:
        direction = "WAIT"
        confidence = 45
        headline = f"Sinyal netral pada {sym} — tunggu konfirmasi arah terlebih dahulu"

    point = get_symbol_point(sym)
    max_sl_price = max(max_sl_points * point, point * 10)
    raw_sl_distance = max(atr14 * 1.2, price * 0.0008)
    sl_capped = raw_sl_distance > max_sl_price
    sl_distance = min(raw_sl_distance, max_sl_price)
    sl_points = int(round(sl_distance / point))
    raw_sl_points = int(round(raw_sl_distance / point))

    entry = price
    if direction == "SELL":
        stop_loss = entry + sl_distance
        tp1, tp2, tp3 = entry - sl_distance * 2, entry - sl_distance * 3, entry - sl_distance * 4
    else:
        stop_loss = entry - sl_distance
        tp1, tp2, tp3 = entry + sl_distance * 2, entry + sl_distance * 3, entry + sl_distance * 4

    cap_note = (
        f"SL dibatasi maksimal {max_sl_points} points (±{sl_distance:.2f}); SL ATR asli ±{raw_sl_points} points."
        if sl_capped
        else f"Jarak SL {sl_points} points (±{sl_distance:.2f}) masih aman di bawah batas {max_sl_points} points."
    )
    summary = f"{f_ema}. {f_mom}. {f_ema100}. {f_rsi}. {cap_note}"

    candles = [
        {
            "time": int(row["time"]),
            "open": round(float(row["open"]), 2),
            "high": round(float(row["high"]), 2),
            "low": round(float(row["low"]), 2),
            "close": round(float(row["close"]), 2),
        }
        for _, row in df.tail(260).iterrows()
    ]

    return {
        "mode": "instant",
        "timestamp": datetime.now().strftime("%d %b %Y, %H:%M"),
        "symbol": sym,
        "timeframe": tf_key,
        "tf": tf_key,
        "hold": cfg["hold"],
        "direction": direction,
        "headline": headline,
        "confidence": confidence,
        "score": total_score,
        "price": round(price, 2),
        "indicators": {
            "ema20": round(ema20, 2),
            "ema50": round(ema50, 2),
            "ema100": round(ema100, 2),
            "rsi14": round(rsi14, 1),
            "atr14": round(atr14, 2),
        },
        "levels": {
            "entry": round(entry, 2),
            "stop_loss": round(stop_loss, 2),
            "tp1": round(tp1, 2),
            "tp2": round(tp2, 2),
            "tp3": round(tp3, 2),
            "rr": "1:2.0",
            "sl_points": sl_points,
            "sl_pips": round(sl_points / 100.0, 1),
            "raw_sl_points": raw_sl_points,
            "sl_capped": sl_capped,
            "max_sl_points": max_sl_points,
        },
        "factors": factors,
        "summary": summary,
        "candles": candles,
    }




@app.get("/api/history/check")
def check_history_outcome(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: str = Query("M15"),
    side: str = Query("BUY"),
    entry: float = Query(...),
    sl: float = Query(...),
    tp1: float = Query(...),
    since_ts: int = Query(0),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf)
    cfg = TIMEFRAME_CONFIG[tf_key]
    ensure_mt5_connected(sym)
    rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, 500)
    if rates is None or len(rates) == 0:
        raise HTTPException(status_code=503, detail="Data candle MT5 tidak tersedia.")

    direction = side.upper()
    entered = False
    for r in rates:
        t = int(r["time"])
        if since_ts > 0 and t <= since_ts:
            continue
        hi = float(r["high"])
        lo = float(r["low"])

        if not entered:
            if (direction == "BUY" and lo <= entry) or (direction == "SELL" and hi >= entry):
                entered = True
            else:
                continue

        if direction == "BUY":
            hit_sl = lo <= sl
            hit_tp = hi >= tp1
        else:
            hit_sl = hi >= sl
            hit_tp = lo <= tp1

        if hit_sl and hit_tp:
            return {"status": "LOSS", "note": "SL & TP1 tersentuh di candle yang sama (dihitung LOSS konservatif)."}
        if hit_sl:
            return {"status": "LOSS", "note": f"Harga menyentuh SL ({sl:.2f}) lebih dulu setelah masuk Entry."}
        if hit_tp:
            return {"status": "WIN", "note": f"Harga menyentuh TP1 ({tp1:.2f}) lebih dulu setelah masuk Entry."}

    if entered:
        return {"status": "OPEN", "note": "Harga sudah masuk Entry, belum menyentuh SL atau TP1."}
    return {"status": "PENDING", "note": "Harga belum pernah kembali menyentuh area Entry."}

@app.get("/api/zones")
def analyze_zones(
    symbol: str = Query(DEFAULT_SYMBOL),
    tf: str = Query("M15"),
    max_sl_points: int = Query(5000, ge=100, le=500000),
):
    sym = symbol if symbol in SUPPORTED_SYMBOLS else DEFAULT_SYMBOL
    tf_key = resolve_tf_key(tf)
    cfg = TIMEFRAME_CONFIG[tf_key]
    ensure_mt5_connected(sym)

    rates = mt5.copy_rates_from_pos(sym, cfg["tf"], 0, BARS)
    if rates is None or len(rates) < 100:
        raise HTTPException(
            status_code=503,
            detail=f"Data candle {sym} ({tf_key}) belum cukup. Buka chart {sym} di MT5 sebentar lalu coba lagi.",
        )

    df = pd.DataFrame(rates)
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema100"] = df["close"].ewm(span=100, adjust=False).mean()
    df["atr14"] = calc_atr(df, 14)

    latest = df.iloc[-1]
    price = float(latest["close"])
    atr14 = float(latest["atr14"])
    ema50 = float(latest["ema50"])
    ema100 = float(latest["ema100"])
    structure_bias = "Bullish" if ema50 > ema100 else "Bearish"

    point = get_symbol_point(sym)
    tick_now = mt5.symbol_info_tick(sym)
    live_spread = float(max(0.0, tick_now.ask - tick_now.bid)) if tick_now is not None else point * 20
    htf_tf_list = MULTI_HTF_MAP.get(tf_key, [])
    htf_tf = htf_tf_list[0] if htf_tf_list else tf_key
    htf_zones: List[Dict[str, Any]] = []
    for h_tf in htf_tf_list:
        if h_tf in TIMEFRAME_CONFIG:
            htf_rates = mt5.copy_rates_from_pos(sym, TIMEFRAME_CONFIG[h_tf]["tf"], 0, 200)
            if htf_rates is not None and len(htf_rates) >= 60:
                htf_df = pd.DataFrame(htf_rates)
                htf_atr = float(calc_atr(htf_df, 14).iloc[-1])
                htf_zones.extend(_scan_raw_htf_zones(htf_df, price, htf_atr, h_tf))

    # Cek status berita merah dari cache lokal (tanpa memperlambat API zona)
    news_safe = True
    try:
        store_local = _load_news_store()
        b_alert = _find_banner_alert(store_local.get("calendar_events", []))
        if b_alert and b_alert.get("kind") == "upcoming":
            news_safe = False
    except Exception:
        pass

    detected = detect_entry_zones(
        df,
        price,
        atr14,
        structure_bias=structure_bias,
        point=point,
        max_sl_points=max_sl_points,
        source_tf=tf_key,
        htf_tf=htf_tf,
        htf_zones=htf_zones,
        spread=live_spread,
        news_safe=news_safe,
    )

    candles = [
        {
            "time": int(row["time"]),
            "open": round(float(row["open"]), 2),
            "high": round(float(row["high"]), 2),
            "low": round(float(row["low"]), 2),
            "close": round(float(row["close"]), 2),
        }
        for _, row in df.tail(300).iterrows()
    ]

    return {
        "mode": "zones",
        "timestamp": datetime.now().strftime("%d %b %Y, %H:%M"),
        "symbol": sym,
        "timeframe": tf_key,
        "tf": tf_key,
        "price": round(price, 2),
        "atr14": round(atr14, 2),
        "structure_bias": structure_bias,
        "max_sl_points": max_sl_points,
        "point": point,
        "buy_zones": detected["buy_zones"],
        "sell_zones": detected["sell_zones"],
        "candles": candles,
    }



@app.get("/health")
def health_check():
    return {"status": "ok", "mode": "cloud", "sources": {"BTCUSDm": "Binance", "XAUUSDm": "OANDA"}}
