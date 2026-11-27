"""PostgreSQL과 통신한다. 모니터링 대상 서버마다 `Collector`가 하나씩 있으며,
`Worker`가 서버마다 수집 스레드를 돌려 스냅샷을 UI로 보낸다."""

from __future__ import annotations

import queue
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple, Union

from .model import (
    APP_NAME,
    DbRaw,
    Mode,
    QueryRaw,
    ReplRow,
    ReplStatus,
    Session,
    TableRaw,
    Txn,
    VacTable,
)

try:  # 테스트(렌더링 등)는 psycopg 없이도 돌 수 있게 한다.
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]

MIN_VERSION = 100000  # PostgreSQL 10 (backend_type, pg_current_wal_lsn)


class CollectError(Exception):
    """수집 실패. 메시지는 이미 사람이 읽을 수 있는 형태다."""


def short_err(e: BaseException) -> str:
    """psycopg 에러를 한 줄 메시지로 만든다:
    'connection failed: connection to server at "10.0.0.1", port 5432 failed: FATAL:  password
    authentication failed for user "x"' 처럼 여러 줄·여러 공백을 정리한다."""
    msg = " ".join(str(e).split())
    return msg or type(e).__name__


def sqlstate(e: BaseException) -> str:
    return str(getattr(e, "sqlstate", None) or "")


# --- 접속 -----------------------------------------------------------------------


@dataclass
class ConnectOpts:
    host: Optional[str] = None  # 호스트, IP, 유닉스 소켓 디렉터리. 없으면 libpq 기본값
    port: Optional[str] = None  # 다중 호스트면 "5432,5433"
    user: Optional[str] = None  # 없으면 libpq 기본값 (PGUSER 또는 OS 사용자)
    password: Optional[str] = None  # 없으면 libpq가 PGPASSWORD / ~/.pgpass를 본다
    dbname: Optional[str] = None  # 없으면 "postgres"
    sslmode: Optional[str] = None
    params: Dict[str, str] = field(default_factory=dict)  # 추가 libpq 키워드 (sslrootcert 등)
    connect_timeout: int = 5
    statement_timeout_ms: int = 15000

    def label(self) -> str:
        host = self.host or "localhost"
        return f"{host}:{self.port}" if self.port else host


def conn_kwargs(o: ConnectOpts) -> Dict[str, Any]:
    kw: Dict[str, Any] = {
        "dbname": o.dbname or "postgres",
        "application_name": APP_NAME,
        "connect_timeout": o.connect_timeout,
    }
    if o.host:
        kw["host"] = o.host
    if o.port:
        kw["port"] = o.port
    if o.user:
        kw["user"] = o.user
    if o.password is not None:
        kw["password"] = o.password
    if o.sslmode:
        kw["sslmode"] = o.sslmode
    # params에 같은 키가 있으면 그쪽을 쓴다 (예: application_name, target_session_attrs).
    kw.update(o.params)
    return kw


def mask_kwargs(kw: Dict[str, Any]) -> Dict[str, Any]:
    return {k: ("***" if k == "password" else v) for k, v in kw.items()}


# 모니터링 연결은 다른 작업을 막지 않아야 한다 (락을 오래 기다리지 않고, 오래 실행하지 않는다).
def session_setup(o: ConnectOpts) -> List[str]:
    return [
        f"SET statement_timeout = {int(o.statement_timeout_ms)}",
        "SET lock_timeout = 3000",
        "SET idle_in_transaction_session_timeout = 60000",
    ]


def open_connection(o: ConnectOpts):
    if psycopg is None:
        raise CollectError("psycopg is not installed (pip install \"psycopg[binary]\")")
    # prepare_threshold=None: 서버 측 prepared statement를 쓰지 않는다 (pgbouncer 등과 호환).
    conn = psycopg.connect(autocommit=True, row_factory=dict_row, prepare_threshold=None,
                           **conn_kwargs(o))
    for sql in session_setup(o):
        conn.execute(sql)
    return conn


# --- SQL ------------------------------------------------------------------------

MARK = "/* postgresqltop */"

# WAL 위치: 스탠바이에서는 pg_current_wal_lsn()을 부를 수 없다.
_CUR_LSN = ("CASE WHEN pg_is_in_recovery() THEN pg_last_wal_receive_lsn() "
            "ELSE pg_current_wal_lsn() END")


