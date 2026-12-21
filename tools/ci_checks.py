"""Проверки CI для репозитория TG_BOT (без внешних зависимостей).

Запуск::

    python -m tools.ci_checks syntax
    python -m tools.ci_checks imports
    python -m tools.ci_checks architecture
    python -m tools.ci_checks secrets
    python -m tools.ci_checks js
    python -m tools.ci_checks migrations
    python -m tools.ci_checks all

Каждая проверка печатает отчёт и завершается кодом 1 при нарушении, чтобы
workflow падал по-настоящему, а не «зеленел» из-за проглоченной ошибки.
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIRS = ("bot", "core", "database", "modules", "playerok", "plugins", "tools")

FORBIDDEN_ORM = {"sqlalchemy", "peewee", "tortoise", "pony", "django", "mongoengine"}
PLAYEROK_DIRECT = {"playerok.client", "playerok.mock", "playerok.listener", "playerok.auth"}

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("fernet_key", re.compile(r"\b[A-Za-z0-9_-]{43}=\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
)
SENSITIVE_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)\.env$"),
    re.compile(r"\.secret$"),
    re.compile(r"\.db(-wal|-shm|-journal)?$"),
    re.compile(r"\.sqlite[0-9]*$"),
    re.compile(r"\.session(-journal)?$"),
    re.compile(r"\.pem$"),
    re.compile(r"\.key$"),
    re.compile(r"\.p12$"),
    re.compile(r"\.log$"),
    re.compile(r"(^|/)backups/"),
    re.compile(r"secret_store/.+\.secret$"),
)


class CheckFailed(RuntimeError):
    pass


def _tracked_files() -> list[Path]:
    result = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    return [ROOT / name for name in result.stdout.decode("utf-8").split("\0") if name]


def _python_files() -> list[Path]:
    return [path for path in _tracked_files() if path.suffix == ".py"]


def _working_python_files() -> list[Path]:
    """Все Python-файлы рабочего дерева (включая ещё не добавленные в Git)."""
    files: list[Path] = [path for path in ROOT.glob("*.py")]
    for directory in (*PACKAGE_DIRS, "tests"):
        base = ROOT / directory
        if base.is_dir():
            files.extend(path for path in base.rglob("*.py") if "__pycache__" not in path.parts)
    return sorted(set(files))


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return ""


def _imports(path: Path) -> list[tuple[str, int]]:
    """Все импортируемые модули файла: (module, line)."""
    try:
        tree = ast.parse(_read(path))
    except SyntaxError as error:
        raise CheckFailed(f"{path.relative_to(ROOT)}: синтаксическая ошибка: {error}") from None
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.module, node.lineno))
    return found


def check_syntax() -> None:
    targets = [str(path.relative_to(ROOT)) for path in _working_python_files()]
    failed: list[str] = []
    for name in targets:
        try:
            compile(_read(ROOT / name), name, "exec")
        except SyntaxError as error:
            failed.append(f"{name}:{error.lineno}: {error.msg}")
    if failed:
        raise CheckFailed("Ошибки синтаксиса:\n  " + "\n  ".join(failed))
    print(f"syntax: OK ({len(targets)} файлов)")


def _module_names() -> list[str]:
    names: list[str] = []
    for directory in PACKAGE_DIRS:
        base = ROOT / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            parts = list(path.relative_to(ROOT).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            names.append(".".join(parts))
    names.extend(["config", "main", "bootstrap_env", "telegram_bootstrap", "sales_stats"])
    return sorted(set(names))


def check_imports() -> None:
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    failed: list[str] = []
    modules = _module_names()
    for name in modules:
        try:
            importlib.import_module(name)
        except SystemExit:
            failed.append(f"{name}: SystemExit при импорте")
        except Exception as error:  # noqa: BLE001 — нужен полный список
            failed.append(f"{name}: {type(error).__name__}: {error}")
    if failed:
        raise CheckFailed("Не импортируются модули:\n  " + "\n  ".join(failed))
    print(f"imports: OK ({len(modules)} модулей)")


def _user_scope_classes(tree: ast.Module) -> list[ast.ClassDef]:
    """UserScope и его миксины: имена вида `UserScope` / `ScopeXxxMixin`."""
    return [node for node in tree.body if isinstance(node, ast.ClassDef)
            and (node.name == "UserScope" or (node.name.startswith("Scope") and node.name.endswith("Mixin")))]


def check_architecture() -> None:
    problems: list[str] = []

    for path in _python_files():
        relative = path.relative_to(ROOT)
        module_text = str(relative)
        for module, line in _imports(path):
            root = module.split(".")[0]
            if root in FORBIDDEN_ORM:
                problems.append(f"{module_text}:{line}: ORM запрещён ({module})")
            if module_text.startswith("core/") and (module == "bot" or module.startswith("bot.")):
                problems.append(f"{module_text}:{line}: core не должен импортировать bot ({module})")
            if module_text.startswith("modules/"):
                if module in PLAYEROK_DIRECT:
                    problems.append(f"{module_text}:{line}: модуль обращается к Playerok напрямую ({module})")
                if root == "playerok" and module not in {"playerok", "playerok.ports"}:
                    problems.append(f"{module_text}:{line}: разрешён только playerok.ports ({module})")
            if module_text.startswith("bot/handlers/"):
                if root in {"database", "playerok", "modules"}:
                    problems.append(f"{module_text}:{line}: обработчик не должен знать о {module}")

    # Порты Playerok должны описывать все используемые методы: Protocol + mock.
    ports_text = _read(ROOT / "playerok" / "ports.py")
    mock_text = _read(ROOT / "playerok" / "mock.py")
    protocol_methods = set(re.findall(r"^\s{4}(?:async )?def ([a-z_][a-z0-9_]*)", ports_text, re.M))
    missing_mock = sorted(name for name in protocol_methods if name != "close" and f"def {name}" not in mock_text)
    if missing_mock:
        problems.append("playerok/mock.py не реализует методы портов: " + ", ".join(missing_mock))

    # В SQL внутри UserScope (включая вынесенные миксины `database/repositories/scope_*.py`)
    # не должно быть f-строк: только литералы с user_id.
    scope_files = [ROOT / "database" / "repository.py"] + sorted(
        (ROOT / "database" / "repositories").glob("scope_*.py"))
    found_scope = False
    for path in scope_files:
        relative = str(path.relative_to(ROOT)).replace(os.sep, "/")
        tree = ast.parse(_read(path))
        for scope in _user_scope_classes(tree):
            found_scope = True
            for node in ast.walk(scope):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "execute" and node.args):
                    argument = node.args[0]
                    if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
                        problems.append(f"{relative}:{node.lineno}: SQL должен быть литералом")
                    elif "user_id" not in argument.value:
                        problems.append(f"{relative}:{node.lineno}: в SQL нет фильтра user_id")
    if not found_scope:
        problems.append("database/: не найдены классы UserScope/Scope*Mixin")

    if problems:
        raise CheckFailed("Нарушения архитектуры:\n  " + "\n  ".join(sorted(set(problems))))
    print("architecture: OK")


def check_secrets() -> None:
    problems: list[str] = []
    for path in _tracked_files():
        relative = str(path.relative_to(ROOT)).replace(os.sep, "/")
        for pattern in SENSITIVE_PATH_PATTERNS:
            if pattern.search(relative):
                problems.append(f"в Git отслеживается потенциально секретный файл: {relative}")
                break
        text = _read(path)
        if not text:
            continue
        for name, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                problems.append(f"{relative}: похоже на {name}; секреты в репозитории запрещены")
    if problems:
        raise CheckFailed("Проверка секретов не пройдена:\n  " + "\n  ".join(sorted(set(problems))))
    print("secrets: OK")


def check_js() -> None:
    files = sorted((ROOT / "bot" / "miniapp" / "static").rglob("*.js"))
    if not files:
        raise CheckFailed("Не найдено ни одного JS-файла Mini App")
    node = os.environ.get("NODE_BINARY", "node")
    failed: list[str] = []
    for path in files:
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        if result.returncode != 0:
            failed.append(f"{path.relative_to(ROOT)}: {result.stderr.strip() or result.stdout.strip()}")
    if failed:
        raise CheckFailed("node --check не пройден:\n  " + "\n  ".join(failed))
    print(f"js: OK ({len(files)} файлов)")


def check_migrations() -> None:
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    from database import engine as engine_module
    from database.engine import Database, MIGRATIONS_DIR

    versions = sorted(path.stem for path in MIGRATIONS_DIR.glob("*.sql"))
    if not versions:
        raise CheckFailed("Не найдены SQL-миграции")

    with tempfile.TemporaryDirectory() as directory:
        db = Database(Path(directory) / "fresh.db")
        applied = db.migrate()
        if applied != versions:
            raise CheckFailed(f"На пустой БД применились не все миграции: {applied}")
        if db.migrate():
            raise CheckFailed("Повторный migrate() применил миграции заново")
        for statement in ("PRAGMA integrity_check",):
            with db.tx(write=False) as conn:
                result = conn.execute(statement).fetchone()[0]
            if result != "ok":
                raise CheckFailed(f"{statement}: {result}")
        with db.tx(write=False) as conn:
            broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise CheckFailed(f"PRAGMA foreign_key_check: {len(broken)} нарушений")
        # retired-таблица не должна возвращаться (миграция 043).
        with db.tx(write=False) as conn:
            retired = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_star_payments'"
            ).fetchone()
        if retired:
            raise CheckFailed("Таблица telegram_star_payments должна быть удалена миграцией 043")

        # Пошаговая проверка «старая база → обновление»: каждая миграция применяется
        # поверх состояния, созданного всеми предыдущими.
        original_dir = engine_module.MIGRATIONS_DIR
        try:
            for step in range(1, len(versions) + 1):
                staged = Path(directory) / f"stage-{step}"
                staged.mkdir()
                for version in versions[:step]:
                    (staged / f"{version}.sql").write_text(
                        (MIGRATIONS_DIR / f"{version}.sql").read_text(encoding="utf-8"), encoding="utf-8")
                engine_module.MIGRATIONS_DIR = staged
                staged_db = Database(Path(directory) / f"stage-{step}.db")
                staged_applied = staged_db.migrate()
                if staged_applied != versions[:step]:
                    raise CheckFailed(f"Шаг {step}: применились {staged_applied}")
                with staged_db.tx(write=False) as conn:
                    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise CheckFailed(f"Шаг {step}: integrity_check не ok")
                    if conn.execute("PRAGMA foreign_key_check").fetchall():
                        raise CheckFailed(f"Шаг {step}: нарушения внешних ключей")
        finally:
            engine_module.MIGRATIONS_DIR = original_dir

        # Резервная копия должна открываться и быть целостной (проверка на копии, не на рабочей БД).
        from core.backup import make_backup

        backup_file = make_backup(Database(Path(directory) / "fresh.db"), Path(directory) / "backup", keep=3)
        restored = Database(backup_file)
        with restored.tx(write=False) as conn:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise CheckFailed("Резервная копия не прошла integrity_check")
            restored_versions = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
        if restored_versions != set(versions):
            raise CheckFailed("В резервной копии не совпадает список миграций")

    print(f"migrations: OK ({len(versions)} миграций, пошаговое применение и backup/restore)")


CHECKS = {
    "syntax": check_syntax,
    "imports": check_imports,
    "architecture": check_architecture,
    "secrets": check_secrets,
    "js": check_js,
    "migrations": check_migrations,
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(__doc__)
        return 2
    selected = list(CHECKS) if args == ["all"] else args
    unknown = [name for name in selected if name not in CHECKS]
    if unknown:
        print(f"Неизвестные проверки: {', '.join(unknown)}", file=sys.stderr)
        return 2
    failures: list[str] = []
    for name in selected:
        try:
            CHECKS[name]()
        except CheckFailed as error:
            failures.append(f"[{name}] {error}")
            print(f"{name}: FAIL", file=sys.stderr)
    if failures:
        print("\n" + "\n\n".join(failures), file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", "checks": selected}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
