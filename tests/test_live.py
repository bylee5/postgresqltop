"""실서버 테스트. POSTGRESQLTOP_TEST_DSN이 없으면 건너뛴다.

    POSTGRESQLTOP_TEST_DSN="postgresql://postgres:pw@localhost:5432/postgres" pytest -s tests/test_live.py

임시 테이블이 아닌 일반 테이블(postgresqltop_live_<pid>)을 만들고 끝나면 지운다."""

import os
import threading
import time

import pytest

from postgresqltop.app import App
from postgresqltop.collector import Collector, ConnectOpts, KillTarget
from postgresqltop.config import parse_address
from postgresqltop.model import Mode
from postgresqltop.ui import Buffer, UiState, draw

DSN = os.environ.get("POSTGRESQLTOP_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="POSTGRESQLTOP_TEST_DSN not set")


def opts():
    a = parse_address(DSN or "")
    return ConnectOpts(host=a.host, port=a.port, user=a.user, password=a.password,
                       dbname=a.dbname, sslmode=a.sslmode, params=a.params)


def client_conn(app_name="pytest-client"):
    import psycopg

    return psycopg.connect(DSN, autocommit=True, application_name=app_name)


def pid_of(conn) -> int:
    return int(conn.execute("SELECT pg_backend_pid()").fetchone()[0])


def test_all_modes_collect():
    c = Collector(opts())
    try:
        for m in Mode:
            snap = c.collect(m, show_idle=True)
            assert snap.status["version_num"] >= 100000, m
            assert snap.status["now"] > 0 and isinstance(snap.status["db"], dict)
        assert c.collect(Mode.BUFFERS).settings
        assert c.collect(Mode.DATABASES).dbs
    finally:
        c.close()


def test_blocking_idle_txn_cancel_and_terminate():
    table = f"postgresqltop_live_{os.getpid()}"
    setup = client_conn()
    setup.execute(f"DROP TABLE IF EXISTS {table}; CREATE TABLE {table} (id int PRIMARY KEY, v int); "
                  f"INSERT INTO {table} VALUES (1, 0)")
    holder = client_conn("pytest-holder")
    holder.autocommit = False
    holder.execute(f"UPDATE {table} SET v = v + 1 WHERE id = 1")  # 행 락을 쥔 채 idle in transaction
    head = pid_of(holder)

    waiter = client_conn("pytest-waiter")
    blocked = pid_of(waiter)
    result = {}

    def blocked_update():
        try:
            waiter.execute(f"UPDATE {table} SET v = v + 10 WHERE id = 1")
            result["rows"] = waiter.execute(f"SELECT v FROM {table} WHERE id = 1").fetchall()
        except Exception as e:  # pragma: no cover
            result["error"] = e

    t = threading.Thread(target=blocked_update, daemon=True)
    t.start()
    c = Collector(opts())
    try:
        app = App(["live"], Mode.LOCKS, 1.0, False)
        for _ in range(50):
            snap = c.collect(Mode.LOCKS)
            if any(s.pid == blocked and s.blocked_by == head for s in snap.sessions):
                break
            time.sleep(0.1)
        app.servers[0].apply(snap)
        rows = app.table().rows
        assert rows[0].cells[0].text == str(head), "head blocker first"
        mine = [r for r in rows if r.cells[0].key == float(blocked)]
        assert mine and mine[0].cells[1].text == str(head)
        assert mine[0].cells[5].text == "Lock:transactionid"
        assert mine[0].cells[6].text == "transactionid" and mine[0].cells[7].text == "ShareLock"

        # T 모드: holder의 트랜잭션이 idle in transaction으로 보인다
        txns = c.collect(Mode.TRANSACTIONS).txns
        mine_t = [x for x in txns if x.pid == head]
        assert mine_t and mine_t[0].idle and mine_t[0].xid

        # Q 모드: 막힌 백엔드와 blocked_by
        q = c.collect(Mode.QUERIES).sessions
        assert any(s.pid == blocked and s.blocked_by == head for s in q)

        # W 모드 표본에 Lock 대기가 잡힌다
        st = c.server_status()
        assert st["waits"].get("Lock:transactionid", 0) >= 1 and st["act"]["lock_waiting"] >= 1

        # 머리를 terminate하면 막힌 세션이 풀린다 (holder의 변경은 롤백)
        assert "terminated" in c.kill(KillTarget(head, "terminate", "transaction"))
        t.join(10)
        assert not t.is_alive() and "error" not in result
        assert result["rows"][0][0] == 10

        # cancel: 오래 걸리는 쿼리만 취소되고 연결은 남는다
        slow = client_conn("pytest-slow")
        slow_pid = pid_of(slow)
        err = {}

        def run_slow():
            try:
                slow.execute("SELECT pg_sleep(30)")
            except Exception as e:
                err["e"] = e

        t2 = threading.Thread(target=run_slow, daemon=True)
        t2.start()
        for _ in range(50):
            if any(s.pid == slow_pid and s.active for s in c.collect(Mode.QUERIES).sessions):
                break
            time.sleep(0.1)
        assert "cancelled" in c.kill(KillTarget(slow_pid, "cancel"))
        t2.join(10)
        assert type(err.get("e")).__name__ == "QueryCanceled"
        assert slow.execute("SELECT 1").fetchone()[0] == 1
        slow.close()
    finally:
        c.close()
        for conn in (holder, waiter):
            try:
                conn.close()
            except Exception:
                pass
        setup.execute(f"DROP TABLE IF EXISTS {table}")
        setup.close()


def test_live_screens(capsys):
    c = Collector(opts())
    app = App([DSN or ""], Mode.QUERIES, 1.0, True)
    try:
        for m in Mode:
            app.mode = m
            for _ in range(2):
                app.servers[0].apply(c.collect(m, True))
                time.sleep(0.2)
            buf = Buffer(200, 30)
            draw(app, buf, UiState())
            text = buf.text()
            assert m.title in text
            with capsys.disabled():
                out = f"\n----- {m.key} -----\n{text}\n"
                os.write(1, out.encode("utf-8", "replace"))
    finally:
        c.close()