def status_sql(v: int) -> str:
    """서버 상태 전체를 한 번의 왕복(행 하나)으로 가져오는 쿼리. 버전별로 컬럼이 다르다."""
    if v >= 170000:
        bgw = """SELECT c.num_timed AS ckpt_timed, c.num_requested AS ckpt_req,
       c.buffers_written AS buf_ckpt, b.buffers_clean AS buf_clean, b.maxwritten_clean,
       NULL::bigint AS buf_backend, b.buffers_alloc AS buf_alloc,
       c.write_time AS ckpt_write_ms, c.sync_time AS ckpt_sync_ms
FROM pg_stat_bgwriter AS b CROSS JOIN pg_stat_checkpointer AS c"""
    else:
        bgw = """SELECT checkpoints_timed AS ckpt_timed, checkpoints_req AS ckpt_req,
       buffers_checkpoint AS buf_ckpt, buffers_clean AS buf_clean, maxwritten_clean,
       buffers_backend AS buf_backend, buffers_alloc AS buf_alloc,
       checkpoint_write_time AS ckpt_write_ms, checkpoint_sync_time AS ckpt_sync_ms
FROM pg_stat_bgwriter"""
    walstat = (
        "(SELECT row_to_json(x) FROM (SELECT wal_records, wal_fpi, wal_buffers_full "
        "FROM pg_stat_wal) AS x)" if v >= 140000 else "NULL::json"
    )
    return f"""{MARK}
SELECT current_setting('server_version_num')::int AS version_num,
       current_setting('server_version') AS version,
       extract(epoch FROM clock_timestamp()) AS now,
       extract(epoch FROM pg_postmaster_start_time()) AS start_time,
       pg_is_in_recovery() AS in_recovery,
       current_setting('max_connections')::int AS max_connections,
       pg_size_bytes(current_setting('shared_buffers')) AS shared_buffers,
       current_setting('block_size')::int AS block_size,
       current_setting('cluster_name') AS cluster_name,
       inet_server_addr()::text AS server_addr,
       current_setting('port')::int AS port,
       current_database() AS dbname,
       pg_wal_lsn_diff(COALESCE(CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()
                                     ELSE pg_current_wal_lsn() END, '0/0'), '0/0') AS wal_lsn,
       (SELECT max(age(datfrozenxid)) FROM pg_database) AS max_xid_age,
       current_setting('autovacuum_freeze_max_age')::bigint AS freeze_max_age,
       (SELECT count(*) FROM pg_locks WHERE NOT granted) AS lock_waits,
       CASE WHEN pg_is_in_recovery() THEN
            CASE WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0
                 ELSE extract(epoch FROM clock_timestamp() - pg_last_xact_replay_timestamp()) END
       END AS replay_delay,
       CASE WHEN pg_is_in_recovery() THEN (SELECT status FROM pg_stat_wal_receiver LIMIT 1) END AS receiver,
       (SELECT row_to_json(d) FROM (
          SELECT sum(xact_commit) AS commits, sum(xact_rollback) AS rollbacks,
                 sum(blks_read) AS blks_read, sum(blks_hit) AS blks_hit,
                 sum(tup_returned) AS tup_returned, sum(tup_fetched) AS tup_fetched,
                 sum(tup_inserted) AS tup_inserted, sum(tup_updated) AS tup_updated,
                 sum(tup_deleted) AS tup_deleted, sum(conflicts) AS conflicts,
                 sum(temp_files) AS temp_files, sum(temp_bytes) AS temp_bytes,
                 sum(deadlocks) AS deadlocks, sum(blk_read_time) AS blk_read_time,
                 sum(blk_write_time) AS blk_write_time
          FROM pg_stat_database) AS d) AS db,
       (SELECT row_to_json(a) FROM (
          SELECT count(*) FILTER (WHERE backend_type = 'client backend') AS client,
                 count(*) FILTER (WHERE backend_type = 'client backend' AND state = 'active') AS active,
                 count(*) FILTER (WHERE state = 'idle') AS idle,
                 count(*) FILTER (WHERE state LIKE 'idle in transaction%') AS idle_in_txn,
                 count(*) FILTER (WHERE wait_event_type = 'Lock') AS lock_waiting,
                 count(*) FILTER (WHERE backend_type = 'autovacuum worker') AS autovacuum,
                 count(*) AS total,
                 COALESCE(max(extract(epoch FROM clock_timestamp() - xact_start))
                          FILTER (WHERE backend_type = 'client backend'), 0) AS longest_xact,
                 COALESCE(max(extract(epoch FROM clock_timestamp() - query_start))
                          FILTER (WHERE backend_type = 'client backend' AND state = 'active'), 0) AS longest_query,
                 COALESCE(max(age(backend_xmin)), 0) AS oldest_xmin_age
          FROM pg_stat_activity WHERE pid <> pg_backend_pid()) AS a) AS act,
       (SELECT COALESCE(json_object_agg(k, c), '{{}}'::json) FROM (
          SELECT COALESCE(wait_event_type || ':' || wait_event, 'CPU') AS k, count(*) AS c
          FROM pg_stat_activity
          WHERE pid <> pg_backend_pid()
            AND (state = 'active'
                 OR (state IS NULL AND backend_type <> 'client backend'
                     AND wait_event_type IS DISTINCT FROM 'Activity'))
          GROUP BY 1) AS w) AS waits,
       (SELECT row_to_json(b) FROM ({bgw}) AS b) AS bgw,
       {walstat} AS walstat,
       (SELECT row_to_json(r) FROM (
          SELECT count(*) AS replicas, max(extract(epoch FROM replay_lag)) AS max_replay_lag,
                 max(pg_wal_lsn_diff({_CUR_LSN}, replay_lsn)) AS max_replay_bytes
          FROM pg_stat_replication) AS r) AS repl,
       (SELECT row_to_json(s) FROM (
          SELECT count(*) AS slots, count(*) FILTER (WHERE NOT active) AS inactive,
                 max(pg_wal_lsn_diff({_CUR_LSN}, restart_lsn)) AS max_retained
          FROM pg_replication_slots) AS s) AS slots
"""


