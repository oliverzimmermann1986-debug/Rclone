"""Admin-CLI: Passwort/Secret, Doctor, Plan, Check und Log-Wartung."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import stat
import sys
import tempfile
import time
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import bcrypt
import yaml

from .config_store import get_config
from .config_validation import ConfigValidationError, validate_config
from .db import get_db
from .file_lock import acquire as acquire_file_lock
from .file_lock import release as release_file_lock
from .maintenance import prune_logs
from .push_notifications import revoke_all_push_devices


def _rotate_sessions(data: dict) -> dict:
    web = data.setdefault("web", {})
    try:
        version = int(web.get("session_version", 1) or 1)
    except (TypeError, ValueError):
        version = 1
    web["session_version"] = max(1, version) + 1
    return web


def cmd_set_password(args) -> int:
    password = args.password
    if not password:
        password = getpass.getpass("Neues Passwort: ")
        confirmation = getpass.getpass("Wiederholen: ")
        if password != confirmation:
            print("✗ Passwörter unterschiedlich")
            return 1
    if password != password.strip():
        print("✗ Passwort darf nicht mit Leerzeichen beginnen oder enden")
        return 1
    if len(password) < 12:
        print("✗ Passwort muss mindestens 12 Zeichen haben")
        return 1
    encoded = password.encode("utf-8")
    if len(encoded) > 72:
        print("✗ Passwort darf höchstens 72 UTF-8-Bytes lang sein")
        return 1
    try:
        password_hash = bcrypt.hashpw(encoded, bcrypt.gensalt(rounds=12)).decode(
            "ascii"
        )
    except ValueError as exc:
        print(f"✗ Passwort kann nicht verarbeitet werden: {exc}")
        return 1

    def updater(data: dict) -> None:
        web = _rotate_sessions(data)
        web["password_hash"] = password_hash
        web["password"] = ""

    store = get_config()
    try:
        revoke_all_push_devices()
        store.update(updater)
    except (OSError, ValueError) as exc:
        print(f"✗ Sitzungen und Push-Geräte konnten nicht widerrufen werden: {exc}")
        return 1
    data_dir = Path(store.get("paths", "data_dir", default="/opt/rclone-sync/data"))
    try:
        (data_dir / ".initial-password").unlink(missing_ok=True)
    except OSError:
        pass
    print("✓ Passwort gespeichert; bestehende Sessions wurden abgemeldet")
    return 0


def cmd_gen_secret(_args) -> int:
    secret = secrets.token_urlsafe(48)

    def updater(data: dict) -> None:
        web = _rotate_sessions(data)
        web["secret_key"] = secret

    try:
        revoke_all_push_devices()
        get_config().update(updater)
    except (OSError, ValueError) as exc:
        print(f"✗ Sitzungen und Push-Geräte konnten nicht widerrufen werden: {exc}")
        return 1
    print(
        f"✓ Neuer secret_key gesetzt ({len(secret)} Zeichen); bestehende Sessions wurden abgemeldet"
    )
    return 0


def cmd_plan(args) -> int:
    from .jobs.rclone_sync import build_job_plan

    pairs = (
        [part.strip() for part in args.pairs.split(",") if part.strip()]
        if args.pairs
        else None
    )
    result = build_job_plan(dry_run=not args.no_dry_run, pairs_filter=pairs)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


def cmd_doctor(_args) -> int:
    from .routes.api_diagnostics import doctor

    result = doctor()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


def cmd_check_pair(args) -> int:
    from .jobs.rclone_sync import run_pair_check

    result = run_pair_check(args.name, one_way=args.one_way, download=args.download)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def cmd_prune_logs(args) -> int:
    if args.days < 1:
        print("✗ --days muss mindestens 1 sein")
        return 1
    result = prune_logs(days=args.days, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_db_maintenance(args) -> int:
    if args.days < 1:
        print("✗ --days muss mindestens 1 sein")
        return 1
    if args.keep_latest < 0:
        print("✗ --keep-latest darf nicht negativ sein")
        return 1
    db = get_db()
    integrity = db.integrity_check()
    deleted = 0
    if args.delete:
        deleted = db.jobs_prune(args.days, args.keep_latest)
        db.auth_prune(7)
        db.checkpoint()
    print(
        json.dumps(
            {
                "integrity": integrity,
                "deleted_jobs": deleted,
                "stats": db.stats(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if integrity.get("ok") else 2


def _configured_path() -> Path:
    return Path(os.getenv("RCLONE_SYNC_CONFIG", "/opt/rclone-sync/data/config.yaml"))


@contextmanager
def _config_file_lock(path: Path) -> Iterator[None]:
    """Verwendet denselben Lockpfad wie Config, auch wenn die Hauptdatei defekt ist."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, stat.S_IRUSR | stat.S_IWUSR)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Config-Lock ist keine reguläre Datei")
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        acquire_file_lock(fd)
        yield
    finally:
        try:
            release_file_lock(fd)
        finally:
            os.close(fd)


