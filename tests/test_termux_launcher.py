"""Exercise the Termux shell entry point without contacting Telegram or Cloudflare."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fake-connector-secret-for-tests"
BOT = """\
import json
import os
import signal
import sys
import time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
Path("bot.pid.tmp").write_text(str(os.getpid()))
Path("bot.pid.tmp").rename("bot.pid")
print(json.dumps([sys.executable, os.getenv("PA_MINI_APP_CLOUDFLARE")]), flush=True)
if Path("wait-bot").exists():
    while True:
        time.sleep(.1)
sys.exit(7)
"""
CONNECTOR = """\
import json
import os
import signal
import sys
import time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
Path("connector.json.tmp").write_text(json.dumps([os.getpid(), sys.argv[1:], os.getenv("TUNNEL_TOKEN")]))
Path("connector.json.tmp").rename("connector.json")
print(Path(sys.argv[-1]).read_text(), file=sys.stderr, flush=True)
while not Path("exit-connector").exists():
    time.sleep(.1)
sys.exit(17)
"""


@pytest.fixture
def launcher(tmp_path):
    project = tmp_path / "project"
    for name in ("tools", "core", ".venv/bin"):
        (project / name).mkdir(parents=True, exist_ok=True)
    for name in ("start_termux.sh", "bootstrap_env.py", "config.py", "core/instance_lock.py",
                 "tools/__init__.py", "tools/termux_launcher.py"):
        shutil.copy(ROOT / name, project / name)
    # Копируем метаданные venv, чтобы подпроцесс видел установленные зависимости
    # (а не системный python без cryptography); это исправляет окружение теста.
    source_venv = Path(sys.executable).parent.parent
    if (source_venv / "pyvenv.cfg").is_file() and sys.prefix != sys.base_prefix:
        shutil.copy2(source_venv / "pyvenv.cfg", project / ".venv" / "pyvenv.cfg")
        version_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
        source_lib = source_venv / "lib" / version_dir
        if source_lib.is_dir():
            (project / ".venv" / "lib").mkdir(parents=True, exist_ok=True)
            (project / ".venv" / "lib" / version_dir).symlink_to(source_lib)
        (project / ".venv/bin/python").symlink_to(sys.executable)
    else:
        (project / ".venv/bin/python").symlink_to(sys.executable)
    (project / "main.py").write_text(BOT)
    token = tmp_path / "tunnel secret.key"
    token.write_text(TOKEN)
    token.chmod(0o600)
    binary = tmp_path / "cloudflared"
    binary.write_text(f"#!{sys.executable}\n" + CONNECTOR)
    binary.chmod(0o700)
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("PA_", "TUNNEL_"))}
    env.update(PATH=f"{tmp_path}:{os.environ['PATH']}", PREFIX=str(tmp_path), HOME=str(tmp_path))
    return project, token, env


def wait_for_file(path):
    deadline = time.monotonic() + 8
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} was not created"
        time.sleep(.02)
    return path


@pytest.mark.parametrize(("file_config", "override", "expected"), [
    ("", {}, "true"),
    ('PA_MINI_APP_CLOUDFLARE="false"\n', {}, None),
    ("PA_MINI_APP_CLOUDFLARE=false\n", {"PA_MINI_APP_CLOUDFLARE": "yes"}, "true"),
    ("PA_MINI_APP_URL=https://mini.example.invalid\nPA_MINI_APP_CLOUDFLARE=true\n", {}, "false"),
])
def test_launch_without_named_tunnel(launcher, file_config, override, expected):
    project, _, env = launcher
    (project / "custom.env").write_text(file_config + "SHELL_CODE=$(touch executed)\n")
    result = subprocess.run(
        ["bash", str(project / "start_termux.sh")], cwd=project.parent,
        env={**env, **override, "PA_ENV_FILE": "custom.env"}, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 7, result.stderr
    python_bin, quick_flag = json.loads(result.stdout.splitlines()[-1])
    assert python_bin == str(project / ".venv/bin/python")
    assert quick_flag == expected
    assert not (project / "executed").exists()
    assert not (project / "connector.json").exists()


def configure_named(project, token, *, url="https://mini.example.invalid", port=8091):
    (project / ".env").write_text(
        f'PA_MINI_APP_TUNNEL_TOKEN_FILE="{token}"\nPA_MINI_APP_URL={url}\n'
        f"PA_MINI_APP_HOST=127.0.0.1\nPA_MINI_APP_PORT={port}\nPA_MINI_APP_CLOUDFLARE=true\n"
    )


@pytest.mark.parametrize("problem", ["missing-url", "bad-url", "bad-port", "permissions", "inline-token"])
def test_invalid_named_config_starts_neither_process(launcher, problem):
    project, token, env = launcher
    configure_named(
        project, token,
        url={"missing-url": "", "bad-url": "http://mini.example.invalid"}.get(
            problem, "https://mini.example.invalid"),
        port=0 if problem == "bad-port" else 8091,
    )
    if problem == "permissions":
        token.chmod(0o644)
    if problem == "inline-token":
        env["TUNNEL_TOKEN"] = TOKEN
    result = subprocess.run(
        ["bash", "start_termux.sh"], cwd=project, env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1
    assert "Ошибка запуска" in result.stderr
    assert TOKEN not in result.stdout + result.stderr
    assert not (project / "bot.pid").exists()
    assert not (project / "connector.json").exists()


@pytest.mark.parametrize("stop", ["bot-exit", "connector-exit", signal.SIGINT, signal.SIGTERM])
def test_named_tunnel_supervision(launcher, stop):
    project, token, env = launcher
    configure_named(project, token)
    (project / "wait-bot").touch()
    command = ["bash", "start_termux.sh"]
    with subprocess.Popen(command, cwd=project, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True) as run:
        try:
            bot_pid = int(wait_for_file(project / "bot.pid").read_text())
            pid, args, inline_token = json.loads(wait_for_file(project / "connector.json").read_text())
            assert args == ["tunnel", "--config", os.devnull, "--no-autoupdate",
                            "run", "--token-file", str(token)]
            assert inline_token is None
            duplicate = subprocess.run(command, cwd=project, env=env, capture_output=True, text=True, timeout=10)
            assert duplicate.returncode == 1
            assert "уже запущен" in duplicate.stderr
            assert json.loads((project / "connector.json").read_text())[0] == pid

            if stop == "bot-exit":
                os.kill(bot_pid, signal.SIGTERM)
                expected = 0
            elif stop == "connector-exit":
                (project / "exit-connector").touch()
                expected = 1
            else:
                if stop == signal.SIGINT:
                    os.killpg(run.pid, signal.SIGINT)
                else:
                    run.send_signal(stop)
                expected = 128 + stop
            stdout, stderr = run.communicate(timeout=12)
            assert run.returncode == expected, stderr
            assert "8091" in stdout
            assert json.loads(stdout.splitlines()[-1])[1] == "false"
            assert TOKEN not in stdout + stderr
            if stop == "connector-exit":
                assert "код 17" in stderr
            for child_pid in (bot_pid, pid):
                with pytest.raises(ProcessLookupError):
                    os.kill(child_pid, 0)
        finally:
            if run.poll() is None:
                run.terminate()
                run.wait(timeout=12)


def test_launch_reaches_real_bot_entrypoint_offline(launcher):
    project, _, env = launcher
    (project / "main.py").unlink()
    (project / "main.py").symlink_to(ROOT / "main.py")
    (project / ".env").write_text(
        "OWNER_TELEGRAM_ID=0\nPA_MINI_APP_URL=https://mini.example.invalid\n"
        "LICENSE_PEPPER=offline-test-value\nPA_SECRET_ENCRYPTION_KEY=offline-test-value\n"
    )
    result = subprocess.run(
        ["bash", "start_termux.sh"], cwd=project, env=env, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1
    assert "Ошибка конфигурации (ValueError)" in result.stderr
    assert not (project / "connector.json").exists()
