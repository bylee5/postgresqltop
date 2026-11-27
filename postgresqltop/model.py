"""데이터 모델: 화면 모드, 그리고 통계 뷰 조회 결과(행 dict)를 타입이 있는 구조로 다룬다.

경과 시간은 모두 SQL에서 `extract(epoch FROM clock_timestamp() - ...)`로 계산해
초 단위 숫자로 받는다 (시간대·시계 차이 문제가 없다)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from .util import num, one_line, opt_num, string, truncate

APP_NAME = "postgresqltop"


class Mode(Enum):
    """화면 모드. innotop과 똑같이 대문자 키로 선택한다."""

    QUERIES = "Q"  # 실행 중인 쿼리 (pg_stat_activity) — innotop의 "Query List"
    TRANSACTIONS = "T"  # 열린 트랜잭션 (idle in transaction, prepared 포함) — "InnoDB Txns"
    LOCKS = "L"  # 블로킹 체인과 락 대기 — "Locks"
    WAITS = "W"  # 대기 이벤트 표본 (wait_event) — "Command Summary"
    STATUS = "S"  # 갱신마다 주요 지표를 한 줄씩 — "Variables & Status"
    BUFFERS = "B"  # 버퍼 / 체크포인트 / WAL — "InnoDB Buffers"
    REPLICATION = "R"  # 스트리밍 복제, 슬롯 — "Replication Status"
    IO = "I"  # 테이블별 I/O와 활동 (pg_stat_user_tables) — "InnoDB I/O"
    STATEMENTS = "P"  # pg_stat_statements 상위 쿼리
    DATABASES = "D"  # 데이터베이스 크기·트랜잭션·XID 나이
    VACUUM = "V"  # vacuum 진행, dead tuple, wraparound
    OVERVIEW = "A"  # 모든 서버를 한 줄씩 요약

    @property
    def key(self) -> str:
        return self.value

    @property
    def title(self) -> str:
        return _TITLES[self]

    @property
    def uses_sessions(self) -> bool:
        """세션 목록을 데이터 소스로 쓰는 모드 (모드를 바꾸면 목록을 비운다)."""
        return self in (Mode.QUERIES, Mode.TRANSACTIONS, Mode.LOCKS)

    @classmethod
    def from_key(cls, c: str) -> Optional["Mode"]:
        if len(c) != 1:
            return None
        c = c.upper()
        for m in cls:
            if m.value == c:
                return m
        return None


_TITLES = {
    Mode.QUERIES: "Query List",
    Mode.TRANSACTIONS: "Transactions",
    Mode.LOCKS: "Blocking & Lock Waits",
    Mode.WAITS: "Wait Events (sampled)",
    Mode.STATUS: "Status Over Time",
    Mode.BUFFERS: "Buffers, Checkpoints & WAL",
    Mode.REPLICATION: "Replication",
    Mode.IO: "Table I/O & Activity",
    Mode.STATEMENTS: "Top Statements (pg_stat_statements)",
    Mode.DATABASES: "Databases",
    Mode.VACUUM: "Vacuum & Wraparound",
    Mode.OVERVIEW: "All Servers",
}


def opt_secs(d: Mapping, key: str) -> Optional[float]:
    v = opt_num(d, [key])
    return None if v is None else max(0.0, v)


# --- 세션 (Q, L 모드) --------------------------------------------------------------


@dataclass
class Session:
    """pg_stat_activity의 백엔드 하나."""

    pid: int = 0
    state: str = ""  # active / idle / idle in transaction / … (백그라운드 프로세스는 "")
    active: bool = False
    secs: float = 0.0  # 실행 중이면 쿼리 경과 시간, 아니면 상태가 바뀐 뒤 경과 시간
    xact_secs: Optional[float] = None
    backend_type: str = ""
    db: str = ""
    user: str = ""
    app: str = ""
    client: str = ""
    wait_type: str = ""
    wait_event: str = ""
    blockers: List[int] = field(default_factory=list)
    lock_type: str = ""
    lock_mode: str = ""
    lock_target: str = ""
    xmin_age: Optional[float] = None
    text: str = ""  # 쿼리 (한 줄)
    raw: dict = field(default_factory=dict)

    @property
    def blocked_by(self) -> int:
        return self.blockers[0] if self.blockers else 0

    @property
    def wait(self) -> str:
        if self.wait_type and self.wait_event:
            return f"{self.wait_type}:{self.wait_event}"
        return self.wait_type or self.wait_event

    @property
    def is_client(self) -> bool:
        return self.backend_type in ("", "client backend")

    @classmethod
    def from_row(cls, d: Mapping) -> "Session":
        state = string(d, ["state"])
        active = state == "active"
        secs = opt_secs(d, "query_secs") if active else opt_secs(d, "state_secs")
        blockers = d.get("blockers") or []
        client = string(d, ["client_addr"]) or string(d, ["client_hostname"])
        if not client and d.get("client_port") == -1:
            client = "local"
        return cls(
            pid=int(num(d, ["pid"])),
            state=state,
            active=active,
            secs=secs or 0.0,
            xact_secs=opt_secs(d, "xact_secs"),
            backend_type=string(d, ["backend_type"]),
            db=string(d, ["datname"]),
            user=string(d, ["usename"]),
            app=string(d, ["application_name"]),
            client=client,
            wait_type=string(d, ["wait_event_type"]),
            wait_event=string(d, ["wait_event"]),
            blockers=[int(x) for x in blockers if x],
            lock_type=string(d, ["lock_type"]),
            lock_mode=string(d, ["lock_mode"]),
            lock_target=string(d, ["lock_target"]),
            xmin_age=opt_num(d, ["xmin_age"]),
            text=truncate(one_line(string(d, ["query"])), 2000),
            raw=dict(d),
        )

    def is_background(self) -> bool:
        """사용자 작업이 아닌 항목 (idle 세션, 백그라운드 프로세스, 다른 postgresqltop).
        innotop이 Sleep 스레드를 숨기듯 기본으로 숨긴다. idle in transaction은 보여 준다."""
        if self.app == APP_NAME:
            return True
        if not self.is_client:
            return True
        return self.state in ("", "idle", "disabled")


@dataclass
class Blocking:
    """블로킹 체인에서 세션 하나의 위치."""

    session: Session
    depth: int = 0  # 0 = 체인의 머리(다른 세션을 막고 있지만 자신은 막히지 않음)
    head: int = 0
    blocking: int = 0  # 이 세션 뒤에 (직간접으로) 막혀 있는 세션 수


def blocking_chains(sessions: List[Session]) -> List[Blocking]:
    """세션 목록을 블로킹 트리 순서(머리 → 막힌 세션들, 깊이 우선)로 정렬한다.
    세션이 여러 세션에 막혀 있으면 (pg_blocking_pids) 첫 번째 아래에 둔다.
    순환(교착 상태가 아직 감지되지 않은 순간 등)이 있어도 끝난다."""
    by_id = {s.pid: s for s in sessions}
    children: Dict[int, List[int]] = {}
    for s in sessions:
        b = s.blocked_by
        if b and b != s.pid:
            children.setdefault(b, []).append(s.pid)

    def count(pid: int, seen: set) -> int:
        total = 0
        for c in children.get(pid, []):
            if c not in seen:
                seen.add(c)
                total += 1 + count(c, seen)
        return total

    heads = [
        s.pid
        for s in sessions
        if (not s.blocked_by or s.blocked_by not in by_id or s.blocked_by == s.pid)
        and s.pid in children
    ]
    out: List[Blocking] = []
    placed: set = set()

    def walk(pid: int, depth: int, head: int) -> None:
        if pid in placed or pid not in by_id:
            return
        placed.add(pid)
        out.append(Blocking(by_id[pid], depth, head, count(pid, {pid})))
        # 더 많이 막고 있는 세션, 더 오래 기다린 세션부터
        kids = [c for c in children.get(pid, []) if c in by_id]
        for c in sorted(kids, key=lambda x: (-count(x, {x}), -by_id[x].secs, x)):
            walk(c, depth + 1, head)

    for h in sorted(heads, key=lambda x: -count(x, {x})):
        walk(h, 0, h)
    # 머리를 못 찾은 나머지 (순환 등)
    for s in sessions:
        if s.pid not in placed:
            walk(s.pid, 0 if not s.blocked_by else 1, s.blocked_by or s.pid)
    return out


# --- 트랜잭션 (T 모드) ------------------------------------------------------------


@dataclass
class Txn:
    pid: int = 0
    state: str = ""
    prepared: bool = False  # 2PC (PREPARE TRANSACTION)로 남아 있는 트랜잭션
    gid: str = ""
    open_secs: float = 0.0
    idle_secs: Optional[float] = None  # idle in transaction 이면 마지막 쿼리 이후 경과 시간
    xid: str = ""
    xmin_age: Optional[float] = None
    backend_type: str = ""
    db: str = ""
    user: str = ""
    app: str = ""
    client: str = ""
    wait: str = ""
    text: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def idle(self) -> bool:
        return self.state.startswith("idle in transaction")

    @classmethod
    def from_row(cls, d: Mapping) -> "Txn":
        state = string(d, ["state"])
        we = ":".join(x for x in (string(d, ["wait_event_type"]), string(d, ["wait_event"])) if x)
        return cls(
            pid=int(num(d, ["pid"])),
            state=state,
            prepared=bool(d.get("prepared")),
            gid=string(d, ["gid"]),
            open_secs=opt_secs(d, "xact_secs") or 0.0,
            idle_secs=opt_secs(d, "state_secs") if state.startswith("idle in transaction") else None,
            xid=string(d, ["backend_xid"]),
            xmin_age=opt_num(d, ["xmin_age"]),
            backend_type=string(d, ["backend_type"]),
            db=string(d, ["datname"]),
            user=string(d, ["usename"]),
            app=string(d, ["application_name"]),
            client=string(d, ["client_addr"]),
            wait=we,
            text=truncate(one_line(string(d, ["query"])), 2000),
            raw=dict(d),
        )


# --- 대기 이벤트 (W 모드) -----------------------------------------------------------

# PostgreSQL에는 누적 대기 통계가 없으므로 매 갱신마다 pg_stat_activity를 표본 추출한다.
# 키는 "wait_event_type:wait_event", 대기 중이 아닌 실행 중 백엔드는 "CPU".
CPU = "CPU"


def wait_type_of(key: str) -> str:
    return key.split(":", 1)[0] if ":" in key else key


def wait_event_of(key: str) -> str:
    return key.split(":", 1)[1] if ":" in key else ""


# --- 테이블 I/O (I 모드) -----------------------------------------------------------

_TABLE_COUNTERS = (
    "seq_scan", "seq_tup_read", "idx_scan", "idx_tup_fetch", "n_tup_ins", "n_tup_upd",
    "n_tup_del", "n_tup_hot_upd", "heap_blks_read", "heap_blks_hit", "idx_blks_read",
    "idx_blks_hit", "toast_blks_read", "toast_blks_hit",
)


@dataclass
class TableRaw:
    """pg_stat_user_tables + pg_statio_user_tables의 테이블 하나 누적 카운터."""

    relid: int = 0
    name: str = ""
    live: float = 0.0
    dead: float = 0.0
    c: Dict[str, float] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, d: Mapping) -> "TableRaw":
        return cls(
            relid=int(num(d, ["relid"])),
            name=string(d, ["name"]),
            live=num(d, ["n_live_tup"]),
            dead=num(d, ["n_dead_tup"]),
            c={k: num(d, [k]) for k in _TABLE_COUNTERS},
            raw=dict(d),
        )


@dataclass
class TableRate:
    t: TableRaw
    r: Dict[str, float] = field(default_factory=dict)  # 카운터별 초당 값

    def get(self, k: str) -> float:
        return self.r.get(k, 0.0)

    def blks_read(self) -> float:
        return self.get("heap_blks_read") + self.get("idx_blks_read") + self.get("toast_blks_read")

    def blks_hit(self) -> float:
        return self.get("heap_blks_hit") + self.get("idx_blks_hit") + self.get("toast_blks_hit")

    def activity(self) -> float:
        return (
            self.get("seq_tup_read") + self.get("idx_tup_fetch") + self.get("n_tup_ins")
            + self.get("n_tup_upd") + self.get("n_tup_del") + self.blks_read() + self.blks_hit()
        )


def table_rates(cur: Dict[int, TableRaw], prev: Dict[int, TableRaw], dt: float) -> List[TableRate]:
    dt = max(dt, 1e-3)
    out = []
    for k, c in cur.items():
        p = prev.get(k) or c
        out.append(TableRate(c, {n: max(0.0, v - p.c.get(n, v)) / dt for n, v in c.c.items()}))
    out.sort(key=lambda x: (-x.activity(), x.t.name))
    return out


# --- pg_stat_statements (P 모드) ---------------------------------------------------


@dataclass
class QueryRaw:
    """pg_stat_statements의 (db, user, queryid) 하나 누적값."""

    key: str = ""
    calls: float = 0.0
    total_ms: float = 0.0
    rows: float = 0.0
    blks_hit: float = 0.0
    blks_read: float = 0.0
    temp_written: float = 0.0
    db: str = ""
    user: str = ""
    text: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, d: Mapping) -> "QueryRaw":
        return cls(
            key=f"{string(d, ['dbid'])}/{string(d, ['userid'])}/{string(d, ['queryid'])}",
            calls=num(d, ["calls"]),
            total_ms=num(d, ["total_ms"]),
            rows=num(d, ["rows"]),
            blks_hit=num(d, ["shared_blks_hit"]),
            blks_read=num(d, ["shared_blks_read"]),
            temp_written=num(d, ["temp_blks_written"]),
            db=string(d, ["datname"]),
            user=string(d, ["rolname"]),
            text=truncate(one_line(string(d, ["query"])), 2000),
            raw=dict(d),
        )


@dataclass
class QueryRate:
    q: QueryRaw
    calls: float = 0.0  # 초당
    time_ms: float = 0.0  # 초당 실행 시간 ms (1000 = 백엔드 1개가 계속 일함)
    rows: float = 0.0
    blks_read: float = 0.0


def query_rates(cur: Dict[str, QueryRaw], prev: Dict[str, QueryRaw], dt: float) -> List[QueryRate]:
    dt = max(dt, 1e-3)

    def r(c: float, p: float) -> float:
        # pg_stat_statements_reset() 또는 항목이 밀려나면 누적값이 줄 수 있다 → 0으로 본다.
        return max(0.0, c - p) / dt

    out = []
    for k, c in cur.items():
        p = prev.get(k) or c
        out.append(
            QueryRate(
                q=c,
                calls=r(c.calls, p.calls),
                time_ms=r(c.total_ms, p.total_ms),
                rows=r(c.rows, p.rows),
                blks_read=r(c.blks_read, p.blks_read),
            )
        )
    out.sort(key=lambda x: (-x.time_ms, -x.q.total_ms))
    return out


# --- 복제 (R 모드) -----------------------------------------------------------------


@dataclass
class ReplRow:
    """복제 화면의 한 줄: 하위 복제본(replica), 복제 슬롯(slot), 또는 WAL 수신기(receiver)."""

    kind: str = ""
    name: str = ""
    addr: str = ""
    state: str = ""
    sync: str = ""
    sent_bytes: Optional[float] = None  # 현재 WAL 위치보다 뒤처진 바이트
    write_bytes: Optional[float] = None
    flush_bytes: Optional[float] = None
    replay_bytes: Optional[float] = None
    write_lag: Optional[float] = None  # 초
    flush_lag: Optional[float] = None
    replay_lag: Optional[float] = None
    retained: Optional[float] = None  # 슬롯이 붙잡고 있는 WAL 바이트
    active: bool = True
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, kind: str, d: Mapping) -> "ReplRow":
        active = d.get("active")
        return cls(
            kind=kind,
            name=string(d, ["name"]),
            addr=string(d, ["addr"]),
            state=string(d, ["state"]),
            sync=string(d, ["sync"]),
            sent_bytes=opt_num(d, ["sent_bytes"]),
            write_bytes=opt_num(d, ["write_bytes"]),
            flush_bytes=opt_num(d, ["flush_bytes"]),
            replay_bytes=opt_num(d, ["replay_bytes"]),
            write_lag=opt_num(d, ["write_lag"]),
            flush_lag=opt_num(d, ["flush_lag"]),
            replay_lag=opt_num(d, ["replay_lag"]),
            retained=opt_num(d, ["retained"]),
            active=True if active is None else bool(active),
            raw=dict(d),
        )


@dataclass
class ReplStatus:
    role: str = ""  # primary / standby
    rows: List[ReplRow] = field(default_factory=list)
    error: Optional[str] = None


# --- 데이터베이스 (D 모드) ---------------------------------------------------------

_DB_COUNTERS = (
    "xact_commit", "xact_rollback", "blks_read", "blks_hit", "tup_returned", "tup_fetched",
    "tup_inserted", "tup_updated", "tup_deleted", "temp_files", "temp_bytes", "deadlocks",
    "conflicts",
)


@dataclass
class DbRaw:
    name: str = ""
    oid: int = 0
    backends: float = 0.0
    conn_limit: int = -1
    allow_conn: bool = True
    template: bool = False
    size: Optional[float] = None
    xid_age: float = 0.0
    c: Dict[str, float] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_row(cls, d: Mapping) -> "DbRaw":
        return cls(
            name=string(d, ["datname"]),
            oid=int(num(d, ["oid"])),
            backends=num(d, ["numbackends"]),
            conn_limit=int(num(d, ["datconnlimit"])),
            allow_conn=bool(d.get("datallowconn", True)),
            template=bool(d.get("datistemplate", False)),
            size=opt_num(d, ["size"]),
            xid_age=num(d, ["xid_age"]),
            c={k: num(d, [k]) for k in _DB_COUNTERS},
            raw=dict(d),
        )


@dataclass
class DbRate:
    d: DbRaw
    r: Dict[str, float] = field(default_factory=dict)

    def get(self, k: str) -> float:
        return self.r.get(k, 0.0)

    def tps(self) -> float:
        return self.get("xact_commit") + self.get("xact_rollback")


def db_rates(cur: Dict[int, DbRaw], prev: Dict[int, DbRaw], dt: float) -> List[DbRate]:
    dt = max(dt, 1e-3)
    out = []
    for k, c in cur.items():
        p = prev.get(k) or c
        out.append(DbRate(c, {n: max(0.0, v - p.c.get(n, v)) / dt for n, v in c.c.items()}))
    out.sort(key=lambda x: (-(x.d.size or 0.0), x.d.name))
    return out


# --- vacuum (V 모드) ---------------------------------------------------------------


@dataclass
class VacTable:
    relid: int = 0
    name: str = ""
    live: float = 0.0
    dead: float = 0.0
    mod_since_analyze: float = 0.0
    size: Optional[float] = None
    xid_age: float = 0.0
    last_vacuum: Optional[float] = None  # 초 전 (수동, 자동 중 최근)
    last_analyze: Optional[float] = None
    autovacuum_count: float = 0.0
    vac_pid: int = 0
    vac_phase: str = ""
    vac_pct: Optional[float] = None
    vac_secs: Optional[float] = None
    vac_auto: bool = False
    raw: dict = field(default_factory=dict)

    @property
    def dead_pct(self) -> float:
        total = self.live + self.dead
        return self.dead / total * 100.0 if total > 0 else 0.0

    @classmethod
    def from_row(cls, d: Mapping) -> "VacTable":
        def latest(*keys: str) -> Optional[float]:
            vals = [v for v in (opt_secs(d, k) for k in keys) if v is not None]
            return min(vals) if vals else None

        total = num(d, ["heap_blks_total"])
        scanned = num(d, ["heap_blks_scanned"])
        pid = int(num(d, ["vac_pid"]))
        return cls(
            relid=int(num(d, ["relid"])),
            name=string(d, ["name"]),
            live=num(d, ["n_live_tup"]),
            dead=num(d, ["n_dead_tup"]),
            mod_since_analyze=num(d, ["n_mod_since_analyze"]),
            size=opt_num(d, ["size"]),
            xid_age=num(d, ["xid_age"]),
            last_vacuum=latest("last_vacuum_secs", "last_autovacuum_secs"),
            last_analyze=latest("last_analyze_secs", "last_autoanalyze_secs"),
            autovacuum_count=num(d, ["autovacuum_count"]),
            vac_pid=pid,
            vac_phase=string(d, ["phase"]),
            vac_pct=(scanned / total * 100.0 if total > 0 else 0.0) if pid else None,
            vac_secs=opt_secs(d, "vac_secs"),
            vac_auto=string(d, ["vac_backend"]) == "autovacuum worker",
            raw=dict(d),
        )