def cmd_validate_config(_args) -> int:
    try:
        normalized, warnings = validate_config(get_config().snapshot())
    except (OSError, UnicodeError, ValueError, ConfigValidationError) as exc:
        print(f"✗ Konfiguration ungültig: {exc}")
        return 2
    print(
        json.dumps(
            {
                "ok": True,
                "warnings": warnings,
                "pairs": len((normalized.get("backup") or {}).get("pairs") or []),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_restore_config_backup(args) -> int:
    primary = _configured_path()
    backup = primary.with_suffix(primary.suffix + ".bak")
    if not backup.exists() or backup.is_symlink() or not backup.is_file():
        print(f"✗ Keine sichere reguläre Sicherung gefunden: {backup}")
        return 1
    if not args.yes:
        print("Abbruch: --yes ist für die Wiederherstellung erforderlich.")
        print(f"Quelle: {backup}")
        print(f"Ziel:   {primary}")
        return 1

    try:
        with _config_file_lock(primary):
            raw = backup.read_bytes()
            parsed = yaml.safe_load(raw.decode("utf-8")) or {}
            normalized, _warnings = validate_config(parsed)
            # A rollback restores operational settings, never old bearer authority.
            # A fresh secret also invalidates tokens from a previously restored copy.
            web = normalized.setdefault("web", {})
            web["secret_key"] = secrets.token_urlsafe(48)
            _rotate_sessions(normalized)
            restored_raw = yaml.safe_dump(
                normalized, allow_unicode=True, sort_keys=False
            ).encode("utf-8")

            primary.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{primary.name}.",
                suffix=".restore.tmp",
                dir=str(primary.parent),
            )
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(restored_raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
                invalid = None
                if primary.is_symlink():
                    raise OSError("Zielkonfiguration darf kein Symlink sein")
                if primary.exists():
                    if not primary.is_file():
                        raise OSError("Zielkonfiguration ist keine reguläre Datei")
                    invalid = primary.with_name(
                        f"{primary.name}.invalid-{time.strftime('%Y%m%d-%H%M%S')}"
                        f"-{secrets.token_hex(2)}"
                    )
                    # Der Hardlink bewahrt die alte Datei, ohne die primäre
                    # Konfiguration vor dem atomaren Replace wegzubewegen.
                    os.link(primary, invalid, follow_symlinks=False)
                    os.chmod(invalid, stat.S_IRUSR | stat.S_IWUSR)
                os.replace(tmp, primary)
                try:
                    directory_fd = os.open(
                        primary.parent, getattr(os, "O_DIRECTORY", 0)
                    )
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
            finally:
                tmp.unlink(missing_ok=True)
    except (
        OSError,
        UnicodeError,
        yaml.YAMLError,
        ConfigValidationError,
        ValueError,
    ) as exc:
        print(f"✗ Sicherung konnte nicht wiederhergestellt werden: {exc}")
        return 2

    print(f"✓ Konfiguration aus {backup} wiederhergestellt")
    if invalid:
        print(f"  Vorherige Datei gesichert als {invalid}")
    return 0


def _read_bootstrap_passphrase(
    fd: int | None, prompt: str, *, confirm: bool = False
) -> str:
    if fd is None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                passphrase = getpass.getpass(prompt)
                if confirm and passphrase != getpass.getpass(
                    "Passphrase wiederholen: "
                ):
                    raise ValueError("Passphrasen stimmen nicht überein")
            except (getpass.GetPassWarning, EOFError) as exc:
                raise ValueError(
                    "Verdeckte Eingabe nicht verfügbar. Verwende --passphrase-fd."
                ) from exc
        return passphrase

    with os.fdopen(os.dup(fd), "rb") as source:
        raw = source.readline(4099).removesuffix(b"\n").removesuffix(b"\r")
    if not 1 <= len(raw) <= 4096:
        raise ValueError(
            "Der Dateideskriptor muss eine Passphrase von bis zu 4096 Bytes liefern."
        )
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise ValueError(
            "Die Passphrase muss als UTF-8 gelesen werden können."
        ) from exc


def cmd_bootstrap_export(args) -> int:
    from .bootstrap_export import create_encrypted_bootstrap_bundle

    try:
        passphrase = _read_bootstrap_passphrase(
            args.passphrase_fd,
            "Passphrase für Bootstrap-Export (min. 12 Zeichen): ",
            confirm=True,
        )
        envelope = create_encrypted_bootstrap_bundle(
            get_config().snapshot(),
            passphrase=passphrase,
            include_secrets=bool(getattr(args, "include_secrets", False)),
            include_rclone_conf=not args.without_rclone_conf,
        )
        out_path = Path(args.output).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(envelope, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(out_path, 0o600)
        except OSError:
            pass
    except Exception as exc:
        print(f"✗ Bootstrap-Export fehlgeschlagen: {exc}")
        return 1
    print(f"✓ Verschlüsseltes Bootstrap-Paket geschrieben: {out_path}")
    return 0


def cmd_verify_audit(_args) -> int:
    db = get_db()
    status = db.audit_verify_chain()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0 if status.get("ok") else 2


def cmd_list_hooks(_args) -> int:
    from .hooks import list_available_hooks

    result = list_available_hooks(get_config().snapshot())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_bootstrap_restore(args) -> int:
    from .bootstrap_export import decrypt_bootstrap_bundle
    from .rclone_args import resolve_rclone_config_path

    bundle_path = Path(args.bundle).expanduser()
    if not bundle_path.is_file():
        print(f"✗ Bootstrap-Paket nicht gefunden: {bundle_path}")
        return 1
    if not args.yes:
        print("Abbruch: --yes ist für die Bootstrap-Wiederherstellung erforderlich.")
        return 1
    try:
        passphrase = _read_bootstrap_passphrase(
            args.passphrase_fd, "Passphrase des Bootstrap-Pakets: "
        )
        envelope = json.loads(bundle_path.read_text(encoding="utf-8"))
        bundle = decrypt_bootstrap_bundle(envelope, passphrase=passphrase)
        restored_cfg = dict(bundle.get("config") or {})
        web_pre = dict(restored_cfg.get("web") or {})
        web_pre["secret_key"] = secrets.token_urlsafe(48)
        restored_cfg["web"] = web_pre
        normalized, _warnings = validate_config(restored_cfg)
        _rotate_sessions(normalized)
        primary = _configured_path()
        primary.parent.mkdir(parents=True, exist_ok=True)
        with _config_file_lock(primary):
            primary.write_text(
                yaml.safe_dump(normalized, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            try:
                os.chmod(primary, 0o600)
            except OSError:
                pass
        if args.restore_rclone_conf and bundle.get("rclone_conf"):
            rclone_target = resolve_rclone_config_path()
            if rclone_target is not None:
                rclone_target.parent.mkdir(parents=True, exist_ok=True)
                rclone_target.write_text(str(bundle["rclone_conf"]), encoding="utf-8")
                try:
                    os.chmod(rclone_target, 0o600)
                except OSError:
                    pass
    except Exception as exc:
        print(f"✗ Bootstrap-Wiederherstellung fehlgeschlagen: {exc}")
        return 2
    print(f"✓ Bootstrap-Konfiguration wiederhergestellt nach {_configured_path()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)

    command = sub.add_parser("set-password", help="Web-Passwort setzen")
    command.add_argument("password", nargs="?")
    command.set_defaults(func=cmd_set_password)

    command = sub.add_parser("gen-secret", help="Session-Secret neu erzeugen")
    command.set_defaults(func=cmd_gen_secret)

    command = sub.add_parser("plan", help="rclone-Ausführungsplan anzeigen")
    command.add_argument("--pairs", help="Kommagetrennte Pair-Namen")
    command.add_argument(
        "--no-dry-run", action="store_true", help="Plan ohne --dry-run zeigen"
    )
    command.set_defaults(func=cmd_plan)

    command = sub.add_parser("doctor", help="Diagnose ausführen")
    command.set_defaults(func=cmd_doctor)

    command = sub.add_parser("check-pair", help="Read-only rclone check für Pair")
    command.add_argument("name")
    command.add_argument("--one-way", action="store_true")
    command.add_argument("--download", action="store_true")
    command.set_defaults(func=cmd_check_pair)

    command = sub.add_parser("prune-logs", help="alte Logs löschen")
    command.add_argument("--days", type=int, default=30)
    command.add_argument("--dry-run", action="store_true", default=True)
    command.add_argument("--delete", dest="dry_run", action="store_false")
    command.set_defaults(func=cmd_prune_logs)

    command = sub.add_parser(
        "db-maintenance", help="DB prüfen und optional alte Jobs löschen"
    )
    command.add_argument("--days", type=int, default=180)
    command.add_argument("--keep-latest", type=int, default=500)
    command.add_argument("--delete", action="store_true")
    command.set_defaults(func=cmd_db_maintenance)

    command = sub.add_parser(
        "validate-config", help="Konfiguration vollständig validieren"
    )
    command.set_defaults(func=cmd_validate_config)

    command = sub.add_parser(
        "restore-config-backup",
        help="letzte automatisch erzeugte config.yaml.bak wiederherstellen",
    )
    command.add_argument(
        "--yes", action="store_true", help="Wiederherstellung verbindlich bestätigen"
    )
    command.set_defaults(func=cmd_restore_config_backup)

    command = sub.add_parser(
        "bootstrap-export",
        help="Verschlüsseltes Disaster-Recovery-Bootstrap-Paket exportieren",
        allow_abbrev=False,
    )
    command.add_argument("output", help="Zieldatei (.enc.json)")
    command.add_argument(
        "--passphrase-fd",
        type=int,
        help="Passphrase als UTF-8-Zeile über einen Dateideskriptor einlesen",
    )
    command.add_argument(
        "--include-secrets",
        action="store_true",
        help="Sensible Schlüssel und Tokens unredigiert einschließen",
    )
    command.add_argument(
        "--without-rclone-conf",
        action="store_true",
        help="rclone.conf nicht einschließen",
    )
    command.set_defaults(func=cmd_bootstrap_export)

    command = sub.add_parser(
        "bootstrap-restore",
        help="Verschlüsseltes Disaster-Recovery-Bootstrap-Paket wiederherstellen",
        allow_abbrev=False,
    )
    command.add_argument("bundle", help="Quelldatei (.enc.json)")
    command.add_argument(
        "--passphrase-fd",
        type=int,
        help="Passphrase als UTF-8-Zeile über einen Dateideskriptor einlesen",
    )
    command.add_argument(
        "--restore-rclone-conf",
        action="store_true",
        help="Mitgesicherte rclone.conf ebenfalls wiederherstellen",
    )
    command.add_argument(
        "--yes", action="store_true", help="Wiederherstellung verbindlich bestätigen"
    )
    command.set_defaults(func=cmd_bootstrap_restore)

    command = sub.add_parser(
        "verify-audit",
        help="SHA-256-Hash-Kette des Aktivitätsprotokolls verifizieren",
    )
    command.set_defaults(func=cmd_verify_audit)

    command = sub.add_parser(
        "hooks",
        help="Geprüfte Hook-Skripte in hooks.d auflisten",
    )
    command.set_defaults(func=cmd_list_hooks)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments and arguments[0] in {"bootstrap-export", "bootstrap-restore"}:
        if any(arg.split("=", 1)[0] == "--passphrase" for arg in arguments[1:]):
            print(
                "Passphrasen verdeckt eingeben oder über --passphrase-fd einlesen.",
                file=sys.stderr,
            )
            return 2
    args = build_parser().parse_args(arguments)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
