"""데모용 부하 생성기. postgresqltop 화면(Q T L W I P V)에 보일 작업을 만든다.

    python scripts/loadgen.py localhost                    (libpq 기본 사용자, PGPASSWORD / ~/.pgpass)
    python scripts/loadgen.py "postgresql://postgres:pw@db1:5432"

`postgresqltop_demo` 데이터베이스를 만들고 그 안에서만 작업한다. 운영 서버에는 쓰지 말 것.
Ctrl-C로 중지. --drop을 주면 끝날 때 데이터베이스를 지운다.

만드는 작업:
  - writer  : insert / update / delete 반복 (S, I, D 모드, W 모드의 WAL·IO 대기)
  - reader  : 인덱스 없는 컬럼으로 집계 조회 반복 (P 모드 상위 쿼리, I 모드 순차 스캔)
  - blocker : 행 락을 쥐고 몇 초씩 idle in transaction → 그 뒤에 막히는 세션들 (L, T 모드)
  - waiter  : blocker가 잡은 행을 update (L 모드 블로킹 트리, W 모드 Lock:transactionid)
  - slow    : 수 초 걸리는 CPU 쿼리 (Q 모드 Time 컬럼, x로 취소 / k로 종료해 보기)
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import threading
import time
from dataclasses import replace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import psycopg  # noqa: E402

from postgresqltop.collector import ConnectOpts, conn_kwargs  # noqa: E402
from postgresqltop.config import parse_address  # noqa: E402

DB = "postgresqltop_demo"
stop = threading.Event()


def connect(base: ConnectOpts, app: str, db: str = DB):
    o = replace(base, dbname=db, params={**base.params, "application_name": f"loadgen-{app}"})
    return psycopg.connect(autocommit=True, **conn_kwargs(o))


def setup(base: ConnectOpts) -> None:
    c = connect(base, "setup", base.dbname or "postgres")
    if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB,)).fetchone():
        c.execute(f'CREATE DATABASE "{DB}"')
    c.close()
    c = connect(base, "setup")
    c.execute(
        """
CREATE TABLE IF NOT EXISTS orders (id bigserial PRIMARY KEY, customer int NOT NULL,
                                   amount numeric(10,2) NOT NULL, note text,
                                   created timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS hot (id int PRIMARY KEY, v int NOT NULL);
INSERT INTO hot VALUES (1, 0), (2, 0) ON CONFLICT DO NOTHING;
"""
    )
    c.execute(
        "INSERT INTO orders (customer, amount, note) "
        "SELECT (random() * 999)::int, (random() * 100)::numeric(10,2), repeat('x', 50) "
        "FROM generate_series(1, 50000) WHERE (SELECT count(*) FROM orders) < 50000"
    )
    try:
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
    except psycopg.Error:
        pass  # shared_preload_libraries에 없으면 P 모드만 비어 있다
    c.close()


def loop(name: str, fn, base: ConnectOpts) -> None:
    while not stop.is_set():
        try:
            c = connect(base, name)
            c.execute("SET lock_timeout = '30s'")
            while not stop.is_set():
                fn(c)
        except psycopg.Error as e:
            if stop.is_set():
                return
            print(f"[{name}] {' '.join(str(e).split())[:160]}", file=sys.stderr)
            time.sleep(1)


def writer(c) -> None:
    c.execute("INSERT INTO orders (customer, amount) VALUES (%s, %s)", (random.randint(0, 999), random.random() * 100))
    c.execute("UPDATE orders SET amount = amount + 1 WHERE id = %s", (random.randint(1, 50000),))
    if random.random() < 0.3:
        c.execute("DELETE FROM orders WHERE id = (SELECT max(id) FROM orders) AND id > 60000")
    time.sleep(0.01)


def reader(c) -> None:
    c.execute("SELECT count(*), sum(amount) FROM orders WHERE customer = %s", (random.randint(0, 999),)).fetchall()
    time.sleep(0.05)


def blocker(c) -> None:
    # 락을 쥔 채 아무것도 하지 않는 트랜잭션 (idle in transaction)
    with c.transaction(force_rollback=True):
        c.execute("UPDATE hot SET v = v + 1 WHERE id = 1")
        stop.wait(random.uniform(5, 15))
    stop.wait(random.uniform(1, 4))


def waiter(c) -> None:
    c.execute("UPDATE hot SET v = v + 1 WHERE id = 1")
    time.sleep(0.2)


def slow(c) -> None:
    secs = random.uniform(3, 12)
    try:
        c.execute("SELECT count(*) FROM generate_series(1, 1000000000) "
                  "WHERE clock_timestamp() < now() + make_interval(secs => %s)", (secs,)).fetchall()
    except psycopg.errors.QueryCanceled:
        pass  # x(취소) 해 본 경우
    stop.wait(random.uniform(1, 3))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("server", nargs="?", default=os.environ.get("PGHOST", ""))
    p.add_argument("--drop", action="store_true", help="drop the demo database on exit")
    p.add_argument("--duration", type=float, default=0, help="stop after this many seconds (0 = until Ctrl-C)")
    a = p.parse_args()
    addr = parse_address(a.server)
    base = ConnectOpts(host=addr.host, port=addr.port, user=addr.user, password=addr.password,
                       dbname=addr.dbname, sslmode=addr.sslmode, params=addr.params)
    setup(base)
    workers = [("writer", writer)] * 3 + [("reader", reader)] * 2 + [("blocker", blocker)] + \
              [("waiter", waiter)] * 3 + [("slow", slow)]
    threads = [threading.Thread(target=loop, args=(n, fn, base), daemon=True) for n, fn in workers]
    for t in threads:
        t.start()
    print(f"generating load on {addr.label()} / {DB} with {len(threads)} sessions - Ctrl-C to stop")
    started = time.monotonic()
    try:
        while not a.duration or time.monotonic() - started < a.duration:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join(5)
    if a.drop:
        c = connect(base, "setup", base.dbname or "postgres")
        c.execute(f'DROP DATABASE IF EXISTS "{DB}" WITH (FORCE)')
        print(f"dropped {DB}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
