import time

from postgresqltop import views
from postgresqltop.app import QUIT, SETTINGS, App, Normal, Picker, Prompt, command
from postgresqltop.collector import ErrorMsg, Kill, KillTarget, Refresh, Snapshot, SnapshotMsg
from postgresqltop.model import DbRaw, Mode, QueryRaw, ReplRow, ReplStatus, Session, TableRaw, Txn, VacTable

START = 1_700_000_000.0


def status(ticks, commits=0, host="pg1", **kw):
    s = {
        "version_num": 160004, "version": "16.4 (Debian 16.4-1)", "now": START + ticks / 1000.0,
        "start_time": START - 3600, "in_recovery": False, "max_connections": 100,
        "shared_buffers": 128 * 1024 * 1024, "block_size": 8192, "cluster_name": host,
        "server_addr": "10.0.0.1/32", "port": 5432, "dbname": "postgres", "wal_lsn": ticks * 100,
        "max_xid_age": 1000, "freeze_max_age": 200_000_000, "lock_waits": 1,
        "db": {"commits": commits, "rollbacks": 0, "blks_read": ticks // 100, "blks_hit": ticks},
        "act": {"client": 7, "active": 2, "idle": 4, "idle_in_txn": 1, "lock_waiting": 1, "total": 12},
        "waits": {"Lock:transactionid": 1, "CPU": 1},
        "bgw": {"ckpt_timed": 1, "ckpt_req": 0, "buf_alloc": ticks},
        "walstat": None,
        "repl": {"replicas": 0}, "slots": {"slots": 0, "inactive": 0},
    }
    s.update(kw)
    return s


def sess(pid, secs, blockers=None, **kw):
    row = {"pid": pid, "state": "active", "backend_type": "client backend", "query_secs": secs,
           "state_secs": secs, "xact_secs": secs, "blockers": blockers, "query": f"SELECT {pid}",
           "datname": "shop", "usename": "app", "application_name": "web"}
    row.update(kw)
    return Session.from_row(row)


def snap(mode, ticks, **kw):
    return SnapshotMsg(0, Snapshot(mode=mode, status=status(ticks, ticks // 10), taken=time.monotonic(), **kw))


def new_app():
    return App(["a", "b"], Mode.QUERIES, 1.0, False)


def test_mode_switch_and_server_cycle():
    a = new_app()
    assert a.handle_key("S") == SETTINGS and a.mode is Mode.STATUS
    assert a.handle_key("S") == command(Refresh())
    assert a.handle_key("V") == SETTINGS and a.mode is Mode.VACUUM
    assert a.handle_key("n") == SETTINGS and a.server == 1
    a.handle_key("n")
    assert a.server == 0
    assert a.handle_key("q") == QUIT


def test_interval_prompt():
    a = new_app()
    a.handle_key("s")
    assert a.input == Prompt("interval", "1")
    a.handle_key("BACKSPACE")
    for c in "2.5":
        a.handle_key(c)
    assert a.handle_key("ENTER") == SETTINGS
    assert a.interval == 2.5 and a.input == Normal()


def test_queries_history_filter_kill_cancel():
    a = new_app()
    ss = [sess(51, 1), sess(52, 50), sess(53, 3, backend_type="autovacuum worker"),
          sess(54, 9, state="idle"), sess(55, 7, state="idle in transaction")]
    a.on_message(snap(Mode.QUERIES, 1000, sessions=ss))
    assert not a.cur().history
    a.on_message(snap(Mode.QUERIES, 3000, sessions=ss))
    assert len(a.cur().history) == 1 and a.cur().history[0].rates.commits == 100.0
    t = a.table()
    # 백그라운드·idle 숨김, idle in transaction은 보인다, 오래된 순
    assert [r.cells[0].text for r in t.rows] == ["52", "55", "51"]
    assert t.rows[1].tone is views.Tone.WARN and t.rows[1].cells[2].text == "idle in tx"
    assert "2 idle/background hidden" in t.title
    a.filter = "SELECT 51"
    assert len(a.table().rows) == 1
    a.filter = ""
    a.handle_key("k")
    assert isinstance(a.input, Prompt) and a.input.kind == "kill" and "terminate pid 52" in a.input.label
    assert a.handle_key("y") == command(Kill(0, KillTarget(52, "terminate")))
    a.handle_key("x")
    assert "cancel" in a.input.label
    assert a.handle_key("y") == command(Kill(0, KillTarget(52, "cancel")))
    a.handle_key("x")
    a.handle_key("n")  # 확인하지 않으면 아무것도 하지 않는다
    assert a.input == Normal()
    a.handle_key("r")
    assert a.table().rows[0].cells[0].text == "51"
    a.handle_key("i")
    assert len(a.table().rows) == 5


def test_locks_tree_and_txn_kill():
    a = new_app()
    a.handle_key("L")
    ss = [sess(61, 5, blockers=[60], wait_event_type="Lock", wait_event="transactionid",
               lock_type="transactionid", lock_mode="ShareLock", lock_target="xid 900"),
          sess(62, 4, blockers=[61, 60], wait_event_type="Lock", wait_event="tuple"),
          sess(60, 9, state="idle in transaction")]
    a.on_message(snap(Mode.LOCKS, 1000, sessions=ss))
    t = a.table()
    assert [r.cells[0].text for r in t.rows] == ["60", "  └ 61", "    └ 62"]
    assert t.rows[0].cells[2].text == "2" and t.rows[2].cells[1].text == "61,60"
    assert "1 blocking chains" in t.title
    a.handle_key("T")
    txns = [
        Txn.from_row({"pid": 70, "state": "idle in transaction", "xact_secs": 40, "state_secs": 30,
                      "backend_type": "client backend", "backend_xid": "901"}),
        Txn.from_row({"pid": 0, "state": "prepared", "prepared": True, "gid": "tx-1", "xact_secs": 100}),
        Txn.from_row({"pid": 71, "state": "active", "xact_secs": 1, "backend_type": "autovacuum worker"}),
    ]
    a.on_message(snap(Mode.TRANSACTIONS, 1000, txns=txns))
    t = a.table()
    assert [r.cells[0].text for r in t.rows] == ["2PC", "70"]  # autovacuum 숨김, 오래된 순
    assert "1 prepared" in t.title and "1 background hidden" in t.title
    assert t.rows[0].cells[-1].text == "PREPARED gid=tx-1" and t.rows[0].kill is None
    a.handle_key("DOWN")
    a.handle_key("k")
    assert "roll back" in a.input.label
    assert a.handle_key("Y") == command(Kill(0, KillTarget(70, "terminate", "transaction")))
    a.handle_key("HOME")
    a.handle_key("k")
    assert a.input == Normal()  # prepared 트랜잭션은 kill 대상이 아니다
    a.handle_key("i")
    assert len(a.table().rows) == 3


def test_rate_modes():
    a = new_app()
    t1 = {5: TableRaw.from_row({"relid": 5, "name": "public.orders", "seq_scan": 0, "seq_tup_read": 0,
                                "heap_blks_read": 0, "n_live_tup": 100})}
    t2 = {5: TableRaw.from_row({"relid": 5, "name": "public.orders", "seq_scan": 4, "seq_tup_read": 400,
                                "heap_blks_read": 10, "n_live_tup": 100})}
    q1 = {"1/10/7": QueryRaw.from_row({"dbid": 1, "userid": 10, "queryid": 7, "calls": 1, "total_ms": 1,
                                       "query": "SELECT 1"})}
    q2 = {"1/10/7": QueryRaw.from_row({"dbid": 1, "userid": 10, "queryid": 7, "calls": 11, "total_ms": 21,
                                       "query": "SELECT 1"})}
    d1 = {1: DbRaw.from_row({"oid": 1, "datname": "shop", "xact_commit": 0, "size": 1 << 30, "xid_age": 5})}
    d2 = {1: DbRaw.from_row({"oid": 1, "datname": "shop", "xact_commit": 20, "size": 1 << 30, "xid_age": 5})}
    a.on_message(SnapshotMsg(0, Snapshot(Mode.IO, status(1000), tables=t1, queries=q1, dbs=d1, taken=10.0)))
    assert not a.cur().tables_ready
    a.on_message(SnapshotMsg(0, Snapshot(Mode.IO, status(3000), tables=t2, queries=q2, dbs=d2, taken=12.0)))
    a.mode = Mode.IO
    row = a.table().rows[0]
    assert row.cells[1].text == "2.0" and row.cells[2].text == "200"  # seq/s, seq tup/s
    assert row.cells[9].text == "40.0K"  # 5 blocks/s * 8K
    a.mode = Mode.STATEMENTS
    row = a.table().rows[0]
    assert row.cells[0].text == "5.0" and row.cells[1].text == "10.0" and row.cells[2].text == "1.91ms"
    a.mode = Mode.DATABASES
    row = a.table().rows[0]
    assert row.cells[0].text == "shop" and row.cells[4].text == "10.0" and row.cells[1].text == "1.0G"
    a.mode = Mode.WAITS
    t = a.table()
    assert {r.cells[0].text for r in t.rows} == {"Lock", "CPU"}
    assert t.rows[0].cells[3].text == "1.00"
    a.on_message(SnapshotMsg(0, Snapshot(Mode.STATEMENTS, status(5000), queries_error="not installed")))
    a.mode = Mode.STATEMENTS
    assert "not installed" in a.table().title and not a.table().rows


def test_every_mode_builds_with_and_without_data():
    a = new_app()
    for m in Mode:
        a.mode = m
        a.table()
        views.header(a.cur())
    a.on_message(snap(Mode.STATUS, 1000))
    repl = ReplStatus("primary", [
        ReplRow.from_row("replica", {"name": "s1", "addr": "10.0.0.2", "state": "streaming",
                                     "sync": "async", "replay_bytes": 1024, "replay_lag": 0.5}),
        ReplRow.from_row("slot", {"name": "slot1", "state": "inactive", "active": False,
                                  "retained": 2 << 30}),
    ])
    vac = [VacTable.from_row({"relid": 1, "name": "public.t", "n_live_tup": 10, "n_dead_tup": 90,
                              "vac_pid": 99, "phase": "scanning heap", "heap_blks_total": 10,
                              "heap_blks_scanned": 5, "vac_backend": "autovacuum worker"})]
    a.on_message(SnapshotMsg(0, Snapshot(
        Mode.STATUS, status(2000, walstat={"wal_records": 1}), dbs={1: DbRaw.from_row({"oid": 1, "datname": "x"})},
        repl=repl, vacuum=vac, settings=[("work_mem", "4MB")])))
    for m in Mode:
        a.mode = m
        t = a.table()
        for r in t.rows:
            assert len(r.cells) == len(t.columns), f"{m} row width"
        assert len(views.header(a.cur())) == 4
    a.mode = Mode.REPLICATION
    t = a.table()
    assert [r.tone for r in t.rows] == [views.Tone.GOOD, views.Tone.BAD]
    a.mode = Mode.VACUUM
    assert "autovacuum pid 99: scanning heap 50%" in a.table().rows[0].cells[-1].text


def test_overview_and_picker():
    app = App(["prod/db1", "prod/db2", "stage"], Mode.OVERVIEW, 1.0, False)
    for ticks in (1000, 2000):
        for i in (0, 1):
            app.on_message(SnapshotMsg(i, Snapshot(Mode.OVERVIEW, status(ticks, ticks, host=f"DB{i}"))))
    app.on_message(ErrorMsg(2, "cannot connect: connection refused"))
    t = app.table()
    assert [r.server for r in t.rows] == [0, 1, 2]
    assert t.rows[2].cells[-1].text.startswith("DOWN")
    assert t.rows[0].cells[5].text == "1000"  # TPS
    assert all(len(r.cells) == len(t.columns) for r in t.rows)
    assert "2 up │ 1 down" in views.overview_header(app.servers)[0]
    app.handle_key("DOWN")
    assert app.handle_key("ENTER") == SETTINGS
    assert (app.server, app.mode) == (1, Mode.QUERIES)
    app.handle_key("A")
    app.handle_key("w")
    for c in "stag":
        app.handle_key(c)
    assert isinstance(app.input, Picker) and app.picker_matches(app.input.query) == [2]
    assert app.handle_key("ENTER") == SETTINGS and app.server == 2
    app.handle_key("w")
    app.handle_key("UP")
    assert app.input.sel == 1
    app.handle_key("ESC")
    assert app.input == Normal() and app.server == 2


def test_server_restart_resets_rates():
    a = new_app()
    a.on_message(snap(Mode.STATUS, 1000))
    a.on_message(SnapshotMsg(0, Snapshot(Mode.STATUS, status(2000, start_time=START + 5))))
    assert not a.cur().history  # 재시작 사이의 차이는 버린다
