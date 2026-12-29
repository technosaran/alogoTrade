"""Typed, deterministic StrategyDSL rule parser and causal evaluator (zero eval/exec)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import json
from typing import Any

from backend.core.domain import MarketBar
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, to_decimal
from backend.research.indicators import (
    adx,
    atr,
    bollinger_bands,
    donchian_channel,
    ema,
    macd,
    rsi,
    sma,
    stochastic,
    supertrend,
)

DEFAULT_CUSTOM_DSL: dict[str, Any] = {
    "entry_logic": "AND",
    "entry_rules": [
        {"indicator": "ema", "op": "price_above", "period": 21},
        {"indicator": "rsi", "op": "<=", "period": 14, "threshold": "55"},
    ],
    "exit_logic": "OR",
    "exit_rules": [
        {"indicator": "supertrend", "op": "bearish", "period": 10, "multiplier": "3"},
        {"indicator": "rsi", "op": ">=", "period": 14, "threshold": "72"},
    ],
}

ALLOWED_LOGIC = frozenset({"AND", "OR"})
MAX_RULES_PER_SIDE = 8

_ALLOWED_OPS: dict[str, frozenset[str]] = {
    "rsi": frozenset({"<", "<=", ">", ">=", "cross_up", "cross_down"}),
    "ema": frozenset({"price_above", "price_below", "cross_up", "cross_down"}),
    "sma": frozenset({"price_above", "price_below", "cross_up", "cross_down"}),
    "macd": frozenset({"cross_up", "cross_down", "hist_pos", "hist_neg"}),
    "bollinger": frozenset(
        {"above_upper", "below_lower", "above_mid", "below_mid", "cross_up", "cross_down"}
    ),
    "supertrend": frozenset({"bullish", "bearish", "flip_bullish", "flip_bearish"}),
    "adx": frozenset({">", ">=", "<", "<=", "di_plus_above_minus", "di_minus_above_plus"}),
    "donchian": frozenset({"breakout_high", "breakout_low", "inside_channel"}),
    "stochastic": frozenset(
        {"k_above_d", "k_below_d", "cross_up", "cross_down", "k_below", "k_above"}
    ),
    "atr": frozenset({"pct_above", "pct_below"}),
}


def _req_int(rule: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    raw = rule.get(key, default)
    if isinstance(raw, bool):
        raise DomainValidationError(f"DSL rule field '{key}' must be an integer.")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise DomainValidationError(f"DSL rule field '{key}' must be an integer.") from exc
    if val < lo or val > hi:
        raise DomainValidationError(f"DSL rule '{key}' ({val}) must be in [{lo}, {hi}].")
    return val


def _req_dec(rule: dict[str, Any], key: str, default: str, lo: Decimal, hi: Decimal) -> Decimal:
    raw = rule.get(key, default)
    try:
        val = to_decimal(raw)
    except Exception as exc:
        raise DomainValidationError(f"DSL rule field '{key}' must be numeric: {exc}") from exc
    if val < lo or val > hi:
        raise DomainValidationError(f"DSL rule '{key}' ({val}) must be in [{lo}, {hi}].")
    return val


def _validate_rule(raw_rule: Any, side_label: str) -> dict[str, Any]:
    if not isinstance(raw_rule, dict):
        raise DomainValidationError(f"DSL {side_label} rule must be an object.")
    ind = str(raw_rule.get("indicator", "")).strip().lower()
    if ind not in _ALLOWED_OPS:
        raise DomainValidationError(
            f"Unsupported DSL indicator '{ind}'; expected one of {sorted(_ALLOWED_OPS)}."
        )
    op = str(raw_rule.get("op", "")).strip().lower()
    if op not in _ALLOWED_OPS[ind]:
        raise DomainValidationError(
            f"Unsupported op '{op}' for indicator '{ind}'; "
            f"expected one of {sorted(_ALLOWED_OPS[ind])}."
        )

    out: dict[str, Any] = {"indicator": ind, "op": op}
    if ind == "rsi":
        out["period"] = _req_int(raw_rule, "period", 14, 2, 100)
        out["threshold"] = str(_req_dec(raw_rule, "threshold", "50", Decimal("0"), Decimal("100")))
    elif ind in {"ema", "sma"}:
        out["period"] = _req_int(raw_rule, "period", 20, 2, 300)
    elif ind == "macd":
        fast_p = _req_int(raw_rule, "fast_period", 12, 2, 100)
        slow_p = _req_int(raw_rule, "slow_period", 26, 3, 200)
        if fast_p >= slow_p:
            raise DomainValidationError("DSL macd rule requires fast_period < slow_period.")
        out["fast_period"] = fast_p
        out["slow_period"] = slow_p
        out["signal_period"] = _req_int(raw_rule, "signal_period", 9, 2, 100)
    elif ind == "bollinger":
        out["period"] = _req_int(raw_rule, "period", 20, 2, 200)
        out["std_dev"] = str(_req_dec(raw_rule, "std_dev", "2", Decimal("0.5"), Decimal("5")))
        band = str(raw_rule.get("band", "mid")).strip().lower()
        if band not in {"upper", "mid", "lower"}:
            raise DomainValidationError("DSL bollinger 'band' must be upper, mid, or lower.")
        out["band"] = band
    elif ind == "supertrend":
        out["period"] = _req_int(raw_rule, "period", 10, 1, 100)
        out["multiplier"] = str(
            _req_dec(raw_rule, "multiplier", "3", Decimal("0.5"), Decimal("10"))
        )
    elif ind == "adx":
        out["period"] = _req_int(raw_rule, "period", 14, 2, 100)
        out["threshold"] = str(_req_dec(raw_rule, "threshold", "20", Decimal("0"), Decimal("100")))
    elif ind == "donchian":
        out["period"] = _req_int(raw_rule, "period", 20, 2, 200)
    elif ind == "stochastic":
        out["k_period"] = _req_int(raw_rule, "k_period", 14, 2, 100)
        out["d_period"] = _req_int(raw_rule, "d_period", 3, 1, 50)
        out["threshold"] = str(_req_dec(raw_rule, "threshold", "20", Decimal("0"), Decimal("100")))
    elif ind == "atr":
        out["period"] = _req_int(raw_rule, "period", 14, 1, 100)
        out["threshold"] = str(
            _req_dec(raw_rule, "threshold", "1.5", Decimal("0.01"), Decimal("50"))
        )
    return out


@dataclass(frozen=True, slots=True)
class ParsedStrategyDsl:
    """Validated StrategyDSL AST."""

    entry_logic: str
    entry_rules: tuple[dict[str, Any], ...]
    exit_logic: str
    exit_rules: tuple[dict[str, Any], ...]


def parse_strategy_dsl(raw_json_or_dict: str | dict[str, Any]) -> ParsedStrategyDsl:
    """Parse and validate StrategyDSL configuration strictly without eval/exec."""
    if isinstance(raw_json_or_dict, str):
        try:
            payload = json.loads(raw_json_or_dict)
        except ValueError as exc:
            raise DomainValidationError(f"Invalid StrategyDSL JSON: {exc}") from exc
    elif isinstance(raw_json_or_dict, dict):
        payload = raw_json_or_dict
    else:
        raise DomainValidationError("dsl_json must be a JSON string or mapping.")

    if not isinstance(payload, dict):
        raise DomainValidationError("StrategyDSL must be a JSON object.")

    allowed_top = {"entry_logic", "entry_rules", "exit_logic", "exit_rules"}
    unknown_top = set(payload) - allowed_top
    if unknown_top:
        raise DomainValidationError(f"Unknown StrategyDSL top-level keys: {sorted(unknown_top)}.")

    entry_logic = str(payload.get("entry_logic", "AND")).strip().upper()
    exit_logic = str(payload.get("exit_logic", "OR")).strip().upper()
    if entry_logic not in ALLOWED_LOGIC or exit_logic not in ALLOWED_LOGIC:
        raise DomainValidationError("entry_logic and exit_logic must be 'AND' or 'OR'.")

    raw_entry = payload.get("entry_rules")
    raw_exit = payload.get("exit_rules")
    if not isinstance(raw_entry, list) or not raw_entry or len(raw_entry) > MAX_RULES_PER_SIDE:
        raise DomainValidationError(
            f"entry_rules must be a non-empty list of 1..{MAX_RULES_PER_SIDE} rules."
        )
    if not isinstance(raw_exit, list) or not raw_exit or len(raw_exit) > MAX_RULES_PER_SIDE:
        raise DomainValidationError(
            f"exit_rules must be a non-empty list of 1..{MAX_RULES_PER_SIDE} rules."
        )

    entry_rules = tuple(_validate_rule(r, "entry") for r in raw_entry)
    exit_rules = tuple(_validate_rule(r, "exit") for r in raw_exit)
    return ParsedStrategyDsl(
        entry_logic=entry_logic,
        entry_rules=entry_rules,
        exit_logic=exit_logic,
        exit_rules=exit_rules,
    )


def _compare_threshold(val: Decimal, op: str, thresh: Decimal) -> bool:
    if op == "<":
        return val < thresh
    if op == "<=":
        return val <= thresh
    if op == ">":
        return val > thresh
    if op == ">=":
        return val >= thresh
    return False


def evaluate_dsl_rule(
    rule: dict[str, Any],
    bars: Sequence[MarketBar],
    closes: Sequence[Decimal],
) -> tuple[bool | None, str]:
    """Evaluate a single causal DSL rule at bar close `t`. Returns `(matched, summary)`."""
    if len(bars) < 2:
        return None, "warmup"

    ind = str(rule["indicator"])
    op = str(rule["op"])
    cur_px = closes[-1]
    prev_px = closes[-2]

    if ind == "rsi":
        series = rsi(closes, int(rule["period"]))
        cur, prev = series[-1], series[-2]
        thresh = Decimal(str(rule["threshold"]))
        if cur is None:
            return None, "rsi=warmup"
        if op in {"<", "<=", ">", ">="}:
            return _compare_threshold(cur, op, thresh), f"rsi={cur}{op}{thresh}"
        if prev is None:
            return None, "rsi=warmup"
        if op == "cross_up":
            return (prev <= thresh and cur > thresh), f"rsi={cur} cross_up {thresh}"
        return (prev >= thresh and cur < thresh), f"rsi={cur} cross_down {thresh}"

    if ind in {"ema", "sma"}:
        period = int(rule["period"])
        ma_series = ema(closes, period) if ind == "ema" else sma(closes, period)
        cur_ma, prev_ma = ma_series[-1], ma_series[-2]
        if cur_ma is None:
            return None, f"{ind}=warmup"
        if op == "price_above":
            return cur_px > cur_ma, f"close={cur_px}>{ind}{period}={cur_ma}"
        if op == "price_below":
            return cur_px < cur_ma, f"close={cur_px}<{ind}{period}={cur_ma}"
        if prev_ma is None:
            return None, f"{ind}=warmup"
        if op == "cross_up":
            return (prev_px <= prev_ma and cur_px > cur_ma), f"close cross_up {ind}{period}"
        return (prev_px >= prev_ma and cur_px < cur_ma), f"close cross_down {ind}{period}"

    if ind == "macd":
        ms = macd(
            closes,
            fast_period=int(rule["fast_period"]),
            slow_period=int(rule["slow_period"]),
            signal_period=int(rule["signal_period"]),
        )
        m_cur, m_prev = ms.macd_line[-1], ms.macd_line[-2]
        s_cur, s_prev = ms.signal_line[-1], ms.signal_line[-2]
        h_cur = ms.histogram[-1]
        if m_cur is None or s_cur is None or h_cur is None:
            return None, "macd=warmup"
        if op == "hist_pos":
            return h_cur > ZERO, f"macd_hist={h_cur}>0"
        if op == "hist_neg":
            return h_cur < ZERO, f"macd_hist={h_cur}<0"
        if m_prev is None or s_prev is None:
            return None, "macd=warmup"
        if op == "cross_up":
            return (m_prev <= s_prev and m_cur > s_cur), "macd cross_up sig"
        return (m_prev >= s_prev and m_cur < s_cur), "macd cross_down sig"

    if ind == "bollinger":
        bb = bollinger_bands(
            closes, period=int(rule["period"]), std_dev=Decimal(str(rule["std_dev"]))
        )
        u_cur, m_cur, l_cur = bb.upper[-1], bb.middle[-1], bb.lower[-1]
        if u_cur is None or m_cur is None or l_cur is None:
            return None, "bb=warmup"
        if op == "above_upper":
            return cur_px > u_cur, f"close>{u_cur}"
        if op == "below_lower":
            return cur_px < l_cur, f"close<{l_cur}"
        if op == "above_mid":
            return cur_px > m_cur, f"close>{m_cur}"
        if op == "below_mid":
            return cur_px < m_cur, f"close<{m_cur}"
        band_key = str(rule.get("band", "mid"))
        band_series = (
            bb.upper if band_key == "upper" else (bb.lower if band_key == "lower" else bb.middle)
        )
        b_cur, b_prev = band_series[-1], band_series[-2]
        if b_cur is None or b_prev is None:
            return None, "bb=warmup"
        if op == "cross_up":
            return (prev_px <= b_prev and cur_px > b_cur), f"close cross_up bb.{band_key}"
        return (prev_px >= b_prev and cur_px < b_cur), f"close cross_down bb.{band_key}"

    if ind == "supertrend":
        st = supertrend(
            bars, period=int(rule["period"]), multiplier=Decimal(str(rule["multiplier"]))
        )
        d_cur, d_prev = st.direction[-1], st.direction[-2]
        if d_cur is None:
            return None, "supertrend=warmup"
        one = Decimal("1")
        neg_one = Decimal("-1")
        if op == "bullish":
            return d_cur == one, f"supertrend_dir={d_cur}"
        if op == "bearish":
            return d_cur == neg_one, f"supertrend_dir={d_cur}"
        if d_prev is None:
            return None, "supertrend=warmup"
        if op == "flip_bullish":
            return (d_prev == neg_one and d_cur == one), "supertrend flip_bullish"
        return (d_prev == one and d_cur == neg_one), "supertrend flip_bearish"

    if ind == "adx":
        ax = adx(bars, period=int(rule["period"]))
        a_cur, p_cur, m_cur = ax.adx[-1], ax.plus_di[-1], ax.minus_di[-1]
        if a_cur is None or p_cur is None or m_cur is None:
            return None, "adx=warmup"
        thresh = Decimal(str(rule["threshold"]))
        if op == "di_plus_above_minus":
            return p_cur > m_cur, f"+DI={p_cur}>-DI={m_cur}"
        if op == "di_minus_above_plus":
            return m_cur > p_cur, f"-DI={m_cur}>+DI={p_cur}"
        return _compare_threshold(a_cur, op, thresh), f"adx={a_cur}{op}{thresh}"

    if ind == "donchian":
        dc = donchian_channel(bars, period=int(rule["period"]))
        u_cur, l_cur = dc.upper[-1], dc.lower[-1]
        u_prev, l_prev = dc.upper[-2], dc.lower[-2]
        if u_cur is None or l_cur is None:
            return None, "donchian=warmup"
        if op == "inside_channel":
            return (l_cur <= cur_px <= u_cur), f"close in [{l_cur},{u_cur}]"
        if u_prev is None or l_prev is None:
            return None, "donchian=warmup"
        if op == "breakout_high":
            return cur_px > u_prev, f"close={cur_px}>dc_prev_hi={u_prev}"
        return cur_px < l_prev, f"close={cur_px}<dc_prev_lo={l_prev}"

    if ind == "stochastic":
        sk = stochastic(bars, k_period=int(rule["k_period"]), d_period=int(rule["d_period"]))
        k_cur, k_prev = sk.k_line[-1], sk.k_line[-2]
        d_cur, d_prev = sk.d_line[-1], sk.d_line[-2]
        if k_cur is None or d_cur is None:
            return None, "stoch=warmup"
        thresh = Decimal(str(rule["threshold"]))
        if op == "k_below":
            return k_cur < thresh, f"%K={k_cur}<{thresh}"
        if op == "k_above":
            return k_cur > thresh, f"%K={k_cur}>{thresh}"
        if op == "k_above_d":
            return k_cur > d_cur, f"%K={k_cur}>%D={d_cur}"
        if op == "k_below_d":
            return k_cur < d_cur, f"%K={k_cur}<%D={d_cur}"
        if k_prev is None or d_prev is None:
            return None, "stoch=warmup"
        if op == "cross_up":
            return (k_prev <= d_prev and k_cur > d_cur), "%K cross_up %D"
        return (k_prev >= d_prev and k_cur < d_cur), "%K cross_down %D"

    # atr pct_above / pct_below
    atr_series = atr(bars, period=int(rule["period"]))
    atr_cur = atr_series[-1]
    if atr_cur is None or cur_px <= ZERO:
        return None, "atr=warmup"
    atr_pct = (atr_cur / cur_px) * Decimal("100")
    thresh = Decimal(str(rule["threshold"]))
    if op == "pct_above":
        return atr_pct > thresh, f"atr_pct={atr_pct:.2f}%>{thresh}%"
    return atr_pct < thresh, f"atr_pct={atr_pct:.2f}%<{thresh}%"
