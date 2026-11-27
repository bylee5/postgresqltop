import pytest

from postgresqltop import config
from postgresqltop.config import (
    CliAuth,
    Config,
    ConfigError,
    PasswordSource,
    env_name,
    load,
    mask_address,
    parse_address,
    parse_params,
    resolve,
)
from postgresqltop.model import Mode


def test_parse_address_plain():
    a = parse_address("db1")
    assert (a.host, a.port, a.user, a.dbname) == ("db1", None, None, None)
    a = parse_address("mon@db1:5433/app")
    assert (a.host, a.port, a.user, a.dbname) == ("db1", "5433", "mon", "app")
    assert a.label() == "db1:5433"
    a = parse_address("[::1]:5432")
    assert (a.host, a.port) == ("::1", "5432")
    a = parse_address("fe80::1")
    assert (a.host, a.port) == ("fe80::1", None)
    a = parse_address("postgres@/var/run/postgresql:5433")
    assert (a.host, a.port, a.user) == ("/var/run/postgresql", "5433", "postgres")
    a = parse_address("h1:5432,h2:5433")
    assert (a.host, a.port) == ("h1,h2", "5432,5433")
    assert parse_address("").host is None
    with pytest.raises(ConfigError):
        parse_address("db1:abc")
    with pytest.raises(ConfigError):
        parse_address("mon@")


def test_parse_address_uri():
    a = parse_address("postgresql://mon:p%40ss@db1:5433/app?sslmode=require&target_session_attrs=read-write")
    assert (a.host, a.port, a.user, a.password, a.dbname, a.sslmode) == (
        "db1", "5433", "mon", "p@ss", "app", "require")
    assert a.params == {"target_session_attrs": "read-write"}
    a = parse_address("postgres:///app?host=/tmp&port=5434")
    assert (a.host, a.port, a.dbname) == ("/tmp", "5434", "app")
    with pytest.raises(ConfigError):
        parse_address("postgresql://db1?sslmode=bogus")
    assert mask_address("postgresql://mon:secret@db1/x") == "postgresql://mon:***@db1/x"
    assert "secret" not in mask_address("postgresql://db1/x?password=secret&a=1")


def test_parse_params():
    assert parse_params("sslrootcert=/a/b.crt  target_session_attrs=any", "w") == {
        "sslrootcert": "/a/b.crt", "target_session_attrs": "any"}
    assert parse_params("options='-c work_mem=64MB'", "w") == {"options": "-c work_mem=64MB"}
    with pytest.raises(ConfigError):
        parse_params("password=x", "w")
    with pytest.raises(ConfigError):
        parse_params("garbage", "w")


INI = """
[defaults]
interval = 1.5
mode = l
user = monitor            ; 기본 사용자
sslmode = prefer
params = connect_timeout=3
default = prod

[server:primary]
server = pg1.example.com:5432
groups = prod
expand = replicas

[server:dw]
server = postgresql://etl@dw1/warehouse?sslmode=require
groups = prod, analytics
password_env = DW_PW

[server:local]
server = /var/run/postgresql
user =
"""


def write(tmp_path, text):
    p = tmp_path / "pt.ini"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_load_and_resolve(tmp_path):
    cfg = load(write(tmp_path, INI))
    assert cfg.interval == 1.5 and cfg.mode is Mode.LOCKS and cfg.user == "monitor"
    assert cfg.groups() == {"prod": ["primary", "dw"], "analytics": ["dw"]}
    assert cfg.params == {"connect_timeout": "3"}
    pw = PasswordSource(environ={}, use_keyring=False)
    env = {"DW_PW": "dwsecret", env_name("primary"): "psecret"}
    pw = PasswordSource(environ=env, use_keyring=False)
    ts = resolve([], [], cfg, CliAuth(), pw, environ=env)
    assert [t.label for t in ts] == ["primary", "dw"]
    p, d = ts
    assert (p.opts.host, p.opts.port, p.opts.user, p.opts.password, p.expand) == (
        "pg1.example.com", "5432", "monitor", "psecret", True)
    assert (d.opts.host, d.opts.user, d.opts.dbname, d.opts.sslmode, d.opts.password) == (
        "dw1", "etl", "warehouse", "require", "dwsecret")
    assert p.opts.sslmode == "prefer" and p.opts.params == {"connect_timeout": "3"}
    # 빈 user = libpq 기본 사용자, 비밀번호는 묻지 않고 libpq에 맡긴다
    (loc,) = resolve(["local"], [], cfg, CliAuth(), pw, environ={})
    assert (loc.opts.host, loc.opts.user, loc.opts.password) == ("/var/run/postgresql", None, None)
    # CLI가 이긴다
    (x,) = resolve(["@analytics"], [], cfg, CliAuth(user="u", password="pw", port="6000", dbname="d"), pw)
    assert (x.opts.user, x.opts.password, x.opts.port, x.opts.dbname) == ("u", "pw", "6000", "d")
    # 설정에 없는 이름은 주소
    (y,) = resolve(["other:5555"], [], cfg, CliAuth(), pw)
    assert (y.label, y.opts.host, y.opts.port) == ("other:5555", "other", "5555")
    with pytest.raises(ConfigError):
        resolve(["@nope"], [], cfg, CliAuth(), pw)
    with pytest.raises(ConfigError):
        resolve([], ["nope"], cfg, CliAuth(), pw)
    assert "replicas" in config.describe(cfg) and "(default)" in config.describe(cfg)


def test_no_config_uses_libpq_defaults():
    pw = PasswordSource(environ={}, use_keyring=False)
    (t,) = resolve([], [], Config(), CliAuth(), pw, environ={"PGHOST": "pgh", "PGPORT": "5999"})
    assert t.label == "pgh:5999" and t.opts.host is None and t.opts.port is None
    (t,) = resolve([], [], Config(), CliAuth(), pw, environ={})
    assert t.label == "localhost"


def test_config_rejects_passwords_and_typos(tmp_path):
    with pytest.raises(ConfigError, match="passwords"):
        load(write(tmp_path, "[server:a]\nserver = h\npassword = x\n"))
    with pytest.raises(ConfigError, match="passwords"):
        load(write(tmp_path, "[server:a]\nserver = postgresql://u:pw@h/\n"))
    with pytest.raises(ConfigError, match="params"):
        load(write(tmp_path, "[server:a]\nserver = h\nparams = password=x\n"))
    with pytest.raises(ConfigError, match="unknown key"):
        load(write(tmp_path, "[server:a]\nserver = h\nhots = x\n"))
    with pytest.raises(ConfigError, match="unknown section"):
        load(write(tmp_path, "[srv:a]\nserver = h\n"))
    with pytest.raises(ConfigError, match="required"):
        load(write(tmp_path, "[server:a]\ngroups = x\n"))
    with pytest.raises(ConfigError, match="sslmode"):
        load(write(tmp_path, "[defaults]\nsslmode = maybe\n"))
    with pytest.raises(ConfigError, match="not found"):
        load(str(tmp_path / "missing.ini"))


def test_password_prompt_once_per_user():
    asked = []

    def prompt(msg):
        asked.append(msg)
        return "secret"

    pw = PasswordSource(prompt=prompt, environ={}, use_keyring=False)
    assert pw.ask("db1", "mon") == "secret"
    assert pw.ask("db2", "mon") == "secret"
    assert len(asked) == 1 and "mon" in asked[0] and "db1" in asked[0]
