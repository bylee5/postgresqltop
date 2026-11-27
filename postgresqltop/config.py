"""서버 목록 설정 파일(~/.postgresqltop.ini)과 접속 대상·인증 정보 결정.

    [defaults]
    interval = 2
    user = monitor            ; 없으면 libpq 기본값 (PGUSER 또는 OS 사용자)
    sslmode = prefer
    default = prod            ; 인자 없이 실행했을 때 접속할 서버 또는 그룹

    [server:prod-primary]
    server = pg1.example.com:5432
    groups = prod
    expand = replicas         ; 붙어 있는 스트리밍 복제본도 따로 접속

접속 대상 문법 (CLI 인자와 설정 파일의 server 값):

    [user@]host[:port][/dbname]
    /unix/socket/dir[:port]
    postgresql://[user[:password]@][host][:port][/dbname][?libpq키=값&...]

비밀번호는 설정 파일에서 읽지 않는다. 찾는 순서:
  -P  >  password_env로 지정한 환경변수  >  POSTGRESQLTOP_PASSWORD_<NAME>
      >  [defaults] password_env  >  OS 키체인(keyring, 선택)
      >  libpq (PGPASSWORD, ~/.pgpass)  >  서버가 요구하면 터미널에서 입력
"""

from __future__ import annotations

import configparser
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote

from .collector import ConnectOpts
from .model import Mode

KEYRING_SERVICE = "postgresqltop"
_COMMON_KEYS = {"user", "password_env", "dbname", "sslmode", "params", "expand"}
_SERVER_KEYS = _COMMON_KEYS | {"server", "groups"}
_DEFAULT_KEYS = _COMMON_KEYS | {"interval", "mode", "idle", "default"}
SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


class ConfigError(Exception):
    pass


def default_path() -> Path:
    env = os.environ.get("POSTGRESQLTOP_CONFIG")
    return Path(env).expanduser() if env else Path.home() / ".postgresqltop.ini"


