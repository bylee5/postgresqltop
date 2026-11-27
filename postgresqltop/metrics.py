"""서버 상태 샘플(collector가 만드는 dict)에서 파생된 지표:
특정 시점의 게이지 값과 연속된 두 샘플로 계산한 초당 변화율.

상태 샘플의 구조 (collector.Collector.server_status, STATUS 쿼리 한 번의 결과):

    {
      "version_num", "version", "now" (epoch 초, 서버 시계), "start_time" (epoch 초),
      "in_recovery", "max_connections", "shared_buffers" (바이트), "block_size",
      "cluster_name", "server_addr", "port", "dbname", "wal_lsn" (WAL 위치, 바이트),
      "max_xid_age", "freeze_max_age", "lock_waits", "replay_delay", "receiver",
      "db":   {commits, rollbacks, blks_read, blks_hit, tup_*, temp_files, temp_bytes,
               deadlocks, conflicts, blk_read_time, blk_write_time},     # pg_stat_database 합계
      "act":  {client, active, idle, idle_in_txn, lock_waiting, autovacuum, total,
               longest_xact, longest_query, oldest_xmin_age},           # pg_stat_activity
      "waits": {"wait_event_type:wait_event" 또는 "CPU": 백엔드 수},     # 지금 이 순간의 표본
      "bgw":  {ckpt_timed, ckpt_req, buf_ckpt, buf_clean, maxwritten_clean, buf_backend,
               buf_alloc, ckpt_write_ms, ckpt_sync_ms},                 # bgwriter / checkpointer
      "walstat": {wal_records, wal_fpi, wal_buffers_full} 또는 None,     # pg_stat_wal (14+)
      "repl": {replicas, max_replay_lag, max_replay_bytes},
      "slots": {slots, inactive, max_retained},
    }
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Dict, Optional

from .util import get, num, opt_num, string

# Rates 필드 이름 → 상태 샘플 경로
RATE_PATHS = {
    "commits": ("db", "commits"),
    "rollbacks": ("db", "rollbacks"),
    "blks_read": ("db", "blks_read"),
    "blks_hit": ("db", "blks_hit"),
    "tup_returned": ("db", "tup_returned"),
    "tup_fetched": ("db", "tup_fetched"),
    "tup_inserted": ("db", "tup_inserted"),
    "tup_updated": ("db", "tup_updated"),
    "tup_deleted": ("db", "tup_deleted"),
    "temp_files": ("db", "temp_files"),
    "temp_bytes": ("db", "temp_bytes"),
    "deadlocks": ("db", "deadlocks"),
    "conflicts": ("db", "conflicts"),
    "blk_read_ms": ("db", "blk_read_time"),
    "blk_write_ms": ("db", "blk_write_time"),
    "ckpt_timed": ("bgw", "ckpt_timed"),
    "ckpt_req": ("bgw", "ckpt_req"),
    "buf_ckpt": ("bgw", "buf_ckpt"),
    "buf_clean": ("bgw", "buf_clean"),
    "maxwritten_clean": ("bgw", "maxwritten_clean"),
    "buf_backend": ("bgw", "buf_backend"),
    "buf_alloc": ("bgw", "buf_alloc"),
    "ckpt_write_ms": ("bgw", "ckpt_write_ms"),
    "ckpt_sync_ms": ("bgw", "ckpt_sync_ms"),
    "wal_records": ("walstat", "wal_records"),
    "wal_fpi": ("walstat", "wal_fpi"),
    "wal_buffers_full": ("walstat", "wal_buffers_full"),
}


def version_name(s: Mapping) -> str:
    """"16.4 (Debian 16.4-1.pgdg120+1)" → "16.4"."""
    v = string(s, ["version"]).split(" ")[0]
    if v:
        return v
    n = int(num(s, ["version_num"]))
    return f"{n // 10000}.{n % 10000}" if n else "?"


def pct(part: float, whole: float) -> float:
    return part / whole * 100.0 if whole > 0 else 0.0


@dataclass
class Gauges:
    """상태 샘플 하나에서 얻는 특정 시점의 값."""

    host: str = ""
    version: str = ""
    role: str = ""  # primary / standby
    uptime: float = 0.0
    max_conns: float = 0.0
    conns: float = 0.0  # 클라이언트 백엔드
    total_backends: float = 0.0
    active: float = 0.0
    idle: float = 0.0
    idle_in_txn: float = 0.0
    lock_waiting: float = 0.0
    lock_waits: float = 0.0  # 승인되지 않은 락 요청 수 (pg_locks)
    autovacuum: float = 0.0
    longest_xact: float = 0.0
    longest_query: float = 0.0
    oldest_xmin_age: float = 0.0
    max_xid_age: float = 0.0
    freeze_max_age: float = 0.0
    shared_buffers: float = 0.0
    block_size: float = 8192.0
    hit_ratio: float = 0.0  # 통계 초기화 이후 누적
    replicas: float = 0.0
    replica_lag: Optional[float] = None  # 프라이머리: 가장 느린 복제본의 replay_lag (초)
    replica_lag_bytes: Optional[float] = None
    replay_delay: Optional[float] = None  # 스탠바이: 마지막으로 재생한 트랜잭션 이후 경과
    receiver: str = ""
    slots: float = 0.0
    slots_inactive: float = 0.0
    slot_retained: Optional[float] = None

    @classmethod
    def from_status(cls, s: Mapping) -> "Gauges":
        standby = bool(get(s, ["in_recovery"]))
        host = string(s, ["cluster_name"]) or string(s, ["server_addr"]).split("/")[0]
        port = int(num(s, ["port"]))
        if host and port:
            host = f"{host}:{port}"
        read, hit = num(s, ["db", "blks_read"]), num(s, ["db", "blks_hit"])
        return cls(
            host=host,
            version=version_name(s),
            role="standby" if standby else "primary",
            uptime=max(0.0, num(s, ["now"]) - num(s, ["start_time"])),
            max_conns=num(s, ["max_connections"]),
            conns=num(s, ["act", "client"]),
            total_backends=num(s, ["act", "total"]),
            active=num(s, ["act", "active"]),
            idle=num(s, ["act", "idle"]),
            idle_in_txn=num(s, ["act", "idle_in_txn"]),
            lock_waiting=num(s, ["act", "lock_waiting"]),
            lock_waits=num(s, ["lock_waits"]),
            autovacuum=num(s, ["act", "autovacuum"]),
            longest_xact=num(s, ["act", "longest_xact"]),
            longest_query=num(s, ["act", "longest_query"]),
            oldest_xmin_age=num(s, ["act", "oldest_xmin_age"]),
            max_xid_age=num(s, ["max_xid_age"]),
            freeze_max_age=num(s, ["freeze_max_age"]),
            shared_buffers=num(s, ["shared_buffers"]),
            block_size=num(s, ["block_size"]) or 8192.0,
            hit_ratio=pct(hit, read + hit),
            replicas=num(s, ["repl", "replicas"]),
            replica_lag=opt_num(s, ["repl", "max_replay_lag"]),
            replica_lag_bytes=opt_num(s, ["repl", "max_replay_bytes"]),
            replay_delay=opt_num(s, ["replay_delay"]) if standby else None,
            receiver=string(s, ["receiver"]),
            slots=num(s, ["slots", "slots"]),
            slots_inactive=num(s, ["slots", "inactive"]),
            slot_retained=opt_num(s, ["slots", "max_retained"]),
        )

    def conn_pct(self) -> float:
        return pct(self.total_backends, self.max_conns)

    def xid_pct(self) -> float:
        """가장 오래된 datfrozenxid 나이: wraparound(약 21억)까지의 비율."""
        return pct(self.max_xid_age, 2_147_483_647.0)

    def lag(self) -> Optional[float]:
        """역할에 맞는 복제 지연 (초): 스탠바이는 자신의 재생 지연, 프라이머리는 가장 느린 복제본."""
        return self.replay_delay if self.role == "standby" else self.replica_lag


def interval_secs(cur: Mapping, prev: Mapping) -> Optional[float]:
    """두 샘플 사이의 경과 시간(초). 네트워크 지연이 변화율을 왜곡하지 않도록
    서버 시계(clock_timestamp)를 쓴다. 그 사이에 서버가 재시작됐으면 None."""
    if get(cur, ["start_time"]) != get(prev, ["start_time"]):
        return None
    c = opt_num(cur, ["now"])
    p = opt_num(prev, ["now"])
    if c is None or p is None:
        return None
    dt = c - p
    return dt if dt > 0 else None


def parse_waits(s: Mapping) -> Dict[str, float]:
    """상태 샘플의 대기 이벤트 표본: 키 → 백엔드 수."""
    out: Dict[str, float] = {}
    w = get(s, ["waits"])
    if isinstance(w, Mapping):
        for k, v in w.items():
            out[str(k)] = float(v or 0)
    return out


@dataclass
class Rates:
    dt: float = 0.0  # 두 샘플 사이의 시간(초)
    commits: float = 0.0
    rollbacks: float = 0.0
    blks_read: float = 0.0
    blks_hit: float = 0.0
    tup_returned: float = 0.0
    tup_fetched: float = 0.0
    tup_inserted: float = 0.0
    tup_updated: float = 0.0
    tup_deleted: float = 0.0
    temp_files: float = 0.0
    temp_bytes: float = 0.0
    deadlocks: float = 0.0
    conflicts: float = 0.0
    blk_read_ms: float = 0.0
    blk_write_ms: float = 0.0
    ckpt_timed: float = 0.0
    ckpt_req: float = 0.0
    buf_ckpt: float = 0.0
    buf_clean: float = 0.0
    maxwritten_clean: float = 0.0
    buf_backend: float = 0.0
    buf_alloc: float = 0.0
    ckpt_write_ms: float = 0.0
    ckpt_sync_ms: float = 0.0
    wal_records: float = 0.0
    wal_fpi: float = 0.0
    wal_buffers_full: float = 0.0
    wal_bytes: float = 0.0

    @property
    def tps(self) -> float:
        return self.commits + self.rollbacks

    @property
    def hit_ratio(self) -> Optional[float]:
        """이 구간의 버퍼 적중률. 읽은 블록이 없으면 None."""
        total = self.blks_read + self.blks_hit
        return pct(self.blks_hit, total) if total > 0 else None

    @property
    def checkpoints(self) -> float:
        return self.ckpt_timed + self.ckpt_req


def rates(cur: Mapping, prev: Mapping) -> Optional[Rates]:
    dt = interval_secs(cur, prev)
    if dt is None:
        return None

    def r(path) -> float:
        return max(0.0, num(cur, list(path)) - num(prev, list(path))) / dt

    out = Rates(dt=dt, **{name: r(path) for name, path in RATE_PATHS.items()})
    # 스탠바이가 승격되는 등 WAL 위치 기준이 바뀌어도 음수가 되지 않게 한다.
    out.wal_bytes = max(0.0, num(cur, ["wal_lsn"]) - num(prev, ["wal_lsn"])) / dt
    return out


@dataclass
class StatusRow:
    """S(시간별 상태) 화면의 한 줄."""

    time: str
    rates: Rates
    gauges: Gauges
