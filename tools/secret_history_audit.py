"""Аудит истории Git на случайно закоммиченные секреты (без чтения содержимого).

Проверяет, какие коммиты добавляли в индекс файлы, похожие на секреты
(`*.secret`, `.env`, `*.db`, `*.session`, `*.pem`, `*.key`), и печатает только имена
файлов и SHA коммитов. Содержимое файлов не читается и не выводится.

Код выхода 0 — чисто, 1 — найдены совпадения, 2 — ошибка git.

Использование::

    python -m tools.secret_history_audit
    python -m tools.secret_history_audit --all-refs      # включая origin/*
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys


PATTERNS = ("*.secret", ".env", "*.env", "*.db", "*.session", "*.pem", "*.key", "*.p12", "*.pfx")
MAX_REPORTED = 40
HEADER_RE = re.compile(r"^(?P<sha>[0-9a-f]{7,40}) (?P<date>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")


def _git(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} завершился с ошибкой")
    return result.stdout


def find_secret_commits(all_refs: bool = True) -> list[tuple[str, str, str]]:
    """Возвращает [(sha, дата, путь)] для коммитов, добавивших похожие на секреты файлы."""
    scope = ["log", "--all"] if all_refs else ["log"]
    revisions = _git(*scope, "--format=%H %cI", "--name-only", "--diff-filter=A", "--", *PATTERNS)
    found: list[tuple[str, str, str]] = []
    sha = date = ""
    for line in revisions.splitlines():
        line = line.strip()
        if not line:
            continue
        header = HEADER_RE.match(line)
        if header:
            sha, date = header.group("sha")[:12], header.group("date")
            continue
        found.append((sha, date, line))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Аудит истории Git на секреты (только имена файлов)")
    parser.add_argument("--current-branch-only", action="store_true", help="не смотреть origin/* и другие ветки")
    args = parser.parse_args(argv)
    try:
        found = find_secret_commits(all_refs=not args.current_branch_only)
    except (RuntimeError, FileNotFoundError) as error:
        print(f"Ошибка git: {error}", file=sys.stderr)
        return 2
    if not found:
        print("OK: в истории нет файлов, похожих на секреты.")
        return 0
    print(f"ВНИМАНИЕ: найдено {len(found)} добавлений файлов, похожих на секреты.")
    for sha, date, path in found[:MAX_REPORTED]:
        print(f"  {sha}  {date}  {path}")
    if len(found) > MAX_REPORTED:
        print(f"  … и ещё {len(found) - MAX_REPORTED}")
    print("Действия: docs/SECRET_HISTORY_PURGE.md (ротация ключа → перевыпуск сессий → очистка истории).")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
