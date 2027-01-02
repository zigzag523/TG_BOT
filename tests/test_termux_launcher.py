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
print("Unauthorized: " + sys.argv[-1], file=sys.stderr, flush=True)
Path("exit-connector").unlink()
Path("recovered").touch()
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
    # The shell and launcher run unchanged. Stub HTTP before any DNS/socket call.
    (tmp_path / "sitecustomize.py").write_text("""
import http.client
import io
from pathlib import Path
class FakeConnection:
    def __init__(self, host, port, timeout):
        self.host = host
    def request(self, method, path, headers):
        assert method == "GET" and path == "/healthz"
        assert self.host in {"127.0.0.1", "mini.example.invalid"}
    def getresponse(self):
        data = b'{"service":"playerok-assistant-miniapp","status":"ok"}'
        public = self.host == "mini.example.invalid"
        ready = Path("recovered").exists()
        response = io.BytesIO(data if not public or ready else b'{"status":"ok"}')
        response.status = 200
        return response
    def close(self):
        pass
http.client.HTTPConnection = http.client.HTTPSConnection = FakeConnection
""")
    env["PYTHONPATH"] = str(tmp_path)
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
    log = project / "supervisor.log"

    def wait_for_status(status):
        deadline = time.monotonic() + 8
        while status not in log.read_text():
            assert time.monotonic() < deadline, "Missing Mini App readiness status"
            time.sleep(.05)

    with log.open("w") as errors, subprocess.Popen(
        command, cwd=project, env=env, stdout=subprocess.PIPE, stderr=errors, text=True, start_new_session=True,
    ) as run:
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
                wait_for_status("локально: готов, публичный домен: недоступен")
                (project / "exit-connector").touch()
                deadline = time.monotonic() + 8
                while True:
                    new_pid, new_args, inline = json.loads((project / "connector.json").read_text())
                    if new_pid != pid:
                        break
                    assert time.monotonic() < deadline and run.poll() is None
                    time.sleep(.05)
                assert new_args == args and inline is None
                wait_for_status("локально: готов, публичный домен: готов")
                assert int((project / "bot.pid").read_text()) == bot_pid
                os.kill(bot_pid, 0)
                assert token.read_text() == TOKEN
                run.send_signal(signal.SIGTERM)
                expected = 128 + signal.SIGTERM
            else:
                if stop == signal.SIGINT:
                    os.killpg(run.pid, signal.SIGINT)
                else:
                    run.send_signal(stop)
                expected = 128 + stop
            stdout, _ = run.communicate(timeout=12)
            stderr = log.read_text()
            assert run.returncode == expected, stderr
            assert "8091" in stdout
            assert json.loads(stdout.splitlines()[-1])[1] == "false"
            assert TOKEN not in stdout + stderr
            if stop == "connector-exit":
                assert "код 17" in stderr and "Проверьте токен" in stderr
                assert "Повтор через 2 с" in stderr and str(token) not in stderr
                assert "локально: готов, публичный домен: недоступен" in stderr
                assert "локально: готов, публичный домен: готов" in stderr
                with pytest.raises(ProcessLookupError):
                    os.kill(new_pid, 0)
            for child_pid in (bot_pid, pid):
                with pytest.raises(ProcessLookupError):
                    os.kill(child_pid, 0)
        finally:
            if run.poll() is None:
                run.terminate()
                run.wait(timeout=12)


@pytest.mark.parametrize("missing", [True, False])
def test_named_start_failure_backoff_and_signal(launcher, monkeypatch, capsys, missing):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from tools import termux_launcher as supervisor

    project, token, env = launcher
    configure_named(project, token)
    monkeypatch.chdir(project)
    now = 0
    attempts = []
    handlers = {}
    bot = Mock()
    bot.poll.return_value = None

    def which(name):
        assert name == "cloudflared"
        attempts.append(now)
        return None if missing else "/fake/cloudflared"

    def spawn(command, **kwargs):
        if command == supervisor.BOT_COMMAND:
            assert kwargs["env"][supervisor.QUICK_TUNNEL] == "false"
            return bot
        raise PermissionError(13, TOKEN)

    def tick(_):
        nonlocal now
        now += 1
        assert now < 200
        if len(attempts) == 8:
            handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(supervisor, "time", SimpleNamespace(monotonic=lambda: now, sleep=tick))
    monkeypatch.setattr(supervisor.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(supervisor.shutil, "which", which)
    popen = Mock(side_effect=spawn)
    monkeypatch.setattr(supervisor.subprocess, "Popen", popen)
    with patch.dict(os.environ, env, clear=True):
        assert supervisor.main() == 128 + signal.SIGTERM
    assert attempts == [0, 2, 6, 14, 30, 62, 122, 182]
    assert sum(call.args[0] == supervisor.BOT_COMMAND for call in popen.call_args_list) == 1
    bot.terminate.assert_called_once()
    output = capsys.readouterr()
    assert ("Не найден cloudflared" if missing else "errno=13") in output.err
    assert TOKEN not in output.err + output.out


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