SESSIONS_SQL = (
    MARK
    + """
SELECT a.pid, a.datname, a.usename, a.application_name, host(a.client_addr) AS client_addr,
       a.client_hostname, a.client_port, a.backend_type, a.state, a.wait_event_type, a.wait_event,
       extract(epoch FROM clock_timestamp() - a.query_start) AS query_secs,
       extract(epoch FROM clock_timestamp() - a.state_change) AS state_secs,
       extract(epoch FROM clock_timestamp() - a.xact_start) AS xact_secs,
       extract(epoch FROM clock_timestamp() - a.backend_start) AS backend_secs,
       a.backend_xid::text AS backend_xid, age(a.backend_xmin) AS xmin_age,
       CASE WHEN a.wait_event_type = 'Lock' THEN pg_blocking_pids(a.pid) END AS blockers,
       {lock_cols},
       a.query
FROM pg_stat_activity AS a
{lock_join}
WHERE a.pid <> pg_backend_pid() AND ({where})
"""
)

# 기다리고 있는 락: 관계는 현재 DB 안에서만 이름으로 풀 수 있다.
_LOCK_JOIN = """LEFT JOIN LATERAL (
    SELECT l.locktype AS lock_type, l.mode AS lock_mode,
           CASE WHEN l.relation IS NOT NULL THEN
                    CASE WHEN l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
                         THEN l.relation::regclass::text ELSE 'oid ' || l.relation::text END
                    || CASE WHEN l.page IS NOT NULL THEN ' (' || l.page || ',' || COALESCE(l.tuple::text, '') || ')'
                            ELSE '' END
                WHEN l.transactionid IS NOT NULL THEN 'xid ' || l.transactionid::text
                WHEN l.virtualxid IS NOT NULL THEN 'vxid ' || l.virtualxid
                WHEN l.objid IS NOT NULL THEN l.classid::regclass::text || ' ' || l.objid::text
                ELSE l.locktype END AS lock_target
    FROM pg_locks AS l WHERE l.pid = a.pid AND NOT l.granted LIMIT 1) AS lk ON true"""
_LOCK_COLS = "lk.lock_type, lk.lock_mode, lk.lock_target"
_NO_LOCK_COLS = "NULL AS lock_type, NULL AS lock_mode, NULL AS lock_target"

_WHERE_ACTIVE = "a.state IS DISTINCT FROM 'idle'"
_WHERE_ALL = "true"
_WHERE_BLOCKING = """a.wait_event_type = 'Lock' OR a.pid IN
       (SELECT unnest(pg_blocking_pids(w.pid)) FROM pg_stat_activity AS w WHERE w.wait_event_type = 'Lock')"""

TXN_SQL = MARK + """
SELECT a.pid, a.datname::text, a.usename::text, a.application_name, host(a.client_addr) AS client_addr,
       a.backend_type, a.state, a.wait_event_type, a.wait_event,
       extract(epoch FROM clock_timestamp() - a.xact_start) AS xact_secs,
       extract(epoch FROM clock_timestamp() - a.state_change) AS state_secs,
       a.backend_xid::text AS backend_xid, age(a.backend_xmin)::bigint AS xmin_age,
       a.query, false AS prepared, NULL::text AS gid
FROM pg_stat_activity AS a
WHERE a.pid <> pg_backend_pid() AND a.xact_start IS NOT NULL
UNION ALL
SELECT 0, p.database::text, p.owner::text, NULL, NULL, NULL, 'prepared', NULL, NULL,
       extract(epoch FROM clock_timestamp() - p.prepared), NULL,
       p.transaction::text, age(p.transaction)::bigint, NULL, true, p.gid
FROM pg_prepared_xacts AS p
"""

