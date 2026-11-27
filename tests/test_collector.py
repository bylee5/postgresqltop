from postgresqltop.collector import (
    ConnectOpts,
    Settings,
    conn_kwargs,
    mask_kwargs,
    needs_password,
    plan,
    repl_receiver_sql,
    repl_slots_sql,
    short_err,
    statements_sql,
    status_sql,
)
from postgresqltop.model import Mode


class FakePgError(Exception):
    def __init__(self, msg, sqlstate=None):
        super().__init__(msg)
        self.sqlstate = sqlstate


def test_short_err_and_needs_password():
    e = FakePgError('connection failed: connection to server at "10.0.0.1", port 5432 failed:\n'
                    'FATAL:  password authentication failed for user "x"', "28P01")
    assert short_err(e) == ('connection failed: connection to server at "10.0.0.1", port 5432 failed: '
                            'FATAL: password authentication failed for user "x"')
    assert needs_password(e)
    assert needs_password(FakePgError("fe_sendauth: no password supplied"))
    assert not needs_password(FakePgError("connection refused"))
    assert short_err(ValueError("")) == "ValueError"


def test_conn_kwargs():
    kw = conn_kwargs(ConnectOpts(host="db1", port="5433", user="mon", password="p w", sslmode="require",
                                 params={"target_session_attrs": "read-write"}))
    assert kw == {"dbname": "postgres", "application_name": "postgresqltop", "connect_timeout": 5,
                  "host": "db1", "port": "5433", "user": "mon", "password": "p w", "sslmode": "require",
                  "target_session_attrs": "read-write"}
    assert mask_kwargs(kw)["password"] == "***"
    # 지정하지 않은 값은 libpq 기본값(PGHOST, PGUSER, ~/.pgpass 등)에 맡긴다
    kw = conn_kwargs(ConnectOpts(dbname="app", params={"application_name": "x"}))
    assert kw == {"dbname": "app", "application_name": "x", "connect_timeout": 5}


def test_version_specific_sql():
    assert "pg_stat_checkpointer" in status_sql(170000) and "pg_stat_wal" in status_sql(170000)
    s16 = status_sql(160000)
    assert "pg_stat_checkpointer" not in s16 and "checkpoints_timed" in s16 and "FROM pg_stat_wal)" in s16
    assert "FROM pg_stat_wal)" not in status_sql(130000)
    assert "'{}'::json" in s16  # f-string 중괄호가 제대로 이스케이프됐다
    assert "total_exec_time" in statements_sql(130000, "public") and "toplevel" not in statements_sql(130000, "x")
    assert "total_time" in statements_sql(120000, "public")
    assert "s.toplevel" in statements_sql(160000, "public")
    assert '"we""ird".pg_stat_statements' in statements_sql(160000, 'we"ird')
    assert "wal_status" in repl_slots_sql(130000) and "s.wal_status" not in repl_slots_sql(120000)
    assert "sender_host" in repl_receiver_sql(110000) and "sender_host" not in repl_receiver_sql(100000)


def test_plan():
    s = Settings(server=0, mode=Mode.QUERIES, interval=1.0, paused=False, show_idle=False)
    assert plan(s, 0, 0) == (Mode.QUERIES, 1.0)
    assert plan(s, 1, 0) == (Mode.STATUS, 5.0)
    assert plan(s, 1, 3) == (Mode.STATUS, 20.0)
    assert plan(s, 1, 10) == (Mode.STATUS, 30.0)
    a = Settings(server=0, mode=Mode.OVERVIEW, interval=2.0, paused=False, show_idle=False)
    assert plan(a, 3, 0) == (Mode.OVERVIEW, 2.0)
