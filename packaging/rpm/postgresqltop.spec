# postgresqltop RPM (Amazon Linux 2023)
#
# 직접 rpmbuild 하지 말고 packaging/rpm/build.sh 를 쓰세요.
# build.sh 가 psycopg / psycopg-binary 를 _stagedir/lib 에 미리 받아 두고
# 이 spec 은 그것을 그대로 담는다. psycopg-binary 에 libpq 가 들어 있어
# postgresql 클라이언트 패키지가 따로 필요 없다.
#
# 필요한 정의: pkg_version, _stagedir, _srcdir

%global debug_package %{nil}
%global _build_id_links none
# 미리 컴파일된 의존성(.so, .pyc)을 그대로 담는다: strip / 바이트컴파일 / shebang 수정 생략
%global __os_install_post %{nil}
%global appdir %{_libdir}/postgresqltop

Name:           postgresqltop
Version:        %{pkg_version}
Release:        1%{?dist}
Summary:        innotop-style real-time TUI monitor for PostgreSQL
# postgresqltop: MIT, 포함한 psycopg / psycopg-binary: LGPLv3 (libpq: PostgreSQL License)
License:        MIT and LGPL-3.0-only and PostgreSQL
URL:            https://github.com/bylee5/postgresqltop
ExclusiveArch:  x86_64

# 포함한 psycopg-binary C 확장은 cp39 용이다 (AL2023 의 python3 = 3.9).
Requires:       python(abi) = 3.9
# 포함한 모듈을 시스템 python 패키지로 내보내지 않는다.
AutoReqProv:    no

%description
postgresqltop is an innotop-style real-time monitoring TUI for PostgreSQL 10+:
running queries (cancel / terminate), open and idle-in-transaction transactions,
blocking chains, sampled wait events, buffers / checkpoints / WAL, streaming
replication and slots, table I/O, pg_stat_statements, databases, vacuum and
XID wraparound, and an all-servers overview. libpq is bundled.

%prep
# 소스는 _srcdir, 의존성은 _stagedir 에서 바로 가져온다.

%build
# 빌드할 것 없음

%install
mkdir -p %{buildroot}%{appdir} %{buildroot}%{_bindir}
cp -a %{_stagedir}/lib/. %{buildroot}%{appdir}/
rm -rf %{buildroot}%{appdir}/bin

cat > %{buildroot}%{_bindir}/postgresqltop <<'EOF'
#!/usr/bin/python3 -s
import sys
sys.path.insert(0, "%{appdir}")
from postgresqltop.cli import main
sys.exit(main())
EOF
chmod 0755 %{buildroot}%{_bindir}/postgresqltop

install -Dm0644 %{_srcdir}/README.md %{buildroot}%{_docdir}/%{name}/README.md
install -Dm0644 %{_srcdir}/postgresqltop.ini.example %{buildroot}%{_docdir}/%{name}/postgresqltop.ini.example
install -Dm0644 %{_srcdir}/LICENSE %{buildroot}%{_licensedir}/%{name}/LICENSE

%files
%{_bindir}/postgresqltop
%{appdir}
%doc %{_docdir}/%{name}/README.md
%doc %{_docdir}/%{name}/postgresqltop.ini.example
%license %{_licensedir}/%{name}/LICENSE

%changelog
* Thu Nov 26 2026 bylee5 - 0.1.0-1
- First RPM package