TABLES_SQL = MARK + """
SELECT s.relid, s.schemaname || '.' || s.relname AS name,
       s.seq_scan, s.seq_tup_read, COALESCE(s.idx_scan, 0) AS idx_scan,
       COALESCE(s.idx_tup_fetch, 0) AS idx_tup_fetch, s.n_tup_ins, s.n_tup_upd, s.n_tup_del,
       s.n_tup_hot_upd, s.n_live_tup, s.n_dead_tup,
       COALESCE(io.heap_blks_read, 0) AS heap_blks_read, COALESCE(io.heap_blks_hit, 0) AS heap_blks_hit,
       COALESCE(io.idx_blks_read, 0) AS idx_blks_read, COALESCE(io.idx_blks_hit, 0) AS idx_blks_hit,
       COALESCE(io.toast_blks_read, 0) AS toast_blks_read, COALESCE(io.toast_blks_hit, 0) AS toast_blks_hit
FROM pg_stat_user_tables AS s
JOIN pg_statio_user_tables AS io ON io.relid = s.relid
"""

PGSS_SCHEMA_SQL = MARK + """
SELECT n.nspname FROM pg_extension AS e JOIN pg_namespace AS n ON n.oid = e.extnamespace
WHERE e.extname = 'pg_stat_statements'
"""


def statements_sql(v: int, schema: str) -> str:
    total = "total_exec_time" if v >= 130000 else "total_time"
    top = "AND s.toplevel" if v >= 140000 else ""
    sch = '"' + schema.replace('"', '""') + '"'
    return f"""{MARK}
SELECT s.queryid::text AS queryid, s.dbid, s.userid, d.datname, r.rolname, s.calls,
       s.{total} AS total_ms, s.rows, s.shared_blks_hit, s.shared_blks_read, s.temp_blks_written,
       s.query
FROM {sch}.pg_stat_statements AS s
LEFT JOIN pg_database AS d ON d.oid = s.dbid
LEFT JOIN pg_roles AS r ON r.oid = s.userid
WHERE s.query NOT LIKE '/* postgresqltop */%' {top}
ORDER BY s.{total} DESC
LIMIT 200
"""


DBS_SQL = MARK + """
SELECT d.oid, d.datname, d.datconnlimit, d.datallowconn, d.datistemplate,
       age(d.datfrozenxid) AS xid_age, s.numbackends, s.xact_commit, s.xact_rollback,
       s.blks_read, s.blks_hit, s.tup_returned, s.tup_fetched, s.tup_inserted, s.tup_updated,
       s.tup_deleted, s.temp_files, s.temp_bytes, s.deadlocks, s.conflicts,
       extract(epoch FROM clock_timestamp() - s.stats_reset) AS stats_reset_secs
FROM pg_database AS d
LEFT JOIN pg_stat_database AS s ON s.datid = d.oid
"""

DB_SIZES_SQL = MARK + """
SELECT d.oid, CASE WHEN has_database_privilege(d.oid, 'CONNECT') THEN pg_database_size(d.oid) END AS size
FROM pg_database AS d
"""

VACUUM_SQL = MARK + """
SELECT s.relid, s.schemaname || '.' || s.relname AS name, s.n_live_tup, s.n_dead_tup,
       s.n_mod_since_analyze, s.vacuum_count, s.autovacuum_count,
       extract(epoch FROM clock_timestamp() - s.last_vacuum) AS last_vacuum_secs,
       extract(epoch FROM clock_timestamp() - s.last_autovacuum) AS last_autovacuum_secs,
       extract(epoch FROM clock_timestamp() - s.last_analyze) AS last_analyze_secs,
       extract(epoch FROM clock_timestamp() - s.last_autoanalyze) AS last_autoanalyze_secs,
       age(c.relfrozenxid) AS xid_age, pg_total_relation_size(s.relid) AS size,
       p.pid AS vac_pid, p.phase, p.heap_blks_total, p.heap_blks_scanned, p.heap_blks_vacuumed,
       p.index_vacuum_count, extract(epoch FROM clock_timestamp() - a.xact_start) AS vac_secs,
       a.backend_type AS vac_backend
FROM pg_stat_user_tables AS s
JOIN pg_class AS c ON c.oid = s.relid
LEFT JOIN pg_stat_progress_vacuum AS p
       ON p.relid = s.relid AND p.datid = (SELECT oid FROM pg_database WHERE datname = current_database())
LEFT JOIN pg_stat_activity AS a ON a.pid = p.pid
ORDER BY (p.pid IS NOT NULL) DESC, s.n_dead_tup DESC, age(c.relfrozenxid) DESC
LIMIT 300
"""

