import datetime as dt
from decimal import Decimal

from postgresqltop.util import (
    compact,
    fmt_bytes,
    fmt_ms,
    fmt_num,
    fmt_rate,
    fmt_secs,
    get,
    num,
    one_line,
    pretty,
    string,
    to_float,
    truncate,
)


def test_get_and_num():
    d = {"a": {"b": Decimal("1.5")}, "s": "x"}
    assert get(d, ["a", "b"]) == Decimal("1.5")
    assert num(d, ["a", "b"]) == 1.5
    assert num(d, ["a", "zz"]) == 0.0
    assert num(d, ["s"]) == 0.0
    assert string(d, ["s"]) == "x"
    assert string(d, ["nope"]) == ""
    assert to_float(True) == 1.0
    assert to_float("2") == 2.0


def test_compact_and_pretty():
    assert compact(b"\x01\xab") == "0x01AB"
    assert compact(Decimal("3")) == "3"
    assert compact(dt.datetime(2024, 1, 2, 3, 4, 5)) == "2024-01-02 03:04:05"
    text = pretty({"session_id": 55, "sql": "SELECT 1\r\nFROM t", "h": None})
    lines = text.splitlines()
    assert lines[0].startswith("session_id") and lines[0].endswith(": 55")
    assert "    SELECT 1" in lines and "    FROM t" in lines
    assert lines[-1].endswith(": NULL")


def test_formats():
    assert fmt_num(1234567) == "1.23M"
    assert fmt_num(12345) == "12.3k"
    assert fmt_rate(0) == "0"
    assert fmt_rate(3.14159) == "3.1"
    assert fmt_rate(1234.5) == "1235"
    assert fmt_bytes(2048) == "2.0K"
    assert fmt_secs(3.21) == "3.2s"
    assert fmt_secs(125) == "2m05s"
    assert fmt_secs(90061) == "1d01h"
    assert fmt_secs(-1) == "-"
    assert fmt_ms(1.234) == "1.23ms"
    assert fmt_ms(250) == "250ms"
    assert fmt_ms(65000) == "1m05s"
    assert truncate("abcdef", 4) == "abc…"
    assert one_line("SELECT a,\n   b\tFROM t") == "SELECT a, b FROM t"
