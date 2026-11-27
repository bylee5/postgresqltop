"""postgresqltop — innotop 스타일의 PostgreSQL 실시간 모니터. CLI 진입점과 batch 모드."""

from __future__ import annotations

import argparse
import datetime as _dt
import errno
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from . import __version__, config, views
from .app import App
from .collector import CollectError, Collector, needs_password
from .model import Mode

EPILOG = """\
MODES: Q queries, T transactions, L blocking / lock waits, W wait events,
       S status over time, B buffers / checkpoints / WAL, R replication,
       I table I/O, P top statements (pg_stat_statements), D databases,
       V vacuum / wraparound, A all servers

SERVERS: a target is a server address, or a server / group name from the config file
  (~/.postgresqltop.ini, or --config / POSTGRESQLTOP_CONFIG). See --list.
  address:  [user@]host[:port][/dbname]
            /unix/socket/dir[:port]
            postgresql://[user[:password]@][host][:port][/dbname][?sslmode=require&...]
  Without a target, libpq defaults are used (PGHOST, PGPORT, PGUSER, unix socket).

PASSWORDS are never read from the config file. Lookup order:
  -P, password_env, POSTGRESQLTOP_PASSWORD_<NAME>, keyring, PGPASSWORD / ~/.pgpass,
  then a prompt if the server asks for one

EXAMPLES:
  postgresqltop                                   (libpq defaults, like psql)
  postgresqltop db1                               (db1:5432, database postgres)
  postgresqltop monitor@db1:5433/appdb            (user, port and database)
  postgresqltop "postgresql://monitor@db1/postgres?sslmode=require"
  postgresqltop prod-primary                      (name from the config file)
  postgresqltop -g prod                           (every server in group prod)
  postgresqltop pg-primary --expand               (also every streaming standby)
  postgresqltop db1 db2 db3                       (press n / w to switch, A for overview)
  postgresqltop -b -m S -c 10 -i 1                (vmstat-like batch output)
  postgresqltop -b -m A -g prod -c 0 -i 10        (all servers, every 10s)
"""


def _mode(s: str) -> Mode:
    if len(s) != 1:
        raise argparse.ArgumentTypeError("mode is a single letter: Q T L W S B R I P D V A")
    m = Mode.from_key(s)
    if m is None:
        raise argparse.ArgumentTypeError(f"unknown mode '{s}'")
    return m


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="postgresqltop",
        description="innotop-style real-time monitor for PostgreSQL",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "targets",
        nargs="*",
        metavar="TARGET",
        help="server address, or server / group name from the config file "
        "[default: config 'default', or libpq defaults (PGHOST, ...)]",
    )
    p.add_argument("-g", "--group", action="append", default=[], help="monitor every server in a config group (repeatable)")
    p.add_argument("--config", help="config file (default ~/.postgresqltop.ini or env POSTGRESQLTOP_CONFIG)")
    p.add_argument("--list", action="store_true", help="list servers from the config file and exit")
    p.add_argument("--expand", action="store_true", help="also monitor every streaming standby of the given servers")
    p.add_argument("-i", "--interval", type=float, help="refresh interval in seconds (default 2)")
    p.add_argument("-m", "--mode", type=_mode, help="start mode: Q T L W S B R I P D V A (default Q; A for several servers)")
    p.add_argument("-U", "--user", help="user name (overrides the address / config)")
    p.add_argument("-P", "--password", help="password (overrides everything else; prefer PGPASSWORD or ~/.pgpass)")
    p.add_argument("-p", "--port", help="port (overrides the address)")
    p.add_argument("-d", "--dbname", help="database to connect to (default postgres; I, P and V modes show this database)")
    p.add_argument("--sslmode", choices=list(config.SSLMODES), help="libpq sslmode")
    p.add_argument("--idle", action="store_true", default=None, help="start with idle / background backends shown")
    p.add_argument("-b", "--batch", action="store_true", help="non-interactive mode: tab-separated output instead of the TUI")
    p.add_argument("-c", "--count", type=int, default=1, help="batch iterations (0 = forever, default 1)")
    p.add_argument("-V", "--version", action="version", version=f"postgresqltop {__version__}")
    return p


