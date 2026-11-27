# postgresqltop

[innotop](https://github.com/innotop/innotop)과 [mongodbtop](https://github.com/bylee5/mongodbtop),
[mssqltop](https://github.com/bylee5/mssqltop)에서 이어지는, **Python으로 작성한 PostgreSQL용 실시간 모니터링 TUI**입니다.
innotop처럼 대문자 키 하나로 모드를 전환하고, 실행 중인 쿼리와 블로킹 체인을 보고, 문제 백엔드의 쿼리를 바로 취소하거나 연결을 끊을 수 있습니다.
TSV를 출력하는 비대화형(batch) 모드도 있습니다. PostgreSQL 10 이상을 지원합니다.

```
 postgresqltop  [L] Blocking & Lock Waits  │ server 1/1: localhost:5416  │ every 2s  │ 15:37:10
localhost:5432 │ PostgreSQL 16.4 │ primary │ up 2m10s │ conns 15/100 (15.0%) client 11 active 7 idle-in-tx 1 │ shared_buffers 128.0M hit 99.9%
tps 80.7 (commit 80.7 rollback 0) │ tup/s ret 2.90M fetch 768 ins 7.0 upd 7.0 del 0 │ temp 0B/s │ deadlocks/s 0
blks/s read 0 hit 39.2k (100.0%) │ WAL 5.6K/s │ checkpoints/min 0 │ buffers/s ckpt 0 clean 0 backend 0 alloc 0
longest xact 15s query 14s │ lock waits 3 │ oldest xmin age 1322 │ xid age 2071 (0.0%) │ autovacuum 0 │ replicas 0
 4 backends in 1 blocking chains (head blocker first) │ deadlocks/s 0 ──────────────────────────────────────────────
PID         BlkBy Blocking    Time State      Wait                  LockType      Mode           Target     Query
94                       3    5.4s idle in tx Client:ClientRead                                             UPDATE hot SET v = v + 1 WHERE id = 1
  └ 96         94        2    5.5s active     Lock:transactionid    transactionid ShareLock      xid 2032   UPDATE hot SET v = v + 1 WHERE id = 1
    └ 97       96             5.4s active     Lock:tuple            tuple         ExclusiveLock  hot (0,18) UPDATE hot SET v = v + 1 WHERE id = 1
    └ 95    96,97             5.2s active     Lock:tuple            tuple         ExclusiveLock  hot (0,18) UPDATE hot SET v = v + 1 WHERE id = 1
```

## 모드

| 키 | 모드 | 데이터 소스 | innotop 대응 |
|---|---|---|---|
| `Q` | 쿼리 목록 — 실행 중이거나 idle in transaction인 백엔드 (대기 이벤트, 막은 PID, 트랜잭션 경과) | `pg_stat_activity`, `pg_blocking_pids()` | Query List |
| `T` | 열린 트랜잭션 — **idle in transaction**, XID, xmin 나이, **prepared(2PC)** 트랜잭션 | `pg_stat_activity`, `pg_prepared_xacts` | InnoDB Transactions |
| `L` | 블로킹 체인 — 원인 백엔드(head blocker)부터 트리로, 기다리는 락의 종류·모드·대상(테이블, xid, 튜플) | `pg_blocking_pids()`, `pg_locks` | Locks |
| `W` | 대기 이벤트 — 갱신마다 표본을 뽑아 이벤트별 현재 수, 평균 활성 세션(AAS), 비중 | `pg_stat_activity.wait_event` | Command Summary |
| `S` | 갱신마다 한 줄씩 쌓이는 상태 추이 (vmstat 스타일) | `pg_stat_database` 등 | Variables & Status |
| `B` | 버퍼·체크포인트·WAL — 적중률, 블록 읽기, checkpointer / bgwriter / 백엔드 쓰기, WAL 생성량, temp, 주요 설정 | `pg_stat_bgwriter`, `pg_stat_checkpointer`(17+), `pg_stat_wal`(14+) | InnoDB Buffers |
| `R` | 복제 — 스탠바이별 sent/write/flush/replay 지연(바이트·시간), 복제 슬롯과 보유 WAL, 스탠바이의 WAL 수신기 | `pg_stat_replication`, `pg_replication_slots`, `pg_stat_wal_receiver` | Replication Status |
| `I` | 테이블 I/O — 테이블별 초당 순차/인덱스 스캔, 튜플 변경, HOT 비율, 블록 읽기, 적중률, dead tuple | `pg_stat_user_tables`, `pg_statio_user_tables` | InnoDB I/O |
| `P` | 상위 쿼리 — 초당 호출·실행 시간, 평균 시간, 적중률, temp (최소 5초 간격 조회) | `pg_stat_statements` | — |
| `D` | 데이터베이스 — 크기, 연결, TPS, 롤백, 읽기, 적중률, temp, 교착, 충돌, **XID 나이** | `pg_stat_database`, `pg_database` | — |
| `V` | vacuum — dead tuple, 마지막 (auto)vacuum / analyze, 진행 중인 vacuum 단계·진행률, 테이블 XID 나이 | `pg_stat_user_tables`, `pg_stat_progress_vacuum` | — |
| `A` | 전체 서버 요약 — 서버마다 한 줄 (역할, TPS, 활성, idle in tx, 락 대기, 적중률, WAL/s, 최장 트랜잭션, 복제 지연, XID 나이, DOWN) | 모든 서버의 상태 | — |

상단 헤더는 모든 모드에서 공통입니다: 서버·버전·역할(primary / standby)·업타임, 연결 수와 `max_connections` 대비 비율,
활성·idle in transaction 백엔드, shared_buffers와 적중률, TPS(commit / rollback), 초당 튜플 처리,
temp 파일, 교착 상태, 블록 읽기/적중, WAL 생성량, 분당 체크포인트, 버퍼 쓰기 주체(checkpointer / bgwriter / 백엔드),
가장 오래된 트랜잭션과 쿼리, 승인 대기 중인 락 수, 가장 오래된 xmin 나이, 데이터베이스 XID 나이(wraparound 대비 %),
autovacuum 작업자 수, 복제 지연(프라이머리는 가장 느린 스탠바이, 스탠바이는 자신의 재생 지연), 복제 슬롯.

모든 초당 값은 **서버 시계(`clock_timestamp()`) 기준 두 샘플의 차이**로 계산하므로 네트워크 지연에 영향받지 않고,
서버 재시작(`pg_postmaster_start_time()` 변경)도 감지합니다.
PostgreSQL은 누적 대기 통계가 없으므로 W 모드는 갱신할 때마다 `pg_stat_activity`를 표본 추출하고 최근 60개 표본의 평균을 보여 줍니다
(Avg = 그 이벤트에 있던 평균 세션 수. 갱신 주기가 짧을수록 정확합니다).

I, P, V 모드는 PostgreSQL 통계 뷰의 성격상 **접속한 데이터베이스**(`-d`, 기본 `postgres`)의 테이블·확장을 봅니다.
P 모드는 그 데이터베이스에 `pg_stat_statements` 확장이 있어야 하며, 결과에는 모든 데이터베이스의 쿼리가 나옵니다.

## 키

| 키 | 동작 |
|---|---|
| `Q T L W S B R I P D V A` | 모드 전환 (같은 키를 다시 누르면 즉시 새로고침) |
| `↑ ↓ PgUp PgDn Home End` | 행 선택 |
| `Enter` / `e` | 선택 행 상세 보기 (전체 쿼리 포함). **A 모드에서 `Enter`는 그 서버로 들어간다** (`e`는 상태 보기) |
| `k` | 선택한 백엔드 연결 종료 `pg_terminate_backend` (T 모드: 트랜잭션 롤백). `y`로 확인 |
| `x` | 선택한 백엔드의 실행 중인 쿼리만 취소 `pg_cancel_backend`. `y`로 확인 |
| `f` 또는 `/` | 부분 문자열 필터, `c` 필터 해제 |
| `<` `>` (`←` `→`) | 정렬 컬럼 변경, `r` 정렬 방향 반전 |
| `i` | idle / 백그라운드 백엔드, 활동 없는 테이블·쿼리 표시 토글 |
| `s` | 갱신 주기 변경, `space` 즉시 갱신 |
| `p` | 일시정지 / 재개 |
| `n` / `N` / `Tab` | 다음 / 이전 서버 |
| `w` | 서버 선택 팝업 (글자를 입력해 이름·호스트로 거르고 `Enter`) |
| `?` | 도움말, `q` / `Ctrl-C` 종료 |

innotop이 Sleep 스레드를 숨기듯, Q 모드는 기본으로 `idle` 백엔드, 백그라운드 프로세스(autovacuum, walsender, checkpointer 등),
그리고 postgresqltop 자신의 연결을 숨깁니다. **idle in transaction은 숨기지 않습니다**(락과 xmin을 붙잡는 주범이므로). `i`로 모두 표시합니다.

색상: 빨강 = 블로킹 원인·막힌 백엔드·60초 넘은 트랜잭션·WAL을 크게 붙잡은 비활성 슬롯·XID 나이 과다,
노랑 = 오래 실행(10초+)·idle in transaction(5초+)·lock 대기·복제 지연(10초+)·요청 체크포인트·`autovacuum_freeze_max_age` 초과,
초록 = 진행 중인 vacuum·정상 스트리밍, 회색 = 비활성.

## 사용법

```sh
postgresqltop                                   # 설정의 default, 없으면 psql처럼 libpq 기본값 (PGHOST, PGPORT, PGUSER, 소켓)
postgresqltop db1                               # db1:5432, 데이터베이스 postgres
postgresqltop monitor@db1:5433/appdb            # 사용자, 포트, 데이터베이스
postgresqltop db1 -U monitor -p 5433 -d appdb   # psql처럼 옵션으로
postgresqltop "postgresql://monitor@db1/postgres?sslmode=require&target_session_attrs=any"
postgresqltop postgres@/var/run/postgresql      # 유닉스 소켓 (peer 인증)
postgresqltop prod-primary                      # 설정 파일에 등록한 서버 이름
postgresqltop -g prod                           # 그룹 전체 (A 모드로 시작)
postgresqltop pg-primary --expand               # 프라이머리 + 붙어 있는 스트리밍 스탠바이 전부
postgresqltop --list                            # 등록된 서버 목록
postgresqltop db1 -m L                          # 블로킹 화면부터 시작

# 비대화형(batch) 모드: TSV 출력. 스크립트/로그 수집용
postgresqltop -b -m S -c 10 -i 1     # vmstat 처럼 1초마다 한 줄, 10회
postgresqltop -b -m Q                # 현재 실행 중인 쿼리 1회 덤프
postgresqltop -b -m L -c 0 -i 5      # 5초마다 블로킹 체인, 무한 반복
postgresqltop -b -m A -g prod -c 0 -i 10   # 그룹 전체를 10초마다 서버당 한 줄 (A 외 모드는 첫 서버만)
```

옵션: `-i/--interval` 초 단위 갱신 주기(기본 2), `-m/--mode` 시작 모드(서버가 여럿이면 기본 A),
`-U/--user`, `-P/--password`, `-p/--port`, `-d/--dbname`, `--sslmode`,
`--idle`, `-g/--group`, `--config`, `--list`, `--expand`, `-b/--batch`, `-c/--count`(0 = 무한).

### 접속 대상 문법

```
[user@]host[:port][/dbname]            IPv6는 [::1]:5432, 다중 호스트는 h1:5432,h2:5433
/unix/socket/dir[:port]
postgresql://[user[:password]@][host][:port][/dbname][?libpq키=값&...]
```

URI 쿼리의 `sslmode`, `dbname`, `host`, `port`, `user` 외 키(예: `sslrootcert`, `target_session_attrs`, `options`)는
libpq 접속 키워드로 그대로 넘어갑니다. 사용자를 지정하지 않으면 libpq 기본값(`PGUSER`, 없으면 OS 사용자)을 씁니다.

## 여러 서버 관리

### 설정 파일 `~/.postgresqltop.ini`

경로는 `--config` 또는 환경변수 `POSTGRESQLTOP_CONFIG`로 바꿀 수 있습니다. 파일이 없으면 인자로만 동작합니다.

```ini
[defaults]
interval = 2
user = monitor            ; 모든 서버의 기본 사용자
dbname = postgres
sslmode = prefer
default = prod            ; 인자 없이 실행했을 때 접속할 서버 또는 그룹 (여러 개는 쉼표로)

[server:prod-primary]
server = pg-primary.example.com:5432
groups = prod
expand = replicas         ; 스트리밍 스탠바이마다 따로 모니터링

[server:prod-dw]
server = postgresql://etl@dw1.example.com/warehouse?sslmode=require
groups = prod, analytics
password_env = DW_PW      ; 이 서버의 비밀번호를 읽을 환경변수
params = sslrootcert=/etc/ssl/dw-ca.crt

[server:local]
server = /var/run/postgresql
user =                    ; 빈 값 = 기본 user를 쓰지 않고 libpq 기본값
```

- 서버 키: `server`(필수), `groups`, `user`, `password_env`, `dbname`, `sslmode`, `params`, `expand`
- `[defaults]` 키: `interval`, `mode`, `idle`, `user`, `password_env`, `dbname`, `sslmode`, `params`, `default`, `expand`
- `params`는 libpq 키워드를 `key=value key2='a b'` 형식으로 씁니다.
- 모르는 키가 있으면 오타로 보고 오류를 냅니다. 인자로 `@prod`처럼 쓰면 그룹을 명시할 수 있습니다.
- 설정에 없는 이름은 호스트 주소로 해석합니다.

### 비밀번호

**설정 파일에는 비밀번호를 쓰지 않습니다**(`password` 키, `params`의 password, URI의 비밀번호가 있으면 오류).
그래서 설정 파일을 팀과 공유하거나 git에 넣어도 됩니다. 비밀번호를 찾는 순서는 다음과 같습니다.

1. `-P`
2. 서버의 `password_env`가 가리키는 환경변수
3. `POSTGRESQLTOP_PASSWORD_<NAME>` — 이름을 대문자로, 영숫자 외 문자는 `_`로 (`prod-primary` → `POSTGRESQLTOP_PASSWORD_PROD_PRIMARY`)
4. `[defaults] password_env`
5. OS 키체인 — `pip install "postgresqltop[keyring]"` 후 `keyring set postgresqltop prod-primary` (서버 이름 대신 사용자 이름으로 저장해도 됨)
6. libpq 자체 방식 — `PGPASSWORD`, `~/.pgpass`(Windows: `%APPDATA%\postgresql\pgpass.conf`), 그리고 trust / peer / cert 인증
7. 서버가 비밀번호를 요구하면 터미널에서 입력 (같은 사용자는 한 번만 묻습니다)

psql과 달리 비밀번호가 필요 없는 서버(trust, peer, `.pgpass`)에는 묻지 않고, 서버가 요구할 때만 묻습니다.

### 스트리밍 스탠바이 펼치기

postgresqltop은 innotop처럼 *인스턴스 하나*를 봅니다. `expand = replicas` 또는 `--expand`를 쓰면 프라이머리의
`pg_stat_replication.client_addr`에서 스탠바이 주소를 받아 **스탠바이마다 직접 연결**을 추가합니다.
화면에는 `prod-primary/10.0.1.12`처럼 표시되고, 각 스탠바이의 쿼리·재생 지연·충돌도 따로 볼 수 있습니다.
포트, 데이터베이스, 인증 정보, SSL 설정은 프라이머리 것을 그대로 씁니다(스탠바이 포트가 다르면 설정 파일에 각각 등록하세요).
TCP로 붙지 않은(유닉스 소켓) 스탠바이는 제외되며, 스탠바이 목록은 시작할 때 한 번 가져옵니다.

### 수집 방식과 장애 격리

- 서버마다 수집 스레드가 따로 돕니다. 서버 하나가 느리거나 죽어도 다른 서버와 키 입력은 영향을 받지 않습니다.
- 기본 상태(데이터베이스 합계, 활동 요약, 대기 이벤트 표본, bgwriter/checkpointer, WAL 위치, 복제 요약 등)는
  **쿼리 한 번의 왕복**으로 가져옵니다. 버전(10~17+)에 따라 쿼리를 맞춰 만듭니다.
- **화면에 띄운 서버**만 현재 모드의 무거운 수집(세션 목록, pg_stat_statements, 테이블 통계 등)을 합니다.
  나머지 서버는 기본 상태만 5초(또는 갱신 주기 중 긴 쪽)마다 가져와 S 모드 이력과 A 모드 요약을 이어갑니다.
- `pg_stat_statements`는 최소 5초 간격, 데이터베이스 크기(`pg_database_size`)는 10초, 설정은 60초 캐시합니다.
- `pg_blocking_pids()`는 비용이 있으므로 Lock을 기다리는 백엔드에 대해서만 부릅니다.
- 모니터링 연결은 autocommit에 `statement_timeout = 15s`, `lock_timeout = 3s`로 다른 작업을 오래 막지 않으며,
  서버 측 prepared statement를 쓰지 않아 pgbouncer 뒤에서도 동작합니다.
- 실패한 서버는 화면에 빨간 `DOWN`으로 표시하고 계속 재시도합니다(연결 오류면 다시 접속). 화면에 띄운 서버가 아니면 간격을 두 배씩 늘립니다(최대 30초).
- 서버가 하나일 때만 시작 시 접속에 실패하면 원인별 안내(인증, pg_hba.conf, 없는 데이터베이스, SSL, 권한, 네트워크)와 함께 바로 종료합니다.

### 필요 권한

슈퍼유저가 아니어도 **`pg_monitor` 역할**이면 모든 화면을 볼 수 있습니다(없으면 다른 사용자의 쿼리 텍스트·대기 이벤트,
복제 LSN 등이 비어 보입니다). 다른 사용자의 백엔드를 취소/종료하려면 `pg_signal_backend`가 필요합니다
(슈퍼유저의 백엔드는 슈퍼유저만 종료할 수 있습니다).

```sql
CREATE ROLE monitor LOGIN PASSWORD '...';
GRANT pg_monitor TO monitor;
GRANT pg_signal_backend TO monitor;     -- k / x를 쓰려면

-- P 모드 (postgresql.conf: shared_preload_libraries = 'pg_stat_statements' 후 재시작)
CREATE EXTENSION pg_stat_statements;    -- -d로 접속하는 데이터베이스에
```

B 모드의 블록 읽기 시간은 `track_io_timing = on`일 때만 채워집니다.

## 설치

어떤 방법이든 PostgreSQL 클라이언트(libpq)를 따로 설치할 필요가 없습니다 — `psycopg[binary]`에 libpq가 들어 있습니다.

### 설치 스크립트 (권장)

Python 3.9 이상과 git이 필요합니다. 의존성은 `psycopg[binary]`, 그리고 Windows에서만 `windows-curses`입니다.

```sh
# Linux / macOS
git clone https://github.com/bylee5/postgresqltop.git && cd postgresqltop
./install.sh                  # .venv 생성, pip 설치, ~/.local/bin/postgresqltop 링크
./install.sh --update         # git pull 후 다시 설치
./install.sh --uninstall      # 링크와 .venv 제거 (소스와 ~/.postgresqltop.ini는 남김)
```

```powershell
# Windows (실행 정책에 막히면: powershell -ExecutionPolicy Bypass -File .\install.ps1)
git clone https://github.com/bylee5/postgresqltop.git; cd postgresqltop
.\install.ps1                 # .venv 생성, pip 설치, ~\.local\bin\postgresqltop.cmd 생성 후 사용자 PATH에 추가
.\install.ps1 -Update
.\install.ps1 -Uninstall
```

- 저장소 밖에서 실행하면 `--repo`(기본 `https://github.com/bylee5/postgresqltop.git`)를 `--dir`(기본 `~/.local/share/postgresqltop`,
  Windows는 `%LOCALAPPDATA%\postgresqltop`)에 clone해서 설치하고, `--uninstall`은 그 디렉터리까지 지웁니다.
- 옵션: `--branch`, `--bin-dir`, `--python`, `--keyring`(OS 키체인 비밀번호 조회).
  PowerShell은 `-Repo -Branch -Dir -BinDir -Python -Keyring`.
- 링크 위치에 설치 스크립트가 만들지 않은 같은 이름의 파일이 있으면 덮어쓰지 않고 중단하며, PATH에서 다른 `postgresqltop`이 먼저 실행되면 경고합니다.
- 설치 후 서버 목록은 예시 파일을 복사해서 만듭니다: `cp postgresqltop.ini.example ~/.postgresqltop.ini`, 확인은 `postgresqltop --list`.

### 설치 파일 (RPM / MSI)

Python이나 pip 없이 설치할 수 있는 패키지입니다. psycopg와 libpq 등 의존성이 모두 들어 있습니다.

**Amazon Linux 2023 (x86_64)** — 시스템 python3(3.9)을 사용합니다.

```sh
sudo dnf install ./postgresqltop-0.1.0-1.amzn2023.x86_64.rpm
postgresqltop --version
sudo dnf remove postgresqltop
```

- `/usr/bin/postgresqltop`, 라이브러리는 `/usr/lib64/postgresqltop`, 설정 예시는 `/usr/share/doc/postgresqltop/postgresqltop.ini.example`.

**Windows (x64)** — `postgresqltop-0.1.0-x64.msi`를 실행하면 `C:\Program Files\postgresqltop`에 설치되고 시스템 PATH에 추가됩니다
(새 터미널에서 `postgresqltop`). Python 런타임이 포함되어 있어 Python이 없어도 됩니다.

- 조용히 설치: `msiexec /i postgresqltop-0.1.0-x64.msi /qn`, 제거는 "앱 및 기능" 또는 `msiexec /x postgresqltop-0.1.0-x64.msi`.
- 설정 예시: `C:\Program Files\postgresqltop\postgresqltop.ini.example` → `~\.postgresqltop.ini`로 복사해서 수정.
- 코드 서명이 없어 처음 실행할 때 SmartScreen 경고가 나올 수 있습니다.

설치 파일 만들기 (결과는 `dist/`):

```sh
packaging/rpm/build.sh               # RPM: Docker의 amazonlinux:2023 컨테이너에서 x86_64 빌드
```

```powershell
packaging\windows\build.ps1         # MSI: PyInstaller로 실행 파일을 만들고 WiX 5로 묶음 (Python 3.9+, .NET 6+ 런타임 필요)
```

`build.ps1`은 `build\windows`에 빌드용 가상환경과 WiX(NuGet 패키지)를 받아서 쓰며 시스템에는 아무것도 설치하지 않습니다.

### 직접 설치 (pip)

```sh
pip install "git+https://github.com/bylee5/postgresqltop.git"   # clone 없이 바로 (업데이트: --upgrade)
pip install .                 # clone한 소스에서
python -m postgresqltop --help  # 설치 없이 실행 (의존성은 별도 설치)

# 개발용
python -m venv .venv
.venv/bin/pip install -e ".[test]"        # Windows: .venv\Scripts\pip ...
```

인터넷이 막힌 서버는 다른 PC에서 `pip wheel . -w dist/`로 wheel을 만들어 옮긴 뒤
`pip install --no-index --find-links dist/ postgresqltop`으로 설치합니다(서버와 OS·Python 버전이 같아야 psycopg-binary wheel이 맞습니다).

## 부하 생성 (데모용)

서버가 한가하면 Q·T·L 모드에 보일 작업이 없습니다. 테스트 서버라면 부하 스크립트로 화면을 채울 수 있습니다.
**운영 서버에는 쓰지 마세요.**

```sh
python scripts/loadgen.py localhost                              # Ctrl-C로 중지 (PGUSER / PGPASSWORD / ~/.pgpass)
python scripts/loadgen.py postgres@localhost --duration 60 --drop  # 60초 후 멈추고 데모 DB 삭제
python scripts/loadgen.py "postgresql://postgres:PASSWORD@db1:5432"
```

- 서버 주소는 postgresqltop과 같은 문법입니다. 실행하면 `postgresqltop_demo` 데이터베이스가 없을 때 만들고,
  그 안에 테이블 `orders`(5만 행)와 `hot`을 만들며 가능하면 `pg_stat_statements` 확장도 만듭니다.
- 필요 권한: 데이터베이스 생성(`CREATEDB`), `--drop`은 삭제 권한(PostgreSQL 13+의 `DROP DATABASE ... WITH (FORCE)` 사용).

| 세션 (application_name) | 개수 | 하는 일 | 보이는 화면 |
|---|---|---|---|
| `loadgen-writer` | 3 | insert / update / delete 반복 | `S` tps, `W` `LWLock:WALWrite` / `IO:WALSync`, `I` 튜플 변경 |
| `loadgen-reader` | 2 | 인덱스 없는 컬럼으로 집계 조회 반복 | `P` 상위 쿼리, `I` 순차 스캔 |
| `loadgen-blocker` | 1 | 행 락을 쥔 채 5~15초 쉬는 트랜잭션 | `T` idle in transaction, `L` 체인의 머리 |
| `loadgen-waiter` | 3 | blocker가 잡은 행을 update | `L` 블로킹 트리, `W` `Lock:transactionid` / `Lock:tuple` |
| `loadgen-slow` | 1 | 수 초짜리 CPU 쿼리 | `Q` Time 컬럼 (`x`로 취소, `k`로 종료해 보기) |

블로킹은 쉬었다 생겼다를 반복하므로 L·T 모드가 잠시 비어 있으면 몇 초 기다리면 됩니다.
다른 터미널에서 `postgresqltop -d postgresqltop_demo -i 1 -m L`로 보면 됩니다(I·V 모드는 `-d`로 데모 DB에 접속해야 보입니다).
`--drop` 없이 끝냈다면 `DROP DATABASE postgresqltop_demo WITH (FORCE);`로 지웁니다.

## 테스트

```sh
pytest                                                                   # 단위 + 렌더링 테스트
POSTGRESQLTOP_TEST_DSN="postgresql://postgres:pw@localhost:5432/postgres" pytest -s   # 실서버 테스트 포함
```

실서버 테스트(`tests/test_live.py`)는 모든 모드 수집, 테이블 행 락으로 블로킹 체인과 idle in transaction을 만들어
L·T·Q·W 모드 감지를 확인하고, head blocker를 terminate해 막힌 세션이 풀리는지, cancel이 쿼리만 취소하는지 검증합니다.
`test_live_screens`는 실데이터로 모든 모드 화면을 렌더링해 출력합니다(`-s`). 환경 변수가 없으면 건너뜁니다. 테스트용 서버 예:

```sh
docker run -d --name pg-test -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:17 \
  -c shared_preload_libraries=pg_stat_statements -c track_io_timing=on
POSTGRESQLTOP_TEST_DSN="postgresql://postgres:pw@localhost:5432/postgres" pytest -s
```

## 구조

```
postgresqltop/
  cli.py        CLI(argparse), 접속 확인과 비밀번호 요청, 접속 오류 안내, batch 모드, 스탠바이 펼치기
  config.py     설정 파일(~/.postgresqltop.ini), 접속 대상 문법, 서버·그룹 이름 해석, 비밀번호 찾기
  collector.py  psycopg 접속, 버전별 SQL과 수집, cancel / terminate, 서버별 수집 스레드
  model.py      모드 정의, 백엔드·트랜잭션·블로킹 체인·테이블·pg_stat_statements·복제·DB·vacuum 파싱
  metrics.py    상태 샘플의 게이지와 초당 변화율 계산
  app.py        앱 상태, 서버별 상태/이력/대기 표본, 키 처리 (터미널 I/O 없음)
  views.py      상태 → 범용 테이블 (TUI와 batch TSV가 공유), 필터·정렬
  ui.py         화면 버퍼 렌더링과 curses 출력·이벤트 루프
  util.py       값 추출, 숫자/바이트/시간 포맷
scripts/        데모용 부하 생성기
tests/          pytest 테스트
packaging/      설치 파일 빌드 (rpm/: Amazon Linux 2023 RPM, windows/: PyInstaller + WiX MSI)
install.sh, install.ps1  소스에서 설치 / 업데이트 / 제거
```

수집은 서버마다 별도 스레드에서 돌고 UI는 큐로 스냅샷을 받으므로, 느린 서버에서도 키 입력이 막히지 않습니다.
서버별 상태(S 모드 이력, W 모드 표본 포함)는 서버를 전환해도 유지됩니다. 화면은 먼저 문자 버퍼에 그린 뒤 curses로 출력하므로
렌더링을 터미널 없이 테스트할 수 있습니다.

## 라이선스

MIT (포함되는 psycopg는 LGPL-3.0, libpq는 PostgreSQL License)