SETTINGS_NAMES = (
    "shared_buffers", "effective_cache_size", "work_mem", "maintenance_work_mem", "wal_buffers",
    "max_wal_size", "checkpoint_timeout", "checkpoint_completion_target", "bgwriter_delay",
    "bgwriter_lru_maxpages", "autovacuum_max_workers", "autovacuum_naptime", "max_connections",
    "huge_pages", "wal_level", "synchronous_commit", "full_page_writes", "track_io_timing",
)
SETTINGS_SQL = MARK + """
SELECT name, current_setting(name) AS value FROM pg_settings WHERE name = ANY(%s)
"""


def repl_replicas_sql() -> str:
    return f"""{MARK}
SELECT r.pid, r.application_name AS name,
       COALESCE(host(r.client_addr), r.client_hostname, 'local') AS addr, r.state,
       r.sync_state AS sync, r.usename,
       pg_wal_lsn_diff(cur.lsn, r.sent_lsn) AS sent_bytes,
       pg_wal_lsn_diff(cur.lsn, r.write_lsn) AS write_bytes,
       pg_wal_lsn_diff(cur.lsn, r.flush_lsn) AS flush_bytes,
       pg_wal_lsn_diff(cur.lsn, r.replay_lsn) AS replay_bytes,
       extract(epoch FROM r.write_lag) AS write_lag, extract(epoch FROM r.flush_lag) AS flush_lag,
       extract(epoch FROM r.replay_lag) AS replay_lag,
       r.sent_lsn::text, r.write_lsn::text, r.flush_lsn::text, r.replay_lsn::text,
       extract(epoch FROM clock_timestamp() - r.backend_start) AS connected_secs
FROM pg_stat_replication AS r, (SELECT {_CUR_LSN} AS lsn) AS cur
ORDER BY r.application_name, r.pid
"""


def repl_slots_sql(v: int) -> str:
    wal_status = "s.wal_status" if v >= 130000 else "NULL::text"
    return f"""{MARK}
SELECT s.slot_name AS name, COALESCE(s.database::text, '') AS addr,
       CASE WHEN s.active THEN 'active' ELSE 'inactive' END AS state, s.slot_type AS sync,
       s.active, s.active_pid, s.plugin, {wal_status} AS wal_status,
       pg_wal_lsn_diff(cur.lsn, s.restart_lsn) AS retained,
       s.restart_lsn::text, s.confirmed_flush_lsn::text
FROM pg_replication_slots AS s, (SELECT {_CUR_LSN} AS lsn) AS cur
ORDER BY s.slot_name
"""


def repl_receiver_sql(v: int) -> str:
    sender = "w.sender_host || ':' || w.sender_port" if v >= 110000 else "''"
    return f"""{MARK}
SELECT w.pid, COALESCE(w.slot_name, '') AS name, {sender} AS addr, w.status AS state,
       'upstream' AS sync,
       pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()) AS replay_bytes,
       CASE WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0
            ELSE extract(epoch FROM clock_timestamp() - pg_last_xact_replay_timestamp()) END AS replay_lag,
       pg_is_wal_replay_paused() AS replay_paused,
       pg_last_wal_receive_lsn()::text AS receive_lsn, pg_last_wal_replay_lsn()::text AS replay_lsn,
       extract(epoch FROM clock_timestamp() - w.last_msg_receipt_time) AS last_msg_secs
FROM pg_stat_wal_receiver AS w
"""


REPLICAS_SQL = MARK + """
SELECT DISTINCT host(client_addr) AS addr FROM pg_stat_replication WHERE client_addr IS NOT NULL
"""


# --- 수집 ------------------------------------------------------------------------


@dataclass
class Snapshot:
    """서버 상태와 모드별 데이터. 해당 모드가 쓰지 않는(또는 캐시를 재사용한) 필드는 None."""

    mode: Mode
    status: dict
    sessions: Optional[List[Session]] = None
    txns: Optional[List[Txn]] = None
    repl: Optional[ReplStatus] = None
    tables: Optional[Dict[int, TableRaw]] = None
    queries: Optional[Dict[str, QueryRaw]] = None
    queries_error: Optional[str] = None
    dbs: Optional[Dict[int, DbRaw]] = None
    vacuum: Optional[List[VacTable]] = None
    settings: Optional[List[Tuple[str, str]]] = None
    taken: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class KillTarget:
    pid: int
    action: str = "terminate"  # "terminate" (pg_terminate_backend) | "cancel" (pg_cancel_backend)
    what: str = "session"  # 화면 표시용 ("session", "transaction")