def friendly_error(server: str, e: BaseException) -> str:
    """흔한 접속 실패를 짧고 조치 가능한 메시지로 바꾼다."""
    msg = str(e)
    low = msg.lower()
    if "password authentication failed" in low or "no password supplied" in low:
        return (
            f"{server}: authentication failed ({msg}).\n"
            "  Check the user / password:\n"
            "    postgresqltop HOST -U USER        (password from PGPASSWORD, ~/.pgpass or prompt)\n"
            "    or set user / password_env for the server in ~/.postgresqltop.ini"
        )
    if "pg_hba.conf" in low:
        return (
            f"{server}: rejected by pg_hba.conf ({msg}).\n"
            "  Add a host line for this client / user / database to pg_hba.conf and reload,\n"
            "  or use --sslmode require if only hostssl entries exist."
        )
    if "does not exist" in low and "database" in low:
        return f"{server}: {msg}\n  Choose an existing database with -d (default: postgres)."
    if "ssl" in low or "certificate" in low:
        return (
            f"{server}: SSL problem ({msg}).\n"
            "  Use --sslmode (disable / prefer / require / verify-full) or set sslrootcert in params."
        )
    if "permission denied" in low or "must be" in low:
        return (
            f"{server}: not authorized ({msg}).\n"
            "  Grant the monitoring role pg_monitor (GRANT pg_monitor TO monitor),\n"
            "  plus pg_signal_backend to cancel / terminate other users' backends."
        )
    if ("could not connect" in low or "connection refused" in low or "timeout" in low
            or "could not translate host" in low or "no such file" in low):
        return (
            f"{server}: cannot connect ({msg}).\n"
            "  Check host / port, firewall, listen_addresses and that PostgreSQL is running."
        )
    return f"cannot query {server}: {msg}"


def probe(names: List[str], collectors: List[Collector], keys: List[str],
          pw: config.PasswordSource) -> Dict[int, CollectError]:
    """모든 서버에 동시에 접속해 본다. 서버가 비밀번호를 요구하면 (터미널이면) 물어본 뒤 다시 접속한다.
    접속에 실패한 서버의 오류를 반환한다 (연결은 수집기에 남는다)."""

    def one(c: Collector) -> Optional[CollectError]:
        try:
            c.server_status()
            return None
        except CollectError as e:
            return e

    with ThreadPoolExecutor(max_workers=max(1, min(32, len(collectors)))) as pool:
        results = list(pool.map(one, collectors))
    errors: Dict[int, CollectError] = {}
    for i, (c, err) in enumerate(zip(collectors, results)):
        if err is not None and c.opts.password is None and needs_password(err):
            try:
                password = pw.ask(keys[i] or names[i], c.opts.user)
            except EOFError:
                password = None
            if password is not None:
                c.opts.password = password
                err = one(c)
        if err is not None:
            errors[i] = err
    return errors


def open_targets(targets: List[config.Target], pw: config.PasswordSource,
                 warn=None) -> Tuple[List[Tuple[str, Collector]], Dict[str, CollectError]]:
    """접속 대상마다 수집기를 만들고 접속해 본 뒤, expand 대상은 스트리밍 복제본도 추가한다.
    복제본은 프라이머리의 pg_stat_replication.client_addr에 같은 포트·인증 정보로 접속한다."""
    warn = warn or (lambda m: print(f"warning: {m}", file=sys.stderr))
    seeds = [Collector(t.opts) for t in targets]
    names = [t.label for t in targets]
    errors = probe(names, seeds, [t.key for t in targets], pw)
    out: List[Tuple[str, Collector]] = []
    extra: List[Tuple[str, Collector]] = []
    for i, (t, seed) in enumerate(zip(targets, seeds)):
        out.append((t.label, seed))
        if not t.expand:
            continue
        if i in errors:
            warn(f"{t.label}: cannot list standbys (not connected); monitoring it only")
            continue
        try:
            replicas = seed.replicas()
        except CollectError as e:
            warn(f"{t.label}: cannot list standbys ({e}); monitoring it only")
            continue
        if not replicas:
            warn(f"{t.label}: no streaming standbys with a TCP address are attached")
        for addr in replicas:
            extra.append((f"{t.label}/{addr}", Collector(replace(t.opts, host=addr))))
    if extra:
        errs = probe([n for n, _ in extra], [c for _, c in extra], [n for n, _ in extra], pw)
        for i, e in errs.items():
            warn(f"{extra[i][0]}: {e}")
    out += extra
    # 같은 대상이 여러 번 들어 있으면 한 번만 본다.
    seen, unique = set(), []
    for name, c in out:
        if name in seen:
            c.close()
            continue
        seen.add(name)
        unique.append((name, c))
    by_name = {names[i]: e for i, e in errors.items()}
    return unique, by_name


def _first_sample_wait(mode: Mode, interval: float) -> float:
    return max(interval, 5.0) if mode is Mode.STATEMENTS else interval


def run_batch(collector: Collector, name: str, mode: Mode, interval: float, count: int, idle: bool) -> None:
    """innotop의 비대화형 모드: 탭 구분 출력을 `count`회 반복한다."""
    app = App([name], mode, interval, idle)
    out = sys.stdout
    # 초당 값을 쓰는 모드는 기준 샘플이 먼저 필요하다.
    if mode in (Mode.STATUS, Mode.WAITS, Mode.BUFFERS, Mode.IO, Mode.STATEMENTS, Mode.DATABASES, Mode.LOCKS):
        app.servers[0].apply(collector.collect(mode, idle))
        time.sleep(_first_sample_wait(mode, interval))
    i = 0
    while True:
        app.servers[0].apply(collector.collect(mode, idle))
        table = app.table()
        if mode is Mode.STATUS:
            # vmstat 스타일: 헤더는 한 번만, 이후 샘플마다 한 줄.
            table.rows = table.rows[:1]
            out.write(views.to_tsv(table, i == 0))
        else:
            if i > 0:
                out.write("\n")
            out.write(f"# {_dt.datetime.now():%Y-%m-%d %H:%M:%S} {name} — {table.title}\n")
            out.write(views.to_tsv(table, True))
        out.flush()
        i += 1
        if count and i >= count:
            return
        time.sleep(_first_sample_wait(mode, interval))


