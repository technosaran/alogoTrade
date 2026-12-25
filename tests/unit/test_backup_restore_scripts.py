"""Automated tests for local PostgreSQL backup and restore scripts (PowerShell & Bash)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP_PS1 = REPO_ROOT / "scripts" / "backup_postgres.ps1"
RESTORE_PS1 = REPO_ROOT / "scripts" / "restore_postgres.ps1"
BACKUP_SH = REPO_ROOT / "scripts" / "backup_postgres.sh"
RESTORE_SH = REPO_ROOT / "scripts" / "restore_postgres.sh"


def _find_powershell() -> str | None:
    if os.name == "nt":
        return shutil.which("powershell.exe") or shutil.which("pwsh")
    return shutil.which("pwsh")


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.exists():
            return str(git_bash)
        return None
    return shutil.which("bash")


def _write_pg_stubs(bin_dir: Path, state_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    dbs_file = state_dir / "dbs.txt"
    dbs_file.write_text("quant_src\n", encoding="utf-8")
    roles_file = state_dir / "roles.txt"
    roles_file.write_text("", encoding="utf-8")
    calls_log = state_dir / "calls.log"
    calls_log.write_text("", encoding="utf-8")
    role_ops_log = state_dir / "role_ops.log"
    role_ops_log.write_text("", encoding="utf-8")

    py = sys.executable
    helper = state_dir / "pg_stub.py"
    stub_source = """
import pathlib, re, sys

state = pathlib.Path(__STATE_DIR__)
dbs_file = state / "dbs.txt"
roles_file = state / "roles.txt"
calls_log = state / "calls.log"
role_ops_log = state / "role_ops.log"
tool = sys.argv[1]
args = sys.argv[2:]
with calls_log.open("a", encoding="utf-8") as fh:
    fh.write(f"{tool} {' '.join(args)}\\n")

def get_dbs():
    lines = dbs_file.read_text(encoding="utf-8").splitlines()
    return set(line.strip() for line in lines if line.strip())

def add_db(name):
    dbs = get_dbs()
    dbs.add(name)
    dbs_file.write_text("\\n".join(sorted(dbs)) + "\\n", encoding="utf-8")

def get_roles():
    out = {}
    for line in roles_file.read_text(encoding="utf-8").splitlines():
        if ":" in line:
            name, super_flag, login_flag = line.strip().split(":", 2)
            out[name] = (super_flag, login_flag)
    return out

def save_roles(roles_map):
    lines = [f"{k}:{v[0]}:{v[1]}" for k, v in sorted(roles_map.items())]
    roles_file.write_text("\\n".join(lines) + "\\n", encoding="utf-8")

if tool == "pg_dump":
    out_file = None
    for a in args:
        if a.startswith("--file="):
            out_file = a.split("=", 1)[1]
    if "--file" in args:
        out_file = args[args.index("--file") + 1]
    if not out_file:
        sys.exit(2)
    mode_file = state / "dump_mode.txt"
    mode = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "valid"
    if mode == "empty":
        pathlib.Path(out_file).write_bytes(b"")
    else:
        pathlib.Path(out_file).write_bytes(
            b"PGDMP\\x01\\x0e\\x00PHASE41_STUB_SCHEMA_AND_DATA"
        )
    sys.exit(0)

if tool == "pg_restore":
    target = args[-1]
    data = pathlib.Path(target).read_bytes()
    if not data.startswith(b"PGDMP"):
        sys.exit(1)
    if "--list" in args:
        print("1; 0 0 TABLE public orders")
        sys.exit(0)
    if "--schema-only" in args:
        print("ALTER TABLE public.orders OWNER TO quant_user;")
        print(
            "CREATE FUNCTION public.chk() RETURNS void "
            "AS $$ SELECT * FROM audit_events; $$ LANGUAGE sql;"
        )
        print("GRANT USAGE ON SCHEMA public TO quant_app_role;")
        schema_roles_file = state / "schema_roles.txt"
        if schema_roles_file.exists():
            for r in schema_roles_file.read_text(encoding="utf-8").splitlines():
                if r.strip():
                    print(f"GRANT SELECT, INSERT ON TABLE public.orders TO {r.strip()};")
                    print(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE quant_user IN SCHEMA public "
                        f"GRANT SELECT ON TABLES TO {r.strip()};"
                    )
        sys.exit(0)
    if (state / "restore_fail.txt").exists():
        sys.exit(1)
    target_db = args[args.index("-d") + 1] if "-d" in args else ""
    if target_db not in get_dbs():
        sys.exit(1)
    (state / f"restored_{target_db}.ok").write_text("UTC_RESTORED", encoding="utf-8")
    sys.exit(0)

