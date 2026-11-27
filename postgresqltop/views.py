"""서버 상태를 범용 테이블로 바꾼다. 같은 테이블이 대화형 TUI와
비대화형(batch, TSV) 출력 양쪽에 쓰인다."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Callable, List, Optional, Tuple, Union

from .collector import KillTarget
from .metrics import Gauges, Rates, pct, rates
from .model import CPU, Mode, blocking_chains, wait_event_of, wait_type_of
from .util import disp, fmt_bytes, fmt_ms, fmt_num, fmt_pct, fmt_rate, fmt_secs, num, string

if TYPE_CHECKING:
    from .app import ServerState

Sort = Optional[Tuple[int, bool]]  # (컬럼, 내림차순 여부)


@dataclass
class Cell:
    text: str
    key: Union[float, str]  # 숫자는 숫자순, 문자열은 대소문자 무시 알파벳순


def s(text: str) -> Cell:
    """텍스트 셀 (알파벳순 정렬)."""
    return Cell(text, text)


def n(v: float, text: str) -> Cell:
    """`text`로 표시하고 `v`로 정렬하는 숫자 셀."""
    return Cell(text, float(v))


def opt(v: Optional[float], fmt: Callable[[float], str]) -> Cell:
    """값이 없을 수 있는 숫자 셀 (없으면 빈칸, 정렬에서는 맨 아래)."""
    return blank() if v is None else n(v, fmt(v))


def blank() -> Cell:
    return Cell("", -1.0)


def _sort_key(c: Cell):
    # 숫자가 문자열보다 앞에 온다.
    return (0, c.key) if isinstance(c.key, float) else (1, c.key.lower())


class Tone(Enum):
    NORMAL = "normal"
    DIM = "dim"
    GOOD = "good"
    WARN = "warn"
    BAD = "bad"


@dataclass
class Row:
    cells: List[Cell]
    tone: Tone = Tone.NORMAL
    detail: Optional[dict] = None
    title: str = "detail"  # 상세 팝업 제목
    kill: Optional[KillTarget] = None
    server: Optional[int] = None  # A 모드: 이 행이 가리키는 서버 번호


@dataclass(frozen=True)
class Column:
    title: str
    width: int  # 0이면 "남은 공간을 모두 사용"
    right: bool = False


def col(title: str, width: int) -> Column:
    return Column(title, width, False)


def num_col(title: str, width: int) -> Column:
    return Column(title, width, True)


@dataclass
class Table:
    title: str
    columns: List[Column]
    rows: List[Row] = field(default_factory=list)
    default_sort: Sort = None
    sortable: bool = True  # False면 행이 원래 순서를 유지한다 (예: 시계열)

    def filter(self, flt: str) -> None:
        """어느 셀이든 `flt`를 포함하는 행만 남긴다 (대소문자 무시)."""
        if not flt:
            return
        f = flt.lower()
        self.rows = [r for r in self.rows if any(f in c.text.lower() for c in r.cells)]

    def sort(self, sort: Sort) -> None:
        if not self.sortable:
            return
        sort = sort or self.default_sort
        if sort is None:
            return
        c, desc = sort
        if c < len(self.columns):
            # 안정 정렬: 동률 행은 원래 순서를 유지한다.
            self.rows.sort(key=lambda r: _sort_key(r.cells[c]), reverse=desc)


def _rates(st: "ServerState") -> Optional[Rates]:
    if st.status is None or st.prev_status is None:
        return None
    return rates(st.status, st.prev_status)


def _short_state(state: str) -> str:
    return (state.replace("idle in transaction (aborted)", "idle in tx(ab)")
            .replace("idle in transaction", "idle in tx")
            .replace("fastpath function call", "fastpath"))


def _short_backend(bt: str) -> str:
    return {"client backend": "client", "autovacuum worker": "autovacuum",
            "autovacuum launcher": "av launcher", "background writer": "bgwriter",
            "logical replication launcher": "logical rep", "logical replication worker": "logical rep",
            "parallel worker": "parallel", "walsender": "walsender"}.get(bt, bt)


def _count(v: float) -> str:
    return fmt_num(v) if v >= 1e4 else disp(v)


def _lag_text(g: Gauges) -> str:
    if g.role == "standby":
        d = g.replay_delay
        rec = f" receiver {g.receiver}" if g.receiver else " no wal receiver"
        return f"standby replay delay {fmt_secs(d) if d is not None else 'n/a'}{rec}"
    if not g.replicas:
        return "replicas 0"
    lag = fmt_secs(g.replica_lag) if g.replica_lag is not None else "n/a"
    behind = f" ({fmt_bytes(g.replica_lag_bytes)} behind)" if g.replica_lag_bytes else ""
    return f"replicas {disp(g.replicas)} max lag {lag}{behind}"


def header(st: "ServerState") -> List[str]:
    """모든 모드 위에 표시되는 헤더: 서버 정보, 처리량, 자원."""
    status = st.status
    if status is None:
        return [f"{st.name}: waiting for first sample…"]
    g = Gauges.from_status(status)
    lines = [
        f"{g.host or st.name} │ PostgreSQL {g.version} │ {g.role} │ up {fmt_secs(g.uptime)} │ "
        f"conns {disp(g.total_backends)}/{disp(g.max_conns)} ({fmt_pct(g.conn_pct())}) "
        f"client {disp(g.conns)} active {disp(g.active)} idle-in-tx {disp(g.idle_in_txn)} │ "
        f"shared_buffers {fmt_bytes(g.shared_buffers)} hit {fmt_pct(g.hit_ratio)}"
    ]
    r = _rates(st)
    if r is None:
        lines.append("collecting baseline for rates…")
    else:
        hit = r.hit_ratio
        lines.append(
            f"tps {fmt_rate(r.tps)} (commit {fmt_rate(r.commits)} rollback {fmt_rate(r.rollbacks)}) │ "
            f"tup/s ret {fmt_rate(r.tup_returned)} fetch {fmt_rate(r.tup_fetched)} "
            f"ins {fmt_rate(r.tup_inserted)} upd {fmt_rate(r.tup_updated)} del {fmt_rate(r.tup_deleted)} │ "
            f"temp {fmt_bytes(r.temp_bytes)}/s │ deadlocks/s {fmt_rate(r.deadlocks)}"
        )
        lines.append(
            f"blks/s read {fmt_rate(r.blks_read)} hit {fmt_rate(r.blks_hit)}"
            f"{f' ({fmt_pct(hit)})' if hit is not None else ''} │ WAL {fmt_bytes(r.wal_bytes)}/s │ "
            f"checkpoints/min {fmt_rate(r.checkpoints * 60)} │ buffers/s ckpt {fmt_rate(r.buf_ckpt)} "
            f"clean {fmt_rate(r.buf_clean)} backend {fmt_rate(r.buf_backend)} alloc {fmt_rate(r.buf_alloc)}"
        )
    lines.append(
        f"longest xact {fmt_secs(g.longest_xact)} query {fmt_secs(g.longest_query)} │ "
        f"lock waits {disp(g.lock_waits)} │ oldest xmin age {_count(g.oldest_xmin_age)} │ "
        f"xid age {fmt_num(g.max_xid_age)} ({fmt_pct(g.xid_pct())}) │ autovacuum {disp(g.autovacuum)} │ "
        f"{_lag_text(g)}"
        + (f" │ slots {disp(g.slots)} inactive {disp(g.slots_inactive)}" if g.slots else "")
    )
    return lines


def build(mode: Mode, st: "ServerState", show_idle: bool) -> Table:
    if mode is Mode.QUERIES:
        return _queries(st, show_idle)
    if mode is Mode.TRANSACTIONS:
        return _transactions(st, show_idle)
    if mode is Mode.LOCKS:
        return _locks(st)
    if mode is Mode.WAITS:
        return _waits(st)
    if mode is Mode.STATUS:
        return _status_history(st)
    if mode is Mode.BUFFERS:
        return _buffers(st)
    if mode is Mode.REPLICATION:
        return _replication(st)
    if mode is Mode.IO:
        return _tables(st, show_idle)
    if mode is Mode.STATEMENTS:
        return _statements(st, show_idle)
    if mode is Mode.VACUUM:
        return _vacuum(st)
    if mode is Mode.OVERVIEW:
        return overview([st])
    return _databases(st)


# --- A: 전체 서버 -----------------------------------------------------------------


def overview_header(servers: List["ServerState"]) -> List[str]:
    """A 모드 헤더: 전체 서버 합계."""
    up = [st for st in servers if st.status is not None and not st.error]
    down = [st for st in servers if st.error]
    waiting = len(servers) - len(up) - len(down)
    tps = conns = lockw = 0.0
    lags = []
    for st in up:
        g = Gauges.from_status(st.status)
        conns += g.total_backends
        lockw += g.lock_waiting
        if g.lag() is not None:
            lags.append(g.lag())
        r = _rates(st)
        if r is not None:
            tps += r.tps
    line = (
        f"{len(servers)} servers │ {len(up)} up │ {len(down)} down"
        f"{f' │ {waiting} connecting' if waiting else ''} │ total tps {fmt_rate(tps)} │ "
        f"conns {fmt_num(conns)} │ lock waiting {disp(lockw)} │ "
        f"max replication lag {fmt_secs(max(lags)) if lags else 'n/a'}"
    )
    lines = [line]
    if down:
        names = ", ".join(st.name for st in down[:5]) + (" …" if len(down) > 5 else "")
        lines.append(f"DOWN: {names}")
    return lines


_OVERVIEW_COLS = [
    col("Server", 26),
    col("Role", 8),
    col("Version", 8),
    num_col("Up", 7),
    num_col("Conns", 9),
    num_col("TPS", 8),
    num_col("Active", 6),
    num_col("IdleTx", 6),
    num_col("LockW", 5),
    num_col("Hit%", 6),
    num_col("WAL/s", 8),
    num_col("LongTx", 7),
    num_col("Lag", 7),
    num_col("XidAge", 7),
    col("Status", 0),
]


def overview(servers: List["ServerState"]) -> Table:
    """A 모드: 서버마다 한 줄. Enter로 그 서버의 화면으로 들어간다."""
    rows: List[Row] = []
    for i, st in enumerate(servers):
        status = st.status
        err = (st.error or "").replace("status query failed: ", "")
        if status is None:
            text = f"DOWN: {err}" if st.error else "connecting…"
            cells = [s(st.name), s("")] + [blank() for _ in range(len(_OVERVIEW_COLS) - 3)] + [s(text)]
            rows.append(Row(cells, tone=Tone.BAD if st.error else Tone.DIM, server=i))
            continue
        g = Gauges.from_status(status)
        r = _rates(st)
        lag = g.lag()
        hit = r.hit_ratio if r else None

        if st.error:
            tone, text = Tone.BAD, f"DOWN: {err}"
        elif (g.lock_waiting > 0 or (lag is not None and lag >= 10.0) or g.longest_xact >= 300
              or g.xid_pct() >= 50 or g.conn_pct() >= 90):
            tone, text = Tone.WARN, "ok"
        else:
            tone, text = Tone.NORMAL, "ok"
        rows.append(
            Row(
                [
                    s(st.name),
                    s(g.role),
                    s(g.version),
                    n(g.uptime, fmt_secs(g.uptime)),
                    n(g.total_backends, f"{disp(g.total_backends)}/{disp(g.max_conns)}"),
                    opt(r.tps if r else None, fmt_rate),
                    n(g.active, disp(g.active)),
                    n(g.idle_in_txn, disp(g.idle_in_txn)),
                    n(g.lock_waiting, disp(g.lock_waiting)),
                    opt(hit, lambda v: f"{v:.1f}"),
                    opt(r.wal_bytes if r else None, fmt_bytes),
                    n(g.longest_xact, fmt_secs(g.longest_xact)),
                    opt(lag, fmt_secs),
                    n(g.max_xid_age, fmt_num(g.max_xid_age)),
                    s(text),
                ],
                tone=tone,
                detail=_status_detail(status),
                title=f"server {st.name}",
                server=i,
            )
        )
    return Table(
        title=f"{len(servers)} servers (Enter = open server, w = pick server)",
        columns=list(_OVERVIEW_COLS),
        rows=rows,
    )


def _status_detail(status: dict) -> dict:
    """상세 팝업용: 대기 표본처럼 자주 바뀌는 큰 항목은 뺀다."""
    return {k: v for k, v in status.items() if k != "waits"}


# --- Q: 쿼리 목록 -----------------------------------------------------------------


def _blockers(o) -> str:
    return ",".join(str(b) for b in o.blockers)


def _queries(st: "ServerState", show_all: bool) -> Table:
    hidden = 0 if show_all else sum(1 for o in st.sessions if o.is_background())
    rows = []
    for o in st.sessions:
        if not show_all and o.is_background():
            continue
        if o.blockers:
            tone = Tone.BAD
        elif o.state.startswith("idle in transaction"):
            tone = Tone.WARN if o.secs >= 5.0 else Tone.NORMAL
        elif o.active and o.secs >= 10.0 and o.is_client:
            tone = Tone.WARN
        elif o.is_background():
            tone = Tone.DIM
        else:
            tone = Tone.NORMAL
        rows.append(
            Row(
                [
                    n(o.pid, str(o.pid)),
                    n(o.secs, fmt_secs(o.secs)),
                    s(_short_state(o.state)),
                    s(o.db),
                    s(o.user),
                    s(o.app if o.is_client else (o.app or _short_backend(o.backend_type))),
                    s(o.client),
                    s(o.wait),
                    Cell(_blockers(o), float(o.blocked_by) if o.blockers else -1.0),
                    opt(o.xact_secs, fmt_secs),
                    s(o.text),
                ],
                tone=tone,
                detail=o.raw,
                title=f"pid {o.pid}",
                kill=KillTarget(o.pid) if o.pid > 0 else None,
            )
        )
    title = (
        f"{len(rows)} backends ({hidden} idle/background hidden; i = show)"
        if hidden
        else f"{len(rows)} backends"
    ) + " │ k = terminate, x = cancel query"
    return Table(
        title=title,
        columns=[
            num_col("PID", 7),
            num_col("Time", 7),
            col("State", 10),
            col("DB", 12),
            col("User", 12),
            col("App", 16),
            col("Client", 15),
            col("Wait", 22),
            num_col("BlkBy", 7),
            num_col("Xact", 7),
            col("Query", 0),
        ],
        rows=rows,
        default_sort=(1, True),
    )


# --- T: 트랜잭션 ------------------------------------------------------------------


def _transactions(st: "ServerState", show_all: bool) -> Table:
    rows = []
    idle = prepared = hidden = 0
    for t in st.txns:
        if t.prepared:
            prepared += 1
        elif t.idle:
            idle += 1
        background = not t.prepared and t.backend_type not in ("", "client backend")
        if background and not show_all:
            hidden += 1
            continue
        if t.open_secs >= 60.0:
            tone = Tone.BAD
        elif t.open_secs >= 5.0:
            tone = Tone.WARN
        else:
            tone = Tone.DIM if background else Tone.NORMAL
        text = f"PREPARED gid={t.gid}" if t.prepared else t.text
        rows.append(
            Row(
                [
                    Cell("2PC" if t.prepared else str(t.pid), float(t.pid)),
                    s(_short_state(t.state)),
                    n(t.open_secs, fmt_secs(t.open_secs)),
                    opt(t.idle_secs, fmt_secs),
                    s(t.xid),
                    opt(t.xmin_age, _count),
                    s(t.db),
                    s(t.user),
                    s(t.app or ("" if t.prepared else _short_backend(t.backend_type))),
                    s(t.client),
                    s(t.wait),
                    s(text),
                ],
                tone=tone,
                detail=t.raw,
                title=f"prepared transaction {t.gid}" if t.prepared else f"transaction of pid {t.pid}",
                kill=KillTarget(t.pid, what="transaction") if t.pid > 0 else None,
            )
        )
    extra = f", {prepared} prepared (2PC)" if prepared else ""
    more = f", {hidden} background hidden (i = show)" if hidden else ""
    return Table(
        title=f"{len(rows)} open transactions, {idle} idle in transaction{extra}{more} "
              "│ k = terminate (rolls back)",
        columns=[
            num_col("PID", 7),
            col("State", 10),
            num_col("Open", 7),
            num_col("Idle", 7),
            col("XID", 10),
            num_col("XminAge", 8),
            col("DB", 12),
            col("User", 12),
            col("App", 16),
            col("Client", 15),
            col("Wait", 18),
            col("Query", 0),
        ],
        rows=rows,
        default_sort=(2, True),
    )


# --- L: 블로킹 체인 ---------------------------------------------------------------


def _locks(st: "ServerState") -> Table:
    chain = blocking_chains(st.sessions)
    heads = sum(1 for b in chain if b.depth == 0 and b.blocking > 0)
    rows = []
    for b in chain:
        o = b.session
        pid = ("  " * b.depth + ("└ " if b.depth else "")) + str(o.pid)
        if b.depth == 0:
            tone = Tone.BAD  # 체인의 머리: 원인
        elif o.secs >= 5.0:
            tone = Tone.WARN
        else:
            tone = Tone.NORMAL
        rows.append(
            Row(
                [
                    Cell(pid, float(o.pid)),
                    Cell(_blockers(o), float(o.blocked_by) if o.blockers else -1.0),
                    n(b.blocking, str(b.blocking) if b.blocking else ""),
                    n(o.secs, fmt_secs(o.secs)),
                    s(_short_state(o.state)),
                    s(o.wait),
                    s(o.lock_type),
                    s(o.lock_mode),
                    s(o.lock_target),
                    s(o.db),
                    s(o.user),
                    opt(o.xact_secs, fmt_secs),
                    s(o.text),
                ],
                tone=tone,
                detail=o.raw,
                title=f"pid {o.pid}",
                kill=KillTarget(o.pid) if o.pid > 0 else None,
            )
        )
    r = _rates(st)
    extra = f" │ deadlocks/s {fmt_rate(r.deadlocks)}" if r else ""
    return Table(
        title=f"{len(rows)} backends in {heads} blocking chains (head blocker first){extra}",
        columns=[
            col("PID", 12),
            num_col("BlkBy", 9),
            num_col("Blocking", 8),
            num_col("Time", 7),
            col("State", 10),
            col("Wait", 22),
            col("LockType", 13),
            col("Mode", 20),
            col("Target", 24),
            col("DB", 12),
            col("User", 12),
            num_col("Xact", 7),
            col("Query", 0),
        ],
        rows=rows,
    )


# --- W: 대기 이벤트 표본 -----------------------------------------------------------


def _waits(st: "ServerState") -> Table:
    samples = list(st.wait_samples)  # 최신이 앞
    rows: List[Row] = []
    if not samples:
        return Table(title="wait events (sampled from pg_stat_activity every refresh)",
                     columns=_WAIT_COLS, rows=rows, default_sort=(3, True))
    nsamp = len(samples)
    now = samples[0]
    keys = set()
    for smp in samples:
        keys.update(smp)
    grand = sum(sum(smp.values()) for smp in samples)
    for k in keys:
        vals = [smp.get(k, 0.0) for smp in samples]
        cur = now.get(k, 0.0)
        avg = sum(vals) / nsamp
        share = pct(sum(vals), grand)
        seen = pct(sum(1 for v in vals if v > 0), nsamp)
        wt = wait_type_of(k)
        if cur == 0:
            tone = Tone.DIM
        elif wt == "Lock":
            tone = Tone.WARN
        elif k == CPU:
            tone = Tone.GOOD
        else:
            tone = Tone.NORMAL
        rows.append(
            Row(
                [
                    s(wt if k != CPU else "CPU"),
                    s(wait_event_of(k) if k != CPU else "(running, not waiting)"),
                    n(cur, disp(cur)),
                    n(avg, f"{avg:.2f}"),
                    n(max(vals), disp(max(vals))),
                    n(share, fmt_pct(share)),
                    n(seen, fmt_pct(seen)),
                ],
                tone=tone,
            )
        )
    total_now = sum(now.values())
    secs = sum(st.wait_dts)
    return Table(
        title=(f"{disp(total_now)} backends active now │ averages over the last {nsamp} samples"
               f"{f' ({fmt_secs(secs)})' if secs else ''}; avg = average active sessions"),
        columns=_WAIT_COLS,
        rows=rows,
        default_sort=(3, True),
    )


_WAIT_COLS = [
    col("Type", 10),
    col("Event", 30),
    num_col("Now", 5),
    num_col("Avg", 7),
    num_col("Max", 5),
    num_col("Share", 7),
    num_col("Seen%", 7),
]


# --- S: 시간별 상태 ---------------------------------------------------------------


def _status_history(st: "ServerState") -> Table:
    rows = []
    for h in st.history:
        r, g = h.rates, h.gauges
        hit = r.hit_ratio
        rows.append(
            Row(
                [
                    s(h.time),
                    n(r.tps, fmt_rate(r.tps)),
                    n(r.commits, fmt_rate(r.commits)),
                    n(r.rollbacks, fmt_rate(r.rollbacks)),
                    n(r.tup_returned, fmt_rate(r.tup_returned)),
                    n(r.tup_fetched, fmt_rate(r.tup_fetched)),
                    n(r.tup_inserted, fmt_rate(r.tup_inserted)),
                    n(r.tup_updated, fmt_rate(r.tup_updated)),
                    n(r.tup_deleted, fmt_rate(r.tup_deleted)),
                    n(g.total_backends, disp(g.total_backends)),
                    n(g.active, disp(g.active)),
                    n(g.idle_in_txn, disp(g.idle_in_txn)),
                    n(g.lock_waiting, disp(g.lock_waiting)),
                    opt(hit, lambda v: f"{v:.1f}"),
                    n(r.blks_read, fmt_rate(r.blks_read)),
                    n(r.wal_bytes, fmt_bytes(r.wal_bytes)),
                    n(r.temp_bytes, fmt_bytes(r.temp_bytes)),
                    n(r.deadlocks, fmt_rate(r.deadlocks)),
                    n(r.checkpoints, fmt_rate(r.checkpoints)),
                ],
                tone=Tone.WARN if g.lock_waiting > 0 or r.deadlocks > 0 else Tone.NORMAL,
            )
        )
    return Table(
        title="one row per refresh, newest first; rates are per second",
        columns=[
            col("Time", 8),
            num_col("tps", 7),
            num_col("commit", 7),
            num_col("rollbk", 6),
            num_col("ret", 7),
            num_col("fetch", 7),
            num_col("ins", 6),
            num_col("upd", 6),
            num_col("del", 6),
            num_col("conn", 5),
            num_col("act", 4),
            num_col("idlTx", 5),
            num_col("lockW", 5),
            num_col("hit%", 5),
            num_col("blkRd", 6),
            num_col("WAL", 7),
            num_col("temp", 7),
            num_col("dlck", 5),
            num_col("ckpt", 5),
        ],
        rows=rows,
        sortable=False,
    )


# --- B: 버퍼 / 체크포인트 / WAL ------------------------------------------------------


def _buffers(st: "ServerState") -> Table:
    rows: List[Row] = []
    cur = st.status
    if cur is not None:
        g = Gauges.from_status(cur)
        r = _rates(st)
        bs = g.block_size

        def row(name: str, value: str = "", rate: Optional[str] = None, tone: Tone = Tone.NORMAL) -> None:
            rows.append(Row([s(name), s(value), s(rate or "")], tone=tone))

        def rate(name: str, attr: str, total_path: Optional[Tuple[str, str]] = None,
                 blocks: bool = False, tone: Callable[[float], Tone] = lambda v: Tone.NORMAL) -> None:
            v = getattr(r, attr) if r else None
            total = string(cur, list(total_path)) if total_path else ""
            if total_path and total == "":
                total = "n/a"
            elif total and blocks:
                total = f"{fmt_num(float(total))} ({fmt_bytes(float(total) * bs)})"
            elif total:
                total = fmt_num(float(total))
            text = None if v is None else (f"{fmt_bytes(v * bs)}/s" if blocks else f"{fmt_rate(v)}/s")
            row(name, total, text, tone(v or 0.0))

        hit = r.hit_ratio if r else None
        row("shared_buffers", fmt_bytes(g.shared_buffers))
        row("buffer hit ratio (since stats reset)", fmt_pct(g.hit_ratio),
            None if hit is None else f"{fmt_pct(hit)} now",
            Tone.WARN if (hit if hit is not None else g.hit_ratio) < 90 else Tone.NORMAL)
        rate("blocks read (from OS / disk)", "blks_read", ("db", "blks_read"), blocks=True)
        rate("blocks hit (shared buffers)", "blks_hit", ("db", "blks_hit"), blocks=True)
        rate("block read time ms (track_io_timing)", "blk_read_ms", ("db", "blk_read_time"))
        rate("block write time ms", "blk_write_ms", ("db", "blk_write_time"))
        rate("checkpoints timed", "ckpt_timed", ("bgw", "ckpt_timed"))
        # 요청된 체크포인트가 잦으면 max_wal_size가 작다는 뜻이다.
        rate("checkpoints requested", "ckpt_req", ("bgw", "ckpt_req"),
             tone=lambda v: Tone.WARN if v > 0 else Tone.NORMAL)
        rate("checkpoint write time ms", "ckpt_write_ms", ("bgw", "ckpt_write_ms"))
        rate("checkpoint sync time ms", "ckpt_sync_ms", ("bgw", "ckpt_sync_ms"))
        rate("buffers written by checkpointer", "buf_ckpt", ("bgw", "buf_ckpt"), blocks=True)
        rate("buffers written by bgwriter", "buf_clean", ("bgw", "buf_clean"), blocks=True)
        rate("bgwriter stopped (maxwritten_clean)", "maxwritten_clean", ("bgw", "maxwritten_clean"),
             tone=lambda v: Tone.WARN if v > 0 else Tone.NORMAL)
        if num(cur, ["version_num"]) < 170000:
            # 백엔드가 직접 쓰는 일이 많으면 shared_buffers / bgwriter 가 부족하다.
            rate("buffers written by backends", "buf_backend", ("bgw", "buf_backend"), blocks=True)
        rate("buffers allocated", "buf_alloc", ("bgw", "buf_alloc"), blocks=True)
        row("WAL generated", "", None if r is None else f"{fmt_bytes(r.wal_bytes)}/s")
        if cur.get("walstat") is not None:
            rate("WAL records", "wal_records", ("walstat", "wal_records"))
            rate("WAL full page images", "wal_fpi", ("walstat", "wal_fpi"))
            rate("WAL buffers full (wal_buffers too small)", "wal_buffers_full",
                 ("walstat", "wal_buffers_full"), tone=lambda v: Tone.WARN if v > 0 else Tone.NORMAL)
        rate("temp files", "temp_files", ("db", "temp_files"))
        row("temp bytes", fmt_bytes(float(string(cur, ["db", "temp_bytes"]) or 0)),
            None if r is None else f"{fmt_bytes(r.temp_bytes)}/s",
            Tone.WARN if r and r.temp_bytes > 0 else Tone.NORMAL)
        for name, value in st.settings:
            row(f"setting {name}", value, tone=Tone.DIM)
    return Table(
        title="shared buffers, background writer, checkpointer and WAL (totals since stats reset)",
        columns=[col("Metric", 44), num_col("Total", 26), num_col("Rate", 16)],
        rows=rows,
        sortable=False,
    )


# --- R: 복제 ---------------------------------------------------------------------


def _replication(st: "ServerState") -> Table:
    title = "replication"
    rows: List[Row] = []
    rp = st.repl
    if rp is not None:
        if rp.error:
            title = f"not available: {rp.error}"
        else:
            counts = {}
            for x in rp.rows:
                counts[x.kind] = counts.get(x.kind, 0) + 1
            parts = [f"{v} {k}{'s' if v != 1 else ''}" for k, v in counts.items()]
            title = f"this server is a {rp.role} │ " + (", ".join(parts) if parts else
                                                         "no replicas, slots or wal receiver")
            for m in rp.rows:
                lag = m.replay_lag
                if m.kind == "slot":
                    big = (m.retained or 0) >= 1 << 30
                    tone = Tone.BAD if not m.active and big else Tone.WARN if not m.active else Tone.NORMAL
                elif m.kind == "receiver" and m.state != "streaming":
                    tone = Tone.BAD
                elif m.kind == "replica" and m.state != "streaming":
                    tone = Tone.WARN
                elif lag is not None and lag >= 60.0:
                    tone = Tone.BAD
                elif lag is not None and lag >= 10.0:
                    tone = Tone.WARN
                else:
                    tone = Tone.GOOD if m.kind != "slot" else Tone.NORMAL
                rows.append(
                    Row(
                        [
                            s(m.kind),
                            s(m.name),
                            s(m.addr),
                            s(m.state),
                            s(m.sync),
                            opt(m.sent_bytes, fmt_bytes),
                            opt(m.write_bytes, fmt_bytes),
                            opt(m.flush_bytes, fmt_bytes),
                            opt(m.replay_bytes, fmt_bytes),
                            opt(m.write_lag, fmt_secs),
                            opt(m.replay_lag, fmt_secs),
                            opt(m.retained, fmt_bytes),
                        ],
                        tone=tone,
                        detail=m.raw,
                        title=f"{m.kind} {m.name}",
                    )
                )
    return Table(
        title=title,
        columns=[
            col("Type", 8),
            col("Name", 20),
            col("Address", 22),
            col("State", 10),
            col("Sync", 9),
            num_col("Sent", 8),
            num_col("Write", 8),
            num_col("Flush", 8),
            num_col("Replay", 8),
            num_col("WrLag", 7),
            num_col("ReplayLag", 9),
            num_col("Retained", 9),
        ],
        rows=rows,
    )


# --- I: 테이블 I/O와 활동 ------------------------------------------------------------


def _tables(st: "ServerState", show_all: bool) -> Table:
    rows = []
    bs = Gauges.from_status(st.status).block_size if st.status else 8192.0
    hidden = 0
    for t in st.tables:
        if not show_all and st.tables_ready and t.activity() == 0:
            hidden += 1
            continue
        rd, hit = t.blks_read(), t.blks_hit()
        hit_pct = pct(hit, rd + hit) if rd + hit else None
        upd = t.get("n_tup_upd")
        hot = pct(t.get("n_tup_hot_upd"), upd) if upd else None
        dead_pct = pct(t.t.dead, t.t.live + t.t.dead)
        seq = t.get("seq_scan")
        if rd * bs >= 50 * 1024 * 1024:
            tone = Tone.WARN
        elif seq > 0 and t.get("seq_tup_read") > 100000:
            tone = Tone.WARN  # 큰 순차 스캔
        else:
            tone = Tone.NORMAL
        rows.append(
            Row(
                [
                    s(t.t.name),
                    n(seq, fmt_rate(seq)),
                    n(t.get("seq_tup_read"), fmt_rate(t.get("seq_tup_read"))),
                    n(t.get("idx_scan"), fmt_rate(t.get("idx_scan"))),
                    n(t.get("idx_tup_fetch"), fmt_rate(t.get("idx_tup_fetch"))),
                    n(t.get("n_tup_ins"), fmt_rate(t.get("n_tup_ins"))),
                    n(upd, fmt_rate(upd)),
                    opt(hot, lambda v: f"{v:.0f}%"),
                    n(t.get("n_tup_del"), fmt_rate(t.get("n_tup_del"))),
                    n(rd * bs, fmt_bytes(rd * bs)),
                    opt(hit_pct, lambda v: f"{v:.1f}"),
                    n(t.t.live, fmt_num(t.t.live)),
                    n(t.t.dead, fmt_num(t.t.dead)),
                    n(dead_pct, f"{dead_pct:.1f}"),
                ],
                tone=tone,
                detail=t.t.raw,
                title=f"table {t.t.name}",
            )
        )
    db = string(st.status, ["dbname"]) if st.status else ""
    if st.tables_ready:
        title = f"tables in database '{db}', per second over the last interval" + (
            f" ({hidden} idle hidden; i = show all)" if hidden else "")
    else:
        title = f"tables in database '{db}' — collecting baseline… (rates appear after the second sample)"
    return Table(
        title=title,
        columns=[
            col("Table", 0),
            num_col("Seq/s", 7),
            num_col("SeqTup/s", 9),
            num_col("Idx/s", 7),
            num_col("IdxTup/s", 9),
            num_col("Ins/s", 7),
            num_col("Upd/s", 7),
            num_col("HOT", 4),
            num_col("Del/s", 7),
            num_col("Read/s", 8),
            num_col("Hit%", 5),
            num_col("Live", 7),
            num_col("Dead", 7),
            num_col("Dead%", 5),
        ],
        rows=rows,
        default_sort=(2, True) if st.tables_ready else (11, True),
    )


# --- P: pg_stat_statements --------------------------------------------------------


def _statements(st: "ServerState", show_all: bool) -> Table:
    rows = []
    hidden = 0
    for q in st.queries:
        if not show_all and st.queries_ready and q.calls == 0:
            hidden += 1
            continue
        c = q.q
        avg = c.total_ms / c.calls if c.calls else 0.0
        hit = pct(c.blks_hit, c.blks_hit + c.blks_read) if c.blks_hit + c.blks_read else None
        rows.append(
            Row(
                [
                    n(q.calls, fmt_rate(q.calls)),
                    n(q.time_ms, fmt_rate(q.time_ms)),
                    n(avg, fmt_ms(avg)),
                    n(q.rows, fmt_rate(q.rows)),
                    n(c.calls, fmt_num(c.calls)),
                    n(c.total_ms, fmt_secs(c.total_ms / 1000.0)),
                    opt(hit, lambda v: f"{v:.1f}"),
                    n(c.temp_written, fmt_num(c.temp_written)),
                    s(c.db),
                    s(c.user),
                    s(c.text),
                ],
                tone=Tone.WARN if q.time_ms >= 500 else Tone.NORMAL,
                detail=c.raw,
                title=f"queryid {string(c.raw, ['queryid'])}",
            )
        )
    if st.queries_error:
        title = f"not available: {st.queries_error}"
        sort: Sort = (5, True)
    elif st.queries_ready:
        title = "top 200 statements by total time; rates over the last interval (min 5s)" + (
            f" ({hidden} idle hidden; i = show all)" if hidden else "")
        sort = (1, True)
    else:
        title = "top 200 statements by total time (rates appear after the second sample, ≥5s)"
        sort = (5, True)
    return Table(
        title=title,
        columns=[
            num_col("Calls/s", 8),
            num_col("Time/s", 8),
            num_col("AvgTime", 9),
            num_col("Rows/s", 8),
            num_col("Calls", 8),
            num_col("Total", 7),
            num_col("Hit%", 5),
            num_col("TempBlk", 7),
            col("DB", 12),
            col("User", 12),
            col("Query", 0),
        ],
        rows=rows,
        default_sort=sort,
    )


# --- D: 데이터베이스 --------------------------------------------------------------


def _databases(st: "ServerState") -> Table:
    g = Gauges.from_status(st.status) if st.status else Gauges()
    bs = g.block_size
    freeze = g.freeze_max_age or 200_000_000.0
    total = sum(d.d.size or 0.0 for d in st.dbs)
    rows = []
    for d in st.dbs:
        db = d.d
        rd, hit = d.get("blks_read"), d.get("blks_hit")
        hit_pct = pct(hit, rd + hit) if rd + hit else None
        if db.xid_age >= 1_500_000_000:
            tone = Tone.BAD
        elif db.xid_age >= freeze:
            tone = Tone.WARN
        elif not db.allow_conn or db.template:
            tone = Tone.DIM
        else:
            tone = Tone.NORMAL
        rows.append(
            Row(
                [
                    s(db.name),
                    opt(db.size, fmt_bytes),
                    n(db.backends, disp(db.backends)),
                    n(db.conn_limit, "" if db.conn_limit < 0 else str(db.conn_limit)),
                    n(d.tps(), fmt_rate(d.tps())),
                    n(d.get("xact_rollback"), fmt_rate(d.get("xact_rollback"))),
                    n(rd * bs, fmt_bytes(rd * bs)),
                    opt(hit_pct, lambda v: f"{v:.1f}"),
                    n(d.get("tup_returned"), fmt_rate(d.get("tup_returned"))),
                    n(d.get("temp_bytes"), fmt_bytes(d.get("temp_bytes"))),
                    n(db.c.get("deadlocks", 0.0), fmt_num(db.c.get("deadlocks", 0.0))),
                    n(db.c.get("conflicts", 0.0), fmt_num(db.c.get("conflicts", 0.0))),
                    n(db.xid_age, fmt_num(db.xid_age)),
                    n(pct(db.xid_age, freeze), fmt_pct(pct(db.xid_age, freeze))),
                ],
                tone=tone,
                detail=db.raw,
                title=f"database {db.name}",
            )
        )
    title = (f"{len(st.dbs)} databases, {fmt_bytes(total)} │ rates per second │ "
             f"Frz% = xid age / autovacuum_freeze_max_age ({fmt_num(freeze)})")
    if not st.dbs_ready and st.dbs:
        title += " │ rates appear after the second sample"
    return Table(
        title=title,
        columns=[
            col("Database", 0),
            num_col("Size", 8),
            num_col("Conns", 5),
            num_col("Limit", 5),
            num_col("TPS", 7),
            num_col("Rollbk/s", 8),
            num_col("Read/s", 8),
            num_col("Hit%", 5),
            num_col("Ret/s", 7),
            num_col("Temp/s", 7),
            num_col("Dlocks", 6),
            num_col("Confl", 5),
            num_col("XidAge", 7),
            num_col("Frz%", 6),
        ],
        rows=rows,
        default_sort=(1, True),
    )


# --- V: vacuum --------------------------------------------------------------------


def _vacuum(st: "ServerState") -> Table:
    g = Gauges.from_status(st.status) if st.status else Gauges()
    freeze = g.freeze_max_age or 200_000_000.0
    rows = []
    running = 0
    for v in st.vacuum:
        vac = ""
        if v.vac_pid:
            running += 1
            who = "autovacuum" if v.vac_auto else "VACUUM"
            vac = (f"{who} pid {v.vac_pid}: {v.vac_phase} {v.vac_pct or 0:.0f}%"
                   f"{f' ({fmt_secs(v.vac_secs)})' if v.vac_secs is not None else ''}")
        if v.vac_pid:
            tone = Tone.GOOD
        elif v.xid_age >= freeze:
            tone = Tone.BAD
        elif v.dead_pct >= 20 and v.dead >= 10000:
            tone = Tone.WARN
        else:
            tone = Tone.NORMAL
        rows.append(
            Row(
                [
                    s(v.name),
                    opt(v.size, fmt_bytes),
                    n(v.live, fmt_num(v.live)),
                    n(v.dead, fmt_num(v.dead)),
                    n(v.dead_pct, f"{v.dead_pct:.1f}"),
                    n(v.mod_since_analyze, fmt_num(v.mod_since_analyze)),
                    Cell(fmt_secs(v.last_vacuum) if v.last_vacuum is not None else "never",
                         v.last_vacuum if v.last_vacuum is not None else 1e12),
                    Cell(fmt_secs(v.last_analyze) if v.last_analyze is not None else "never",
                         v.last_analyze if v.last_analyze is not None else 1e12),
                    n(v.autovacuum_count, fmt_num(v.autovacuum_count)),
                    n(v.xid_age, fmt_num(v.xid_age)),
                    n(pct(v.xid_age, freeze), fmt_pct(pct(v.xid_age, freeze))),
                    s(vac),
                ],
                tone=tone,
                detail=v.raw,
                title=f"table {v.name}",
            )
        )
    db = string(st.status, ["dbname"]) if st.status else ""
    return Table(
        title=(f"tables in database '{db}' by dead tuples │ {running} vacuums running here, "
               f"{disp(g.autovacuum)} autovacuum workers on the server │ last vacuum / analyze = age"),
        columns=[
            col("Table", 30),
            num_col("Size", 8),
            num_col("Live", 7),
            num_col("Dead", 7),
            num_col("Dead%", 6),
            num_col("ModAnlz", 7),
            num_col("LastVac", 8),
            num_col("LastAnlz", 8),
            num_col("AutoVac", 7),
            num_col("XidAge", 7),
            num_col("Frz%", 6),
            col("Vacuum in progress", 0),
        ],
        rows=rows,
        default_sort=None,  # 쿼리 순서: 진행 중인 vacuum 먼저, 그다음 dead tuple 많은 순
    )


def to_tsv(t: Table, with_header: bool) -> str:
    """batch 모드용 탭 구분 출력."""
    out = []
    if with_header:
        out.append("\t".join(c.title for c in t.columns) + "\n")
    for r in t.rows:
        out.append(
            "\t".join(c.text.replace("\t", " ").replace("\n", " ") for c in r.cells) + "\n"
        )
    return "".join(out)