STATEMENTS_MIN_INTERVAL = 5.0  # pg_stat_statements는 크므로 최소 5초 간격으로만 조회한다
DB_SIZES_CACHE_SECS = 10.0
SETTINGS_CACHE_SECS = 60.0
PGSS_CACHE_SECS = 60.0


class Collector:
    """서버 하나에 대한 연결과 수집. 한 번에 한 스레드만 사용한다.
    연결이 끊기면 다음 수집 때 다시 접속한다."""

    def __init__(self, opts: ConnectOpts, conn: Any = None, version: int = 0):
        self.opts = opts
        self._conn = conn
        self.version = version
        self._status_sql: Optional[str] = None
        self._statements_at = 0.0
        self._pgss: Optional[Tuple[float, Optional[str]]] = None
        self._sizes_cache: Optional[Tuple[float, Dict[int, Optional[float]]]] = None
        self._settings_cache: Optional[Tuple[float, List[Tuple[str, str]]]] = None

    # --- 연결 ---

    def conn(self):
        if self._conn is None:
            try:
                self._conn = open_connection(self.opts)
            except CollectError:
                raise
            except Exception as e:
                raise CollectError(f"cannot connect: {short_err(e)}") from e
            try:
                row = self._conn.execute("SELECT current_setting('server_version_num')::int AS v").fetchone()
                self.version = int(row["v"])
            except Exception as e:
                self.close()
                raise CollectError(f"cannot query server version: {short_err(e)}") from e
            if self.version < MIN_VERSION:
                self.close()
                raise CollectError(f"PostgreSQL 10 or newer is required (server_version_num {self.version})")
            self._status_sql = None
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _query(self, sql: str, what: str, params: Any = None) -> List[Dict[str, Any]]:
        conn = self.conn()
        try:
            cur = conn.execute(sql, params) if params is not None else conn.execute(sql)
            return list(cur.fetchall()) if cur.description is not None else []
        except Exception as e:
            self._on_error(e)
            raise CollectError(f"{what} failed: {short_err(e)}") from e

    def _on_error(self, e: BaseException) -> None:
        # 권한·구문 오류(42xxx), 타임아웃(57014), 일반 SQL 오류는 연결을 유지한다.
        # 그 밖(연결 끊김 등)은 다음 수집 때 새로 접속한다.
        c = self._conn
        state = sqlstate(e)
        broken = c is None or bool(getattr(c, "closed", False)) or bool(getattr(c, "broken", False))
        if broken or not state or state.startswith(("08", "57P")):
            self.close()

    # --- 상태 ---

    def server_status(self) -> dict:
        self.conn()
        if self._status_sql is None:
            self._status_sql = status_sql(self.version)
        rows = self._query(self._status_sql, "status query")
        return dict(rows[0]) if rows else {}

    def collect(self, mode: Mode, show_idle: bool = False) -> Snapshot:
        status = self.server_status()
        snap = Snapshot(mode=mode, status=status)
        if mode is Mode.QUERIES:
            snap.sessions = self.sessions(_WHERE_ALL if show_idle else _WHERE_ACTIVE)
        elif mode is Mode.LOCKS:
            snap.sessions = self.sessions(_WHERE_BLOCKING, locks=True)
        elif mode is Mode.TRANSACTIONS:
            txns = [Txn.from_row(r) for r in self._query(TXN_SQL, "transactions query")]
            snap.txns = [t for t in txns if t.app != APP_NAME]
        elif mode in (Mode.REPLICATION,):
            snap.repl = self.repl_status(status)
        elif mode is Mode.IO:
            snap.tables = {t.relid: t for t in map(TableRaw.from_row, self._query(TABLES_SQL, "table stats query"))}
        elif mode is Mode.STATEMENTS:
            if time.monotonic() - self._statements_at >= STATEMENTS_MIN_INTERVAL:
                snap.queries, snap.queries_error = self.statements()
                self._statements_at = time.monotonic()
        elif mode is Mode.DATABASES:
            snap.dbs = self.databases()
        elif mode is Mode.VACUUM:
            snap.vacuum = [VacTable.from_row(r) for r in self._query(VACUUM_SQL, "vacuum query")]
        elif mode is Mode.BUFFERS:
            snap.settings = self.settings()
        snap.taken = time.monotonic()
        return snap

    def sessions(self, where: str, locks: bool = False) -> List[Session]:
        sql = SESSIONS_SQL.format(
            where=where,
            lock_cols=_LOCK_COLS if locks else _NO_LOCK_COLS,
            lock_join=_LOCK_JOIN if locks else "",
        )
        return [Session.from_row(r) for r in self._query(sql, "sessions query")]

    def repl_status(self, status: dict) -> ReplStatus:
        standby = bool(status.get("in_recovery"))
        out = ReplStatus(role="standby" if standby else "primary")
        try:
            if standby:
                out.rows += [ReplRow.from_row("receiver", r)
                             for r in self._query(repl_receiver_sql(self.version), "wal receiver query")]
            out.rows += [ReplRow.from_row("replica", r)
                         for r in self._query(repl_replicas_sql(), "pg_stat_replication query")]
            out.rows += [ReplRow.from_row("slot", r)
                         for r in self._query(repl_slots_sql(self.version), "replication slots query")]
        except CollectError as e:
            out.error = str(e)
        return out

    def _pgss_schema(self) -> Optional[str]:
        now = time.monotonic()
        if self._pgss and now - self._pgss[0] < PGSS_CACHE_SECS:
            return self._pgss[1]
        rows = self._query(PGSS_SCHEMA_SQL, "pg_extension query")
        schema = str(rows[0]["nspname"]) if rows else None
        self._pgss = (now, schema)
        return schema

    def statements(self) -> Tuple[Optional[Dict[str, QueryRaw]], Optional[str]]:
        schema = self._pgss_schema()
        if schema is None:
            db = self.opts.dbname or "postgres"
            return None, (f"pg_stat_statements is not installed in database '{db}' "
                          "(shared_preload_libraries = 'pg_stat_statements', then "
                          "CREATE EXTENSION pg_stat_statements)")
        try:
            rows = self._query(statements_sql(self.version, schema), "pg_stat_statements query")
        except CollectError as e:
            self._pgss = None  # 확장이 제거됐을 수도 있다
            return None, str(e)
        return {q.key: q for q in map(QueryRaw.from_row, rows)}, None

    def databases(self) -> Dict[int, DbRaw]:
        """통계는 매번, 크기(pg_database_size: 디렉터리를 훑는다)는 10초 캐시한다."""
        rows = self._query(DBS_SQL, "databases query")
        now = time.monotonic()
        if not self._sizes_cache or now - self._sizes_cache[0] >= DB_SIZES_CACHE_SECS:
            try:
                sizes = {int(r["oid"]): r["size"] for r in self._query(DB_SIZES_SQL, "database size query")}
            except CollectError:
                sizes = {}
            self._sizes_cache = (now, sizes)
        sizes = self._sizes_cache[1]
        out = {}
        for r in rows:
            r = dict(r)
            r["size"] = sizes.get(int(r["oid"]))
            d = DbRaw.from_row(r)
            out[d.oid] = d
        return out

    def settings(self) -> List[Tuple[str, str]]:
        now = time.monotonic()
        if self._settings_cache and now - self._settings_cache[0] < SETTINGS_CACHE_SECS:
            return self._settings_cache[1]
        rows = self._query(SETTINGS_SQL, "settings query", (list(SETTINGS_NAMES),))
        got = {str(r["name"]): str(r["value"]) for r in rows}
        out = [(n, got[n]) for n in SETTINGS_NAMES if n in got]
        self._settings_cache = (now, out)
        return out

    def replicas(self) -> List[str]:
        """이 서버에 스트리밍 복제로 붙어 있는 스탠바이의 주소 (없으면 빈 목록)."""
        rows = self._query(REPLICAS_SQL, "pg_stat_replication query")
        return [str(r["addr"]).split("/")[0] for r in rows if r.get("addr")]

    def kill(self, target: KillTarget) -> str:
        pid = int(target.pid)
        if pid <= 0:
            raise ValueError(f"invalid pid {pid}")
        fn = "pg_cancel_backend" if target.action == "cancel" else "pg_terminate_backend"
        conn = self.conn()
        try:
            row = conn.execute(f"SELECT {fn}(%s) AS ok", (pid,)).fetchone()
        except Exception as e:
            self._on_error(e)
            raise
        if not row or not row["ok"]:
            return f"{fn}({pid}): no such backend (already gone?)"
        if target.action == "cancel":
            return f"query of pid {pid} cancelled"
        if target.what == "transaction":
            return f"pid {pid} terminated (its transaction is rolled back)"
        return f"pid {pid} terminated"