if tool == "psql":
    db = args[args.index("-d") + 1] if "-d" in args else ""
    sql = ""
    if "-c" in args:
        sql = args[args.index("-c") + 1]
    elif "-tAc" in args:
        sql = args[args.index("-tAc") + 1]
    elif not sys.stdin.isatty():
        sql = sys.stdin.read()
    if "pg_database" in sql:
        for d in get_dbs():
            if f"'{d}'" in sql:
                print("1")
                sys.exit(0)
        sys.exit(0)
    if "pg_roles" in sql and "rolsuper" in sql:
        roles_map = get_roles()
        m = re.search(r"rolname = '([^']+)'", sql)
        if m and m.group(1) in roles_map:
            s_flag, l_flag = roles_map[m.group(1)]
            print(f"{s_flag}:{l_flag}")
        sys.exit(0)
    if "CREATE ROLE quant_app_role" in sql:
        roles_map = get_roles()
        roles_map.setdefault("quant_app_role", ("0", "0"))
        save_roles(roles_map)
        with role_ops_log.open("a", encoding="utf-8") as rfh:
            rfh.write("ROLE quant_app_role NOLOGIN\\n")
    for m in re.finditer(r'CREATE ROLE "([a-z0-9_]+)" WITH LOGIN', sql):
        roles_map = get_roles()
        roles_map[m.group(1)] = ("0", "1")
        save_roles(roles_map)
        with role_ops_log.open("a", encoding="utf-8") as rfh:
            rfh.write(f"ROLE {m.group(1)} LOGIN\\n")
    if "REVOKE TEMP ON DATABASE" in sql:
        with role_ops_log.open("a", encoding="utf-8") as rfh:
            rfh.write(sql.strip() + "\\n")
    if "SET timezone TO 'UTC'" in sql:
        (state / f"tz_{db}.txt").write_text("UTC", encoding="utf-8")
        sys.exit(0)
    sys.exit(0)

if tool == "createdb":
    add_db(args[-1])
    sys.exit(0)