def _bool(v: str, where: str) -> bool:
    s = v.strip().lower()
    if s in ("1", "true", "yes", "on", "replicas"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ConfigError(f"{where}: expected yes/no, got {v!r}")


def _sslmode(v: Optional[str], where: str) -> Optional[str]:
    if v is None or not v.strip():
        return None
    s = v.strip().lower()
    if s not in SSLMODES:
        raise ConfigError(f"{where}: sslmode must be one of {', '.join(SSLMODES)}")
    return s


def _list(v: str) -> List[str]:
    return [x.strip() for x in re.split(r"[,\s]+", v) if x.strip()]


def parse_params(v: str, where: str) -> Dict[str, str]:
    """libpq 키워드 목록 "key=value key2='a b'" → dict. 비밀번호는 받지 않는다."""
    out: Dict[str, str] = {}
    for m in re.finditer(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|[^\s;]*)", v or ""):
        k, val = m.group(1).lower(), m.group(2)
        if val.startswith("'"):
            val = re.sub(r"\\(.)", r"\1", val[1:-1])
        if k == "password":
            raise ConfigError(f"{where}: params must not contain password")
        out[k] = val
    rest = re.sub(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|[^\s;]*)", "", v or "").replace(";", "").strip()
    if rest:
        raise ConfigError(f"{where}: cannot parse params near {rest!r} (use key=value key2=value2)")
    return out


# --- 접속 대상 문법 -------------------------------------------------------------


@dataclass
class Address:
    """접속 대상 문자열을 해석한 결과."""

    host: Optional[str] = None  # 없으면 libpq 기본값 (PGHOST, 유닉스 소켓 또는 localhost)
    port: Optional[str] = None
    user: Optional[str] = None
    password: Optional[str] = None
    dbname: Optional[str] = None
    sslmode: Optional[str] = None
    params: Dict[str, str] = field(default_factory=dict)

    def label(self) -> str:
        host = self.host or os.environ.get("PGHOST") or "localhost"
        return f"{host}:{self.port}" if self.port else host


def _host_port(hp: str) -> Tuple[Optional[str], Optional[str]]:
    """host:port, [IPv6]:port, IPv6, h1:p1,h2:p2 (libpq 다중 호스트) → (host, port)."""
    if not hp:
        return None, None
    if "," in hp:  # 다중 호스트: 각 호스트의 포트를 같은 순서로 넘긴다
        hosts, ports = [], []
        for part in hp.split(","):
            h, p = _host_port(part)
            hosts.append(h or "")
            ports.append(p or "")
        return ",".join(hosts), (",".join(ports) if any(ports) else None)
    if hp.startswith("["):
        m = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", hp)
        if m:
            return m.group(1), m.group(2)
        raise ConfigError(f"invalid address {hp!r}")
    if hp.count(":") == 1:
        h, p = hp.split(":")
        if p.isdigit():
            return h or None, p
        raise ConfigError(f"invalid port in {hp!r}")
    return hp, None  # 호스트만, 또는 대괄호 없는 IPv6


def parse_address(spec: str) -> Address:
    spec = spec.strip()
    if not spec:
        return Address()
    m = re.match(r"^(postgres|postgresql)://(.*)$", spec, re.I)
    if not m:
        user = None
        at = spec.rfind("@")
        if at >= 0 and "/" not in spec[:at]:
            user, spec = spec[:at] or None, spec[at + 1:]
        if not spec:
            raise ConfigError("empty server address")
        if spec.startswith("/"):  # 유닉스 소켓 디렉터리 (포트는 소켓 파일 이름을 정한다)
            mm = re.fullmatch(r"(.*?)(?::(\d+))?", spec)
            return Address(host=mm.group(1), port=mm.group(2), user=user)
        hp, _, db = spec.partition("/")
        host, port = _host_port(hp)
        if not host:
            raise ConfigError(f"missing host in {spec!r}")
        return Address(host=host, port=port, user=user, dbname=db or None)

    rest = m.group(2)
    rest, _, query = rest.partition("?")
    netloc, _, db = rest.partition("/")
    userinfo, at, hostport = netloc.rpartition("@")
    a = Address(dbname=unquote(db) or None)
    a.host, a.port = _host_port(unquote(hostport))
    if at and userinfo:
        u, sep, pw = userinfo.partition(":")
        a.user = unquote(u) or None
        a.password = unquote(pw) if sep else None
    for k, v in parse_qsl(query, keep_blank_values=True):
        lk = k.lower()
        if lk == "sslmode":
            a.sslmode = _sslmode(v, "sslmode")
        elif lk == "dbname":
            a.dbname = v or None
        elif lk == "host":
            a.host = v or None
        elif lk == "port":
            a.port = v or None
        elif lk == "user":
            a.user = v or None
        elif lk == "password":
            a.password = v
        else:
            a.params[lk] = v
    return a


def mask_address(spec: str) -> str:
    """에러 메시지에 비밀번호가 찍히지 않도록 URI의 인증 정보를 가린다."""
    s = re.sub(r"((?:postgres|postgresql)://[^:@/]*):[^@/]*@", r"\1:***@", spec, flags=re.I)
    return re.sub(r"([?&]password=)[^&]*", r"\1***", s, flags=re.I)


# --- 설정 파일 ------------------------------------------------------------------


@dataclass
class ServerDef:
    name: str
    server: str
    groups: List[str] = field(default_factory=list)
    user: Optional[str] = None
    password_env: Optional[str] = None
    dbname: Optional[str] = None
    sslmode: Optional[str] = None
    params: Dict[str, str] = field(default_factory=dict)
    expand: Optional[bool] = None


@dataclass
class Config:
    path: Optional[Path] = None
    servers: Dict[str, ServerDef] = field(default_factory=dict)  # 파일에 적힌 순서
    interval: Optional[float] = None
    mode: Optional[Mode] = None
    idle: Optional[bool] = None
    user: Optional[str] = None
    password_env: Optional[str] = None
    dbname: Optional[str] = None
    sslmode: Optional[str] = None
    params: Dict[str, str] = field(default_factory=dict)
    default: List[str] = field(default_factory=list)
    expand: bool = False

    def groups(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for s in self.servers.values():
            for g in s.groups:
                out.setdefault(g, []).append(s.name)
        return out


def load(path: Optional[str] = None) -> Config:
    """설정 파일을 읽는다. 경로를 명시하지 않았고 기본 파일이 없으면 빈 설정."""
    p = Path(path).expanduser() if path else default_path()
    if not p.exists():
        if path or os.environ.get("POSTGRESQLTOP_CONFIG"):
            raise ConfigError(f"config file not found: {p}")
        return Config()
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";",))
    try:
        with open(p, encoding="utf-8") as f:
            cp.read_file(f)
    except (OSError, configparser.Error) as e:
        raise ConfigError(f"{p}: {e}") from e

    cfg = Config(path=p)
    for sec in cp.sections():
        items = dict(cp.items(sec))
        where = f"{p} [{sec}]"
        if "password" in items:
            raise ConfigError(
                f"{where}: passwords are not read from the config file — use password_env, "
                "POSTGRESQLTOP_PASSWORD_<NAME>, PGPASSWORD, ~/.pgpass, keyring or the prompt"
            )
        if sec == "defaults":
            unknown = set(items) - _DEFAULT_KEYS
            if unknown:
                raise ConfigError(f"{where}: unknown key(s): {', '.join(sorted(unknown))}")
            if "interval" in items:
                try:
                    cfg.interval = float(items["interval"])
                except ValueError:
                    raise ConfigError(f"{where}: interval must be a number") from None
            if "mode" in items:
                cfg.mode = Mode.from_key(items["mode"].strip())
                if cfg.mode is None:
                    raise ConfigError(f"{where}: unknown mode {items['mode']!r}")
            if "idle" in items:
                cfg.idle = _bool(items["idle"], f"{where} idle")
            if "expand" in items:
                cfg.expand = _bool(items["expand"], f"{where} expand")
            cfg.sslmode = _sslmode(items.get("sslmode"), f"{where} sslmode")
            cfg.user = items.get("user") or None
            cfg.password_env = items.get("password_env") or None
            cfg.dbname = items.get("dbname") or None
            cfg.params = parse_params(items.get("params", ""), where)
            cfg.default = _list(items.get("default", ""))
        elif sec.startswith("server:"):
            name = sec[len("server:"):].strip()
            if not name or "://" in name or "@" in name:
                raise ConfigError(f"{where}: invalid server name")
            unknown = set(items) - _SERVER_KEYS
            if unknown:
                raise ConfigError(f"{where}: unknown key(s): {', '.join(sorted(unknown))}")
            server = items.get("server", "").strip()
            if not server:
                raise ConfigError(f"{where}: 'server' is required (host, host:port or postgresql://...)")
            try:
                a = parse_address(server)
            except ConfigError as e:
                raise ConfigError(f"{where}: {e}") from None
            if a.password is not None:
                raise ConfigError(f"{where}: passwords are not read from the config file")
            cfg.servers[name] = ServerDef(
                name=name,
                server=server,
                groups=_list(items.get("groups", "")),
                # 빈 값("user =")은 기본 user를 쓰지 않고 libpq 기본값(PGUSER / OS 사용자)을 쓰라는 뜻이다.
                user=items["user"].strip() if "user" in items else None,
                password_env=items.get("password_env") or None,
                dbname=items.get("dbname") or None,
                sslmode=_sslmode(items.get("sslmode"), f"{where} sslmode"),
                params=parse_params(items.get("params", ""), where),
                expand=_bool(items["expand"], f"{where} expand") if "expand" in items else None,
            )
        else:
            raise ConfigError(f"{p}: unknown section [{sec}] (use [defaults] or [server:NAME])")
    return cfg