def run_batch_overview(collectors: List[Collector], names: List[str], interval: float, count: int) -> None:
    """A 모드 batch: 모든 서버를 동시에 수집해 서버마다 한 줄씩 출력한다.
    응답하지 않는 서버는 Status 컬럼에 DOWN으로 나온다."""
    app = App(names, Mode.OVERVIEW, interval, False)
    out = sys.stdout

    def sample(pool: ThreadPoolExecutor) -> None:
        def one(c: Collector):
            try:
                return c.collect(Mode.OVERVIEW)
            except CollectError as e:
                return e

        for st, res in zip(app.servers, pool.map(one, collectors)):
            if isinstance(res, CollectError):
                st.error = str(res)
            else:
                st.apply(res)

    with ThreadPoolExecutor(max_workers=min(32, len(collectors))) as pool:
        sample(pool)  # 초당 값의 기준 샘플
        time.sleep(interval)
        i = 0
        while True:
            sample(pool)
            table = app.table()
            if i > 0:
                out.write("\n")
            out.write(f"# {_dt.datetime.now():%Y-%m-%d %H:%M:%S} — {views.overview_header(app.servers)[0]}\n")
            out.write(views.to_tsv(table, True))
            out.flush()
            i += 1
            if count and i >= count:
                return
            time.sleep(interval)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.list:
        print(config.describe(cfg))
        return 0

    interval = args.interval if args.interval is not None else (cfg.interval or 2.0)
    if not 0.1 <= interval <= 3600.0:
        print("error: --interval must be between 0.1 and 3600 seconds", file=sys.stderr)
        return 2
    if args.count < 0:
        print("error: --count must be 0 or more", file=sys.stderr)
        return 2
    if args.port is not None and not all(p.isdigit() for p in args.port.split(",")):
        print("error: --port must be a number", file=sys.stderr)
        return 2
    idle = args.idle if args.idle is not None else bool(cfg.idle)

    cli = config.CliAuth(
        user=args.user, password=args.password, dbname=args.dbname, port=args.port,
        sslmode=args.sslmode, expand=args.expand,
    )
    pw = config.PasswordSource()
    try:
        targets = config.resolve(args.targets, args.group, cfg, cli, pw)
        opened, errors = open_targets(targets, pw)
    except config.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):  # 비밀번호 입력 중 취소
        return 130
    names = [n for n, _ in opened]
    collectors = [c for _, c in opened]

    mode = args.mode or cfg.mode or (Mode.OVERVIEW if len(collectors) > 1 else Mode.QUERIES)

    # 서버가 하나뿐이면 접속할 수 없을 때 명확한 메시지와 함께 바로 종료한다.
    # 여러 대일 때는 죽은 서버가 있어도 시작하고, 화면에 DOWN으로 표시한 뒤 계속 재시도한다.
    if (len(collectors) == 1 or (args.batch and mode is not Mode.OVERVIEW)) and names[0] in errors:
        print(f"error: {friendly_error(names[0], errors[names[0]])}", file=sys.stderr)
        for c in collectors:
            c.close()
        return 1

    try:
        if args.batch:
            try:
                # 파이프/파일로 보낼 때는 로캘 코드페이지(예: cp949) 대신 UTF-8로 쓴다.
                if sys.stdout.isatty():
                    sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
                else:
                    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
            except (AttributeError, ValueError):
                pass
            if mode is Mode.OVERVIEW:
                run_batch_overview(collectors, names, interval, args.count)
            else:
                if len(collectors) > 1:
                    print(f"note: batch mode {mode.key} shows the first server only ({names[0]}); "
                          "use -m A for all servers", file=sys.stderr)
                run_batch(collectors[0], names[0], mode, interval, args.count, idle)
        else:
            from .ui import run_tui  # curses는 TUI에서만 필요하다

            run_tui(collectors, names, mode, interval, idle)
    except CollectError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except OSError as e:  # 예: postgresqltop -b ... | head
        # 파이프가 닫히면 POSIX는 EPIPE, Windows는 EINVAL로 실패한다
        if not (isinstance(e, BrokenPipeError) or (os.name == "nt" and e.errno == errno.EINVAL)):
            raise
        # 종료 시 stdout flush가 다시 실패하지 않게 devnull로 돌린다
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
    finally:
        for c in collectors:
            c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