"""
    helper.write_text(
        stub_source.replace("__STATE_DIR__", repr(str(state_dir))),
        encoding="utf-8",
    )

    py_posix = py.replace(os.sep, "/")
    helper_posix = str(helper).replace(os.sep, "/")
    for tool in ("pg_dump", "pg_restore", "psql", "createdb"):
        if os.name == "nt":
            (bin_dir / f"{tool}.cmd").write_text(
                f'@echo off\r\n"{py}" "{helper}" {tool} %*\r\n', encoding="utf-8"
            )
        sh_wrapper = bin_dir / tool
        sh_wrapper.write_text(
            f'#!/usr/bin/env bash\nexec "{py_posix}" "{helper_posix}" {tool} "$@"\n',
            encoding="utf-8",
        )
        if os.name != "nt":
            sh_wrapper.chmod(0o755)


def test_powershell_backup_restore_script_matrix(tmp_path: Path) -> None:
    """Verify PowerShell backup/restore scripts across valid, invalid, guard, and confirm paths."""
    ps = _find_powershell()
    if ps is None:
        if os.getenv("REQUIRE_POWERSHELL_TESTS") == "1":
            pytest.fail("REQUIRE_POWERSHELL_TESTS=1 set, but PowerShell was not found.")
        pytest.skip("PowerShell not available in current environment.")

    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    backup_dir = tmp_path / "backups"
    _write_pg_stubs(bin_dir, state_dir)

    env = os.environ.copy()
    for key in (
        "APP_DB_PASSWORD",
        "BACKEND_DB_PASSWORD",
        "APP_DB_USER",
        "BACKEND_DB_USER",
        "CONTAINER_NAME",
    ):
        env.pop(key, None)
    env["PQTS_SKIP_DOTENV"] = "1"
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["POSTGRES_HOST"] = "127.0.0.1"
    env["POSTGRES_PORT"] = "5432"
    env["POSTGRES_DB"] = "quant_src"
    env["POSTGRES_USER"] = "quant_user"
    env["POSTGRES_PASSWORD"] = "stub_pw_only"

    def run_ps(
        script: Path,
        args: list[str],
        *,
        stdin_text: str | None = None,
        db_override: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        run_env = env.copy()
        if db_override is not None:
            run_env["POSTGRES_DB"] = db_override
        cmd = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args]
        return subprocess.run(  # noqa: S603
            cmd,
            env=run_env,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=30,
        )

    # 1. Invalid DB name rejection on backup
    res_bad_db = run_ps(BACKUP_PS1, ["-BackupDir", str(backup_dir)], db_override="bad;drop_db")
    assert res_bad_db.returncode != 0

    # 2. Empty backup rejection (0-byte file) leaves no partial dump/checksum files
    (state_dir / "dump_mode.txt").write_text("empty", encoding="utf-8")
    res_empty = run_ps(BACKUP_PS1, ["-BackupDir", str(backup_dir)])
    assert res_empty.returncode != 0
    assert list(backup_dir.glob("*")) == []
    (state_dir / "dump_mode.txt").write_text("valid", encoding="utf-8")

    # 3. Successful backup creation + non-empty + BOM-free SHA-256
    res_ok = run_ps(BACKUP_PS1, ["-BackupDir", str(backup_dir)])
    assert res_ok.returncode == 0, res_ok.stderr
    dumps = list(backup_dir.glob("quant_src_*.dump"))
    assert len(dumps) == 1
    dump_path = dumps[0]
    sha_path = Path(f"{dump_path}.sha256")
    assert dump_path.stat().st_size > 0
    assert sha_path.exists()
    sha_bytes = sha_path.read_bytes()
    assert not sha_bytes.startswith(b"\xef\xbb\xbf")
    expected_sha = hashlib.sha256(dump_path.read_bytes()).hexdigest()
    assert expected_sha in sha_path.read_text(encoding="utf-8")

    # 4. Invalid target database name rejection on restore
    res_bad_target = run_ps(
        RESTORE_PS1, ["-BackupFile", str(dump_path), "-TargetDatabase", "bad;target"]
    )
    assert res_bad_target.returncode != 0

    # 5. Missing checksum rejection
    no_sha_dump = backup_dir / "no_sha.dump"
    no_sha_dump.write_bytes(dump_path.read_bytes())
    res_no_sha = run_ps(
        RESTORE_PS1, ["-BackupFile", str(no_sha_dump), "-TargetDatabase", "quant_scratch"]
    )
    assert res_no_sha.returncode != 0

    # 6. Checksum mismatch rejection
    bad_sha_dump = backup_dir / "bad_sha.dump"
    bad_sha_dump.write_bytes(dump_path.read_bytes())
    Path(f"{bad_sha_dump}.sha256").write_text(("0" * 64) + "  bad_sha.dump\n", encoding="utf-8")
    res_bad_sha = run_ps(
        RESTORE_PS1, ["-BackupFile", str(bad_sha_dump), "-TargetDatabase", "quant_scratch"]
    )
    assert res_bad_sha.returncode != 0

    # 7. Restore into brand-new scratch DB (createdb + UTC timezone + pg_restore)
    res_new = run_ps(
        RESTORE_PS1, ["-BackupFile", str(dump_path), "-TargetDatabase", "quant_scratch"]
    )
    assert res_new.returncode == 0, res_new.stderr
    assert (state_dir / "tz_quant_scratch.txt").read_text(encoding="utf-8").strip() == "UTC"
    assert (state_dir / "restored_quant_scratch.ok").exists()

    # 8. Existing DB overwrite protection without -ConfirmOverwrite
    res_guard = run_ps(
        RESTORE_PS1, ["-BackupFile", str(dump_path), "-TargetDatabase", "quant_scratch"]
    )
    assert res_guard.returncode != 0

    # 9. Existing DB overwrite mismatch rejection
    res_wrong = run_ps(
        RESTORE_PS1,
        [
            "-BackupFile",
            str(dump_path),
            "-TargetDatabase",
            "quant_scratch",
            "-ConfirmOverwrite",
        ],
        stdin_text="wrong_db_name\n",
    )
    assert res_wrong.returncode != 0

    # 10. Explicit overwrite confirmation match succeeds cleanly on scratch DB
    (state_dir / "restored_quant_scratch.ok").unlink()
    res_confirm = run_ps(
        RESTORE_PS1,
        [
            "-BackupFile",
            str(dump_path),
            "-TargetDatabase",
            "quant_scratch",
            "-ConfirmOverwrite",
        ],
        stdin_text="quant_scratch\n",
    )
    assert res_confirm.returncode == 0, res_confirm.stderr
    assert (state_dir / "restored_quant_scratch.ok").exists()

    # 11. Confirm source database 'quant_src' was never restored over, altered, or created
    assert not (state_dir / "restored_quant_src.ok").exists()
    assert not (state_dir / "tz_quant_src.txt").exists()
    call_lines = (state_dir / "calls.log").read_text(encoding="utf-8").splitlines()
    assert any(ln.startswith("pg_restore ") and " -d quant_scratch" in ln for ln in call_lines)
    assert any(ln.startswith("createdb ") and ln.endswith(" quant_scratch") for ln in call_lines)
    assert not any("--no-owner" in ln or "--no-privileges" in ln for ln in call_lines)
    assert any(
        ln.startswith("pg_restore ") and "--exit-on-error" in ln and " -d quant_scratch" in ln
        for ln in call_lines
    )
    assert not any(
        ln.startswith(("pg_restore ", "psql ")) and " -d quant_src" in ln for ln in call_lines
    )
    assert not any(ln.startswith("createdb ") and ln.endswith(" quant_src") for ln in call_lines)

    # 12. Security invariants: missing ACL login role fails closed without APP_DB_PASSWORD,
    #     provisions cleanly when APP_DB_PASSWORD is set without leaking secret in argv,
    #     rejects superuser ACL roles, and fails immediately on pg_restore error.
    (state_dir / "schema_roles.txt").write_text("quant_app\n", encoding="utf-8")
    res_missing_role = run_ps(
        RESTORE_PS1, ["-BackupFile", str(dump_path), "-TargetDatabase", "quant_ps_role_test"]
    )
    assert res_missing_role.returncode != 0
    assert "APP_DB_PASSWORD" in (res_missing_role.stderr + res_missing_role.stdout)

    env_with_app_pwd = env.copy()
    env_with_app_pwd["APP_DB_PASSWORD"] = "StrongAppPass#2026"
    res_prov = subprocess.run(  # noqa: S603
        [
            ps,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(RESTORE_PS1),
            "-BackupFile",
            str(dump_path),
            "-TargetDatabase",
            "quant_ps_role_test",
        ],
        env=env_with_app_pwd,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert res_prov.returncode == 0, res_prov.stderr
    assert "StrongAppPass#2026" not in (state_dir / "calls.log").read_text(encoding="utf-8")
    assert "ROLE quant_app LOGIN" in (state_dir / "role_ops.log").read_text(encoding="utf-8")
    assert "REVOKE TEMP ON DATABASE" in (state_dir / "role_ops.log").read_text(encoding="utf-8")

    (state_dir / "roles.txt").write_text("quant_app:1:1\n", encoding="utf-8")
    assert (
        run_ps(
            RESTORE_PS1,
            [
                "-BackupFile",
                str(dump_path),
                "-TargetDatabase",
                "quant_ps_role_test",
                "-ConfirmOverwrite",
            ],
            stdin_text="quant_ps_role_test\n",
        ).returncode
        != 0
    )

    (state_dir / "roles.txt").write_text("quant_app:0:1\n", encoding="utf-8")
    (state_dir / "restore_fail.txt").write_text("fail", encoding="utf-8")
    assert (
        run_ps(
            RESTORE_PS1,
            ["-BackupFile", str(dump_path), "-TargetDatabase", "quant_ps_fail_test"],
        ).returncode
        != 0
    )


def test_bash_backup_restore_script_matrix(tmp_path: Path) -> None:
    """Verify Bash backup/restore scripts across valid, invalid, guard, and confirm paths."""
    bash_exe = _find_bash()
    if bash_exe is None:
        if os.getenv("REQUIRE_BASH_TESTS") == "1":
            pytest.fail("REQUIRE_BASH_TESTS=1 set, but Bash was not found.")
        pytest.skip("Bash shell not available in current environment.")

    bin_dir = tmp_path / "shbin"
    state_dir = tmp_path / "shstate"
    backup_dir = tmp_path / "shbackups"
    _write_pg_stubs(bin_dir, state_dir)

    def to_posix(p: Path) -> str:
        s = str(p).replace("\\", "/")
        if os.name == "nt" and len(s) >= 2 and s[1] == ":":
            return f"/{s[0].lower()}{s[2:]}"
        return s

    env = os.environ.copy()
    for key in (
        "APP_DB_PASSWORD",
        "BACKEND_DB_PASSWORD",
        "APP_DB_USER",
        "BACKEND_DB_USER",
        "CONTAINER_NAME",
    ):
        env.pop(key, None)
    env["PQTS_SKIP_DOTENV"] = "1"
    env["BACKUP_DIR"] = to_posix(backup_dir)
    env["POSTGRES_HOST"] = "127.0.0.1"
    env["POSTGRES_PORT"] = "5432"
    env["POSTGRES_DB"] = "quant_src"
    env["POSTGRES_USER"] = "quant_user"
    env["POSTGRES_PASSWORD"] = "stub_pw_only"

    bin_posix = to_posix(bin_dir)

    def run_bash(
        script: Path,
        args: str,
        *,
        stdin_text: str | None = None,
        db_override: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        run_env = env.copy()
        if db_override is not None:
            run_env["POSTGRES_DB"] = db_override
        cmd = f'export PATH="{bin_posix}:$PATH"; bash "{to_posix(script)}" {args}'
        return subprocess.run(  # noqa: S603
            [bash_exe, "-c", cmd],
            env=run_env,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=30,
        )

    # 1. Invalid DB name rejection on backup
    assert run_bash(BACKUP_SH, "", db_override="bad;drop_db").returncode != 0

    # 2. Empty backup rejection leaves no partial dump/checksum files
    (state_dir / "dump_mode.txt").write_text("empty", encoding="utf-8")
    assert run_bash(BACKUP_SH, "").returncode != 0
    assert list(backup_dir.glob("*")) == []
    (state_dir / "dump_mode.txt").write_text("valid", encoding="utf-8")

    # 3. Successful backup creation + non-empty + sha256
    res_ok = run_bash(BACKUP_SH, "")
    assert res_ok.returncode == 0, res_ok.stderr
    dumps = list(backup_dir.glob("quant_src_*.dump"))
    assert len(dumps) == 1
    dump_path = dumps[0]
    sha_path = Path(f"{dump_path}.sha256")
    assert dump_path.stat().st_size > 0 and sha_path.exists()
    expected_sha = hashlib.sha256(dump_path.read_bytes()).hexdigest()
    assert expected_sha in sha_path.read_text(encoding="utf-8")

    # 4. Invalid target database name rejection
    bad_tgt = f'--backup-file "{to_posix(dump_path)}" --target-db "bad;target"'
    assert run_bash(RESTORE_SH, bad_tgt).returncode != 0

    # 5. Missing checksum rejection
    no_sha_dump = backup_dir / "no_sha.dump"
    no_sha_dump.write_bytes(dump_path.read_bytes())
    no_sha_args = f'--backup-file "{to_posix(no_sha_dump)}" --target-db quant_sh_scratch'
    assert run_bash(RESTORE_SH, no_sha_args).returncode != 0

    # 6. Checksum mismatch rejection
    bad_sha_dump = backup_dir / "bad_sha.dump"
    bad_sha_dump.write_bytes(dump_path.read_bytes())
    Path(f"{bad_sha_dump}.sha256").write_text(("0" * 64) + "  bad_sha.dump\n", encoding="utf-8")
    bad_sha_args = f'--backup-file "{to_posix(bad_sha_dump)}" --target-db quant_sh_scratch'
    assert run_bash(RESTORE_SH, bad_sha_args).returncode != 0

    # 7. Restore into brand-new scratch DB (createdb + UTC timezone + pg_restore)
    ok_args = f'--backup-file "{to_posix(dump_path)}" --target-db quant_sh_scratch'
    res_new = run_bash(RESTORE_SH, ok_args)
    assert res_new.returncode == 0, res_new.stderr
    assert (state_dir / "tz_quant_sh_scratch.txt").read_text(encoding="utf-8").strip() == "UTC"
    assert (state_dir / "restored_quant_sh_scratch.ok").exists()

    # 8. Overwrite guard without --confirm-overwrite
    assert run_bash(RESTORE_SH, ok_args).returncode != 0

    # 9. Overwrite confirmation mismatch
    assert (
        run_bash(
            RESTORE_SH,
            f"{ok_args} --confirm-overwrite",
            stdin_text="wrong_name\n",
        ).returncode
        != 0
    )

    # 10. Explicit overwrite confirmation match succeeds cleanly on scratch DB
    (state_dir / "restored_quant_sh_scratch.ok").unlink()
    res_conf = run_bash(
        RESTORE_SH,
        f"{ok_args} --confirm-overwrite",
        stdin_text="quant_sh_scratch\n",
    )
    assert res_conf.returncode == 0, res_conf.stderr
    assert (state_dir / "restored_quant_sh_scratch.ok").exists()

    # 11. Confirm source database 'quant_src' was never overwritten or altered
    assert not (state_dir / "restored_quant_src.ok").exists()
    assert not (state_dir / "tz_quant_src.txt").exists()
    call_lines = (state_dir / "calls.log").read_text(encoding="utf-8").splitlines()
    assert any(ln.startswith("pg_restore ") and " -d quant_sh_scratch" in ln for ln in call_lines)
    assert any(ln.startswith("createdb ") and ln.endswith(" quant_sh_scratch") for ln in call_lines)

    # 12. Literal $ characters (e.g. PBKDF2-SHA256 hashes) in .env must not trigger unbound vars
    dotenv_probe = tmp_path / "pbkdf2_probe.env"
    dotenv_probe.write_text(
        'PROMOTION_REVIEWER_TOKEN_HASHES={"operator":"pbkdf2_sha256$210000$abcd1234$deadbeef"}\n',
        encoding="utf-8",
    )
    probe_env = env.copy()
    probe_env["DOTENV_PATH"] = to_posix(dotenv_probe)
    for probe_script, probe_args in [
        (BACKUP_SH, ""),
        (RESTORE_SH, f"{ok_args} --confirm-overwrite"),
    ]:
        probe_res = subprocess.run(  # noqa: S603
            [
                bash_exe,
                "-c",
                f'export PATH="{bin_posix}:$PATH"; bash "{to_posix(probe_script)}" {probe_args}',
            ],
            env=probe_env,
            stdin=subprocess.DEVNULL if probe_script == BACKUP_SH else None,
            input="quant_sh_scratch\n" if probe_script == RESTORE_SH else None,
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert probe_res.returncode == 0, probe_res.stderr
    assert not any(
        ln.startswith(("pg_restore ", "psql ")) and " -d quant_src" in ln for ln in call_lines
    )
    assert not any(ln.startswith("createdb ") and ln.endswith(" quant_src") for ln in call_lines)
    all_calls = (state_dir / "calls.log").read_text(encoding="utf-8").splitlines()
    assert not any("--no-owner" in ln or "--no-privileges" in ln for ln in all_calls)
    assert any(
        ln.startswith("pg_restore ") and "--exit-on-error" in ln and " -d quant_sh_scratch" in ln
        for ln in all_calls
    )

    # 13. Security invariants for Bash restore script
    (state_dir / "schema_roles.txt").write_text("quant_app\n", encoding="utf-8")
    assert (
        run_bash(
            RESTORE_SH,
            f'--backup-file "{to_posix(dump_path)}" --target-db quant_sh_role_test',
        ).returncode
        != 0
    )

    prov_sh_env = env.copy()
    prov_sh_env["APP_DB_PASSWORD"] = "StrongBashAppPass#2026"
    res_sh_prov = subprocess.run(  # noqa: S603
        [
            bash_exe,
            "-c",
            f'export PATH="{bin_posix}:$PATH"; bash "{to_posix(RESTORE_SH)}" '
            f'--backup-file "{to_posix(dump_path)}" --target-db quant_sh_role_test',
        ],
        env=prov_sh_env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert res_sh_prov.returncode == 0, res_sh_prov.stderr
    assert "StrongBashAppPass#2026" not in (state_dir / "calls.log").read_text(encoding="utf-8")
    assert "ROLE quant_app LOGIN" in (state_dir / "role_ops.log").read_text(encoding="utf-8")

    (state_dir / "roles.txt").write_text("quant_app:1:1\n", encoding="utf-8")
    sh_sup = (
        f'--backup-file "{to_posix(dump_path)}" --target-db quant_sh_role_test --confirm-overwrite'
    )
    assert (
        run_bash(
            RESTORE_SH,
            sh_sup,
            stdin_text="quant_sh_role_test\n",
        ).returncode
        != 0
    )
