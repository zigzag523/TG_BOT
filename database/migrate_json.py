"""Перенос данных ВЛАДЕЛЬЦА из старых JSON-файлов в новую БД.

Порядок: резервная копия с контрольными суммами -> чтение -> запись в профиль владельца ->
проверка -> сверка, что исходные файлы не изменились. Исходные файлы не удаляются и не правятся.
Не переносятся: listing_password (секрет — место ему в SecretStore) и last_reply (временный кулдаун).
Повторный запуск безопасен: уже перенесённое не дублируется.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import Config
from database.repository import Repository, iso

STATUS_BY_CATEGORY = {"active": "PAID", "success": "CONFIRMED", "refund": "ROLLED_BACK", "cancelled": "FAILED"}
FLAG_KEYS = ("autoreply", "dry_run", "auto_confirm", "stats_visible")
NOT_MIGRATED = ("listing_password", "last_reply")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def make_backup(paths: list[Path], backup_root: Path, clock=lambda: datetime.now(timezone.utc)) -> Path:
    stamp = clock().strftime("%Y%m%d_%H%M%S")
    backup_root.mkdir(parents=True, exist_ok=True)
    target, number = backup_root / stamp, 1
    while True:                       # никогда не пишем в существующую папку и ничего не перезаписываем
        try:
            target.mkdir()
            break
        except FileExistsError:
            number += 1
            target = backup_root / f"{stamp}_{number}"
    manifest = {}
    for path in paths:
        copy = target / path.name
        shutil.copy2(path, copy)
        if sha256(copy) != sha256(path):
            raise RuntimeError(f"Резервная копия {path.name} не совпала с оригиналом.")
        manifest[path.name] = sha256(copy)
    (target / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return target


def _read(path: Path | None) -> dict | None:
    if path is None or not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: ожидался JSON-объект.")
    return data


def _epoch_iso(value: Any) -> str | None:
    return iso(datetime.fromtimestamp(float(value), tz=timezone.utc)) if isinstance(value, (int, float)) else None


def migrate_owner(repo: Repository, config: Config, state_path: Path | None, stats_path: Path | None,
                  backup_root: Path, dry_run: bool = False) -> dict:
    sources = [p for p in (state_path, stats_path) if p is not None and p.exists()]
    state, stats = _read(state_path), _read(stats_path)
    report: dict[str, Any] = {"dry_run": dry_run, "backup": None, "deals": 0, "events": 0, "settings_keys": [],
                              "skipped": list(NOT_MIGRATED), "problems": [], "verified": False}

    # --- что переносим (без записи) ---
    patch: dict[str, Any] = {}
    if state:
        flags = {k: bool(v) for k, v in (state.get("state") or {}).items() if k in FLAG_KEYS}
        if flags:
            patch["flags"] = flags
        legacy = {k: state.get(k) for k in ("listing_templates", "active_template", "description_template",
                                            "buyer_comment_template", "default_photo", "listed_keys",
                                            "listing_drafts") if state.get(k) not in (None, "", [], {})}
        if legacy:
            patch["legacy_listing"] = legacy
    events: list[tuple[str, str]] = []
    if state:
        events += [("auto_reply", str(x)) for x in state.get("replied_deals", []) if x]
        events += [("auto_confirm", str(x)) for x in state.get("confirmed_deals", []) if x]
    deals: list[dict] = []
    for key, rec in ((stats or {}).get("deals") or {}).items():
        if not isinstance(rec, dict) or not rec.get("id") or rec.get("cat") not in STATUS_BY_CATEGORY:
            report["problems"].append(f"сделка {key!r}: пропущена (неполные данные)")
            continue
        deals.append({
            "id": str(rec["id"]), "category": rec["cat"], "status": STATUS_BY_CATEGORY[rec["cat"]],
            "name": str(rec.get("name") or ""), "price": rec.get("price") if isinstance(rec.get("price"), (int, float)) else None,
            "paid_at": _epoch_iso(rec.get("paid_ts")), "success_at": _epoch_iso(rec.get("success_ts")),
            "refund_at": _epoch_iso(rec.get("refund_ts")), "cancel_at": _epoch_iso(rec.get("cancel_ts")),
        })
    report.update(settings_keys=sorted(patch), deals=len(deals), events=len(events))
    if dry_run or not sources:
        return report

    # --- резервная копия, затем запись ---
    before = {p: sha256(p) for p in sources}
    report["backup"] = str(make_backup(sources, backup_root))
    owner = repo.get_or_create_user(config.owner_telegram_id)
    scope = repo.scope(owner.id)
    if patch:
        scope.update_settings(patch)
    for event_type, event_id in events:
        scope.claim_event(event_type, event_id)
    for d in deals:
        scope.import_deal(d["id"], d["status"], d["category"], d["name"], d["price"],
                          d["paid_at"], d["success_at"], d["refund_at"], d["cancel_at"])

    # --- проверка ---
    problems = report["problems"]
    saved = scope.get_settings()
    for key in patch:
        if saved.get(key) != patch[key]:
            problems.append(f"настройки: {key} не совпали")
    for d in deals:
        row = scope.get_deal_by_playerok_id(d["id"])
        if row is None or row.category != d["category"] or row.price != d["price"]:
            problems.append(f"сделка {d['id']}: не совпала после переноса")
    for event_type, event_id in events:
        if scope.claim_event(event_type, event_id):  # True = записи не было: откатываем пробу
            scope.release_event(event_type, event_id)
            problems.append(f"событие {event_type}:{event_id} не найдено после переноса")
    for path, digest in before.items():
        if sha256(path) != digest:
            problems.append(f"{path.name}: исходный файл изменился!")
    report["verified"] = not problems
    return report


def _main() -> int:
    """CLI: python -m database.migrate_json --state state.json --stats sales_stats.json"""
    import argparse
    import sys

    from bootstrap_env import load_env_file
    from database.engine import Database

    parser = argparse.ArgumentParser(description="Безопасный перенос legacy JSON владельца в SQLite.")
    parser.add_argument("--state", type=Path, help="legacy state.json")
    parser.add_argument("--stats", type=Path, help="legacy sales_stats.json")
    parser.add_argument("--backup-dir", type=Path, default=Path("backups/json-migration"))
    parser.add_argument("--dry-run", action="store_true", help="Только проверка файлов без записи в БД")
    args = parser.parse_args()
    if args.state is None and args.stats is None:
        parser.error("Нужно указать хотя бы --state или --stats.")
    load_env_file(Path(".env"))
    try:
        config = Config.from_env()
        db = Database(config.db_path)
        db.migrate()
        report = migrate_owner(Repository(db), config, args.state, args.stats, args.backup_dir, args.dry_run)
    except Exception as error:  # noqa: BLE001 — не выводим содержимое JSON и секреты в stderr
        print(f"Ошибка миграции ({type(error).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if args.dry_run or report.get("verified") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