def describe(cfg: Config) -> str:
    """--list 출력."""
    if not cfg.servers:
        where = cfg.path or default_path()
        return f"no servers configured ({where} not found or empty)"
    rows = [("NAME", "GROUPS", "USER", "EXPAND", "SERVER")]
    for s in cfg.servers.values():
        try:
            addr_user = parse_address(s.server).user
        except ConfigError:
            addr_user = None
        exp = s.expand if s.expand is not None else cfg.expand
        user = addr_user or (s.user if s.user is not None else cfg.user)
        rows.append((s.name, ",".join(s.groups), user or "(default)",
                     "replicas" if exp else "", mask_address(s.server)))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r[:4], widths)) + "  " + r[4] for r in rows]
    lines.append(f"\n({cfg.path})")
    return "\n".join(lines)


# --- 접속 대상 결정 ------------------------------------------------------------


@dataclass
class Target:
    label: str
    opts: ConnectOpts
    expand: bool = False
    key: str = ""  # 비밀번호를 물을 때 보여 줄 이름 (설정의 서버 이름 또는 주소)


@dataclass
class CliAuth:
    user: Optional[str] = None
    password: Optional[str] = None
    dbname: Optional[str] = None
    port: Optional[str] = None
    sslmode: Optional[str] = None
    expand: bool = False


def env_name(name: str) -> str:
    return "POSTGRESQLTOP_PASSWORD_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def _keyring(key: str, user: Optional[str]) -> Optional[str]:
    try:
        import keyring  # 선택 의존성
    except ImportError:
        return None
    try:
        # 서버 이름별 항목이 먼저, 없으면 사용자 이름별 항목
        return keyring.get_password(KEYRING_SERVICE, key) or (
            keyring.get_password(KEYRING_SERVICE, user) if user else None
        )
    except Exception:
        return None


def default_user() -> str:
    u = os.environ.get("PGUSER")
    if u:
        return u
    try:
        import getpass

        return getpass.getuser()
    except Exception:
        return "?"