# --- 백그라운드 수집 ---------------------------------------------------------------


@dataclass
class Settings:
    """백그라운드 스레드가 해야 할 일. UI가 갱신한다."""

    server: int
    mode: Mode
    interval: float
    paused: bool
    show_idle: bool


@dataclass(frozen=True)
class Refresh:
    pass


@dataclass(frozen=True)
class Kill:
    server: int
    target: KillTarget


Command = Union[Refresh, Kill]


@dataclass
class SnapshotMsg:
    server: int
    snap: Snapshot


@dataclass
class ErrorMsg:
    server: int
    error: str


@dataclass
class InfoMsg:
    text: str


Message = Union[SnapshotMsg, ErrorMsg, InfoMsg]


BACKGROUND_INTERVAL = 5.0  # 화면에 띄우지 않은 서버의 최소 수집 주기
MAX_BACKOFF = 30.0  # 실패가 이어질 때 재시도 간격의 상한


def plan(s: Settings, index: int, failures: int) -> Tuple[Mode, float]:
    """서버 `index`가 이번에 수집할 모드와 다음 수집까지 기다릴 시간.

    - 화면에 띄운 서버: 현재 모드 전체 수집, 갱신 주기마다
    - A(전체 요약) 모드: 모든 서버가 상태만, 갱신 주기마다
    - 그 밖의 서버: 상태만 (S 모드 이력·요약용), 최소 5초마다
    실패가 이어지면 화면에 띄운 서버가 아닌 한 간격을 두 배씩 늘린다 (최대 30초)."""
    if s.mode is Mode.OVERVIEW:
        mode, wait = Mode.OVERVIEW, s.interval
    elif index == s.server:
        return s.mode, s.interval
    else:
        mode, wait = Mode.STATUS, max(s.interval, BACKGROUND_INTERVAL)
    if failures:
        wait = min(MAX_BACKOFF, max(wait, wait * 2 ** min(failures - 1, 5)))
    return mode, wait


