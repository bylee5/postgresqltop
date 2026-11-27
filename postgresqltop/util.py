"""쿼리 결과(dict)에서 값을 꺼내고, innotop처럼 숫자를
(짧고 읽기 쉽게) 포맷하는 도우미 함수들."""

from __future__ import annotations

import datetime as _dt
import decimal
import json
import math
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Optional


def get(doc: Any, path: Sequence[str]) -> Any:
    """중첩된 dict를 키 경로를 따라 탐색한다. 없으면 None."""
    cur = doc
    for p in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(p)
    return cur


def to_float(v: Any) -> Optional[float]:
    """숫자로 볼 수 있는 값을 float으로 변환한다 (psycopg의 Decimal 포함)."""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, decimal.Decimal):
        try:
            return float(v)
        except (ValueError, ArithmeticError):
            return None
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def opt_num(doc: Any, path: Sequence[str]) -> Optional[float]:
    return to_float(get(doc, path))


def num(doc: Any, path: Sequence[str]) -> float:
    """`path`의 숫자 값. 없으면 0."""
    v = opt_num(doc, path)
    return 0.0 if v is None else v


def string(doc: Any, path: Sequence[str]) -> str:
    """`path`의 값을 문자열로. 없으면 빈 문자열."""
    v = get(doc, path)
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return compact(v)


def _json_default(v: Any) -> Any:
    if isinstance(v, decimal.Decimal):
        f = float(v)
        return int(f) if f == int(f) else f
    if isinstance(v, (bytes, bytearray)):
        return "0x" + bytes(v).hex().upper()
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat(sep=" ") if isinstance(v, _dt.datetime) else v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    return str(v)


def compact(v: Any) -> str:
    """값을 한 줄짜리 문자열로 표현한다. 바이너리(sql_handle 등)는 0x… 16진수."""
    if isinstance(v, str):
        return v
    if isinstance(v, (bytes, bytearray)):
        return "0x" + bytes(v).hex().upper()
    if isinstance(v, (int, float, decimal.Decimal, _dt.datetime, _dt.date, uuid.UUID)):
        return str(_json_default(v)) if not isinstance(v, (int, float)) else str(v)
    try:
        return json.dumps(v, default=_json_default, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return repr(v)


def pretty(doc: Any) -> str:
    """상세 팝업용 여러 줄 텍스트. dict는 "key : value"로 정렬하고,
    여러 줄 문자열(SQL 문장 등)은 줄바꿈을 살려 들여쓴다."""
    if not isinstance(doc, Mapping):
        return compact(doc)
    keys = [str(k) for k in doc]
    w = min(32, max((len(k) for k in keys), default=0))
    lines = []
    for k, v in doc.items():
        if isinstance(v, Mapping):
            lines.append(f"{str(k):<{w}} :")
            lines.extend("    " + ln for ln in pretty(v).splitlines())
            continue
        text = "NULL" if v is None else compact(v)
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        if "\n" in text:
            lines.append(f"{str(k):<{w}} :")
            lines.extend("    " + ln for ln in text.split("\n"))
        else:
            lines.append(f"{str(k):<{w}} : {text}")
    return "\n".join(lines)


def one_line(s: str) -> str:
    """SQL 문장 같은 여러 줄 텍스트를 공백 하나로 이어 붙인 한 줄로."""
    return " ".join(s.split())


def truncate(s: str, max_len: int) -> str:
    """문자열을 최대 `max_len`자로 줄이고 말줄임표를 붙인다."""
    if len(s) <= max_len:
        return s
    return s[: max(0, max_len - 1)] + "…"


def disp(v: float) -> str:
    """정수 값이면 소수점 없이, 아니면 최소 자릿수로 표시한다 (0.0 → "0")."""
    if math.isfinite(v) and v == int(v):
        return str(int(v))
    return repr(v)


def _round_half_away(v: float) -> float:
    return math.copysign(math.floor(abs(v) + 0.5), v)


def fmt_num(v: float) -> str:
    """숫자 포맷: 1234567 -> "1.23M"."""
    a = abs(v)
    if a >= 1e12:
        return f"{v / 1e12:.2f}T"
    if a >= 1e9:
        return f"{v / 1e9:.2f}G"
    if a >= 1e6:
        return f"{v / 1e6:.2f}M"
    if a >= 1e4:
        return f"{v / 1e3:.1f}k"
    if (math.isfinite(v) and v == math.floor(v)) or a >= 100.0:
        return f"{v:.0f}"
    return f"{v:.1f}"


def fmt_rate(v: float) -> str:
    """초당 값: fmt_num과 같지만 작은 값은 항상 소수점을 보여준다."""
    if v == 0.0:
        return "0"
    if abs(v) < 100.0:
        return f"{v:.1f}"
    return fmt_num(_round_half_away(v))


_UNITS = ("B", "K", "M", "G", "T", "P")


def fmt_bytes(v: float) -> str:
    """바이트 포맷: 12.3M 등."""
    i = 0
    while abs(v) >= 1024.0 and i < len(_UNITS) - 1:
        v /= 1024.0
        i += 1
    if i == 0:
        return f"{v:.0f}B"
    return f"{v:.1f}{_UNITS[i]}"


def fmt_secs(s: float) -> str:
    """초 단위 시간 포맷: "3d04h", "5h12m", "12m03s", "4.2s"."""
    if s < 0 or not math.isfinite(s):
        return "-"
    t = int(s)
    d, h, m, sec = t // 86400, (t % 86400) // 3600, (t % 3600) // 60, t % 60
    if d > 0:
        return f"{d}d{h:02}h"
    if h > 0:
        return f"{h}h{m:02}m"
    if m > 0:
        return f"{m}m{sec:02}s"
    if s < 10.0:
        return f"{s:.1f}s"
    return f"{sec}s"


def fmt_ms(v: float) -> str:
    """밀리초 포맷: 작은 값은 소수점 둘째 자리, 큰 값은 초 단위로."""
    if v >= 10000.0:
        return fmt_secs(v / 1000.0)
    if v >= 100.0:
        return f"{v:.0f}ms"
    return f"{v:.2f}ms"


def fmt_pct(v: float) -> str:
    return f"{v:.1f}%"