class PasswordSource:
    """비밀번호를 찾는다. 서버가 비밀번호를 요구할 때만 묻고, 같은 사용자에 대해서는 한 번만 묻는다."""

    def __init__(self, prompt: Optional[Callable[[str], str]] = None,
                 environ: Optional[Dict[str, str]] = None, use_keyring: bool = True):
        self._environ = os.environ if environ is None else environ
        self._prompt = prompt
        self._asked: Dict[str, str] = {}
        self._use_keyring = use_keyring

    def find(self, key: str, user: Optional[str], envs: List[str]) -> Optional[str]:
        """환경변수와 키체인에서 찾는다 (묻지 않는다). 없으면 None → libpq에 맡긴다."""
        for e in envs:
            v = self._environ.get(e)
            if v:
                return v
        if self._use_keyring:
            return _keyring(key, user)
        return None

    def ask(self, key: str, user: Optional[str]) -> Optional[str]:
        u = user or default_user()
        if u in self._asked:
            return self._asked[u]
        prompt = self._prompt
        if prompt is None and sys.stdin.isatty():
            import getpass

            prompt = getpass.getpass
        if prompt is None:
            return None
        v = prompt(f"password for {u} ({key}): ")
        self._asked[u] = v
        return v


def _target(label: str, spec: str, sd: Optional[ServerDef], cfg: Config,
            cli: CliAuth, pw: PasswordSource) -> Target:
    a = parse_address(spec)
    configured = sd.user if sd is not None and sd.user is not None else cfg.user
    user = cli.user or a.user or configured or None
    password = cli.password
    if password is None and a.password is not None and (user == a.user or not a.user):
        password = a.password
    key = sd.name if sd else a.label()
    if password is None:
        envs = []
        if sd and sd.password_env:
            envs.append(sd.password_env)
        if sd:
            envs.append(env_name(sd.name))
        if cfg.password_env:
            envs.append(cfg.password_env)
        password = pw.find(key, user, envs)
    params: Dict[str, str] = {}
    params.update(cfg.params)
    if sd:
        params.update(sd.params)
    params.update(a.params)
    opts = ConnectOpts(
        host=a.host,
        port=cli.port or a.port,
        user=user,
        password=password,
        dbname=cli.dbname or a.dbname or (sd.dbname if sd else None) or cfg.dbname,
        sslmode=cli.sslmode or a.sslmode or (sd.sslmode if sd else None) or cfg.sslmode,
        params=params,
    )
    expand = cli.expand or (sd.expand if sd and sd.expand is not None else cfg.expand)
    return Target(label, opts, expand, key)


def resolve(names: List[str], groups: List[str], cfg: Config, cli: CliAuth,
            pw: Optional[PasswordSource] = None, environ: Optional[Dict[str, str]] = None) -> List[Target]:
    """CLI 인자(서버 이름 · 그룹 이름 · 주소)와 -g 그룹을 접속 대상 목록으로 바꾼다.
    설정에 없는 이름은 호스트 주소로 본다."""
    env = os.environ if environ is None else environ
    pw = pw or PasswordSource(environ=env)
    all_groups = cfg.groups()
    picked: List[Tuple[str, str, Optional[ServerDef]]] = []  # (표시 이름, 주소, 설정)

    def add_name(n: str, strict: bool) -> None:
        if n in cfg.servers:
            sd = cfg.servers[n]
            picked.append((n, sd.server, sd))
        elif n in all_groups:
            picked.extend((m, cfg.servers[m].server, cfg.servers[m]) for m in all_groups[n])
        elif strict:
            known = ", ".join(list(cfg.servers) + [f"@{g}" for g in all_groups]) or "none"
            raise ConfigError(f"unknown server or group '{n}' (configured: {known}; see --list)")
        else:
            picked.append((parse_address(n).label(), n, None))

    for n in names:
        if n.startswith("@"):
            add_name(n[1:], strict=True)
        else:
            add_name(n, strict=False)
    for g in groups:
        if g not in all_groups:
            raise ConfigError(f"unknown group '{g}' (groups: {', '.join(all_groups) or 'none'})")
        add_name(g, strict=True)
    if not picked:
        if cfg.default:
            for n in cfg.default:
                add_name(n, strict=True)
        else:
            # 인자가 없으면 psql처럼 libpq 기본값(PGHOST, PGPORT, 유닉스 소켓)으로 접속한다.
            host = env.get("PGHOST") or "localhost"
            port = env.get("PGPORT")
            picked.append((f"{host}:{port}" if port else host, "", None))

    seen = set()
    out = []
    for label, spec, sd in picked:
        if (label, spec) in seen:
            continue
        seen.add((label, spec))
        out.append(_target(label, spec, sd, cfg, cli, pw))
    return out