class _ServerWorker(threading.Thread):
    """서버 하나를 맡는 수집 스레드. 서버가 응답하지 않아도 다른 서버에는 영향이 없다."""

    def __init__(self, index: int, collector: Collector, pool: "Worker", out: "queue.Queue[Message]"):
        super().__init__(name=f"postgresqltop-collector-{index}", daemon=True)
        self.index = index
        self._collector = collector
        self._pool = pool
        self._out = out
        self.wake = threading.Event()
        self.commands: "queue.Queue[Command]" = queue.Queue()

    def run(self) -> None:
        failures = 0
        while not self._pool.stopped.is_set():
            s = self._pool.settings()
            mode, wait = plan(s, self.index, failures)
            if not s.paused:
                try:
                    snap = self._collector.collect(mode, s.show_idle)
                    self._out.put(SnapshotMsg(self.index, snap))
                    failures = 0
                except CollectError as e:
                    failures += 1
                    self._out.put(ErrorMsg(self.index, str(e)))
                except Exception as e:  # 예기치 못한 오류에도 스레드는 살아 있어야 한다
                    failures += 1
                    self._out.put(ErrorMsg(self.index, f"{type(e).__name__}: {e}"))
                _, wait = plan(s, self.index, failures)
            self.wake.wait(wait)
            self.wake.clear()
            while True:
                try:
                    cmd = self.commands.get_nowait()
                except queue.Empty:
                    break
                if isinstance(cmd, Kill):
                    try:
                        text = self._collector.kill(cmd.target)
                    except Exception as e:
                        text = f"kill failed: {short_err(e)}"
                    self._out.put(InfoMsg(text))
                else:  # Refresh: 깨어난 것만으로 충분하다
                    failures = 0
        self._collector.close()


class Worker:
    """서버마다 수집 스레드를 하나씩 돌린다. 수집이 별도 스레드에서 돌기 때문에
    느린 서버나 죽은 서버가 있어도 키 입력과 다른 서버의 갱신이 막히지 않는다."""

    def __init__(self, collectors: List[Collector], settings: Settings, out: "queue.Queue[Message]"):
        self._settings = settings
        self._lock = threading.Lock()
        self.stopped = threading.Event()
        self._threads = [_ServerWorker(i, c, self, out) for i, c in enumerate(collectors)]

    def start(self) -> None:
        for t in self._threads:
            t.start()

    def settings(self) -> Settings:
        with self._lock:
            return self._settings

    def update_settings(self, s: Settings) -> None:
        with self._lock:
            self._settings = s
        for t in self._threads:
            t.wake.set()

    def send(self, cmd: Command) -> None:
        if isinstance(cmd, Kill):
            targets = [self._threads[cmd.server]]
        elif self.settings().mode is Mode.OVERVIEW:
            targets = self._threads
        else:
            targets = [self._threads[self.settings().server]]
        for t in targets:
            t.commands.put(cmd)
            t.wake.set()

    def stop(self) -> None:
        self.stopped.set()
        for t in self._threads:
            t.wake.set()


def with_host(o: ConnectOpts, host: str) -> ConnectOpts:
    return replace(o, host=host)


_PASSWORD_NEEDED = re.compile(r"no password supplied|password authentication failed", re.I)


def needs_password(e: BaseException) -> bool:
    """비밀번호를 물어보면 해결될 수 있는 접속 실패인가."""
    return bool(_PASSWORD_NEEDED.search(str(e))) or sqlstate(e) == "28P01"
