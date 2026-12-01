import os
import tempfile
from pathlib import Path

import pytest

from tokens import create_token

APP_DIR = Path(__file__).resolve().parent.parent


def _redirect_target(command):
    """Return the redirection target of a shell command, or None."""
    if '>' not in command:
        return None
    return command.split('>', 1)[1].strip()


@pytest.fixture
def fake_system(monkeypatch):
    """Replace os.system with a recorder that emulates the shell redirect.

    No command is ever executed.  A redirection to a relative path is treated
    as a failure, which is what a read-only filesystem does to the old
    ``ps -ef > cmd.log`` implementation.
    """
    calls = []

    def _system(command):
        calls.append(command)
        target = _redirect_target(command)
        if target is not None:
            if not os.path.isabs(target):
                return 1
            with open(target, 'w') as handle:
                handle.write('UID  PID  PPID  C  STIME  TTY  TIME  CMD\n'
                             'root    1     0  0  10:00  ?    0:00  init\n')
        return 0

    monkeypatch.setattr(os, 'system', _system)
    return calls


def test_cmd_route_returns_200_and_writes_nothing_to_cwd(
        client, monkeypatch, tmp_path, fake_system):
    workdir = tmp_path / 'workdir'
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    token = create_token('echo hello')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert list(workdir.iterdir()) == []


def test_cmd_route_does_not_create_a_log_file_in_the_app_directory(
        client, fake_system):
    before = set(os.listdir(APP_DIR))

    token = create_token('echo hello')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert set(os.listdir(APP_DIR)) == before
    assert not (APP_DIR / 'cmd.log').exists()


def test_cmd_route_redirects_the_process_list_into_the_temp_dir(
        client, fake_system):
    token = create_token('true')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert 'init' in response.get_data(as_text=True)

    ps_command = next(c for c in fake_system if 'ps -ef' in c)
    target = _redirect_target(ps_command)
    assert os.path.isabs(target)
    assert os.path.dirname(target) == tempfile.gettempdir()


def test_cmd_route_removes_the_temp_file_after_the_request(client, fake_system):
    token = create_token('true')
    assert client.get('/cmd?t=' + token).status_code == 200

    target = _redirect_target(next(c for c in fake_system if 'ps -ef' in c))
    assert not os.path.exists(target)


def test_cmd_route_removes_the_temp_file_when_the_command_fails(
        client, monkeypatch):
    captured = {}

    def _boom(command):
        target = _redirect_target(command)
        if target is not None:
            captured['target'] = target
            raise OSError('ps failed')
        return 0

    monkeypatch.setattr(os, 'system', _boom)

    token = create_token('true')
    with pytest.raises(OSError):
        client.get('/cmd?t=' + token)

    assert os.path.isabs(captured['target'])
    assert not os.path.exists(captured['target'])


def test_cmd_without_token_returns_400(client):
    response = client.get('/cmd')
    assert response.status_code == 400
    assert '链接无效或已过期' in response.get_data(as_text=True)


def test_cmd_with_invalid_token_returns_400(client):
    response = client.get('/cmd?t=bad')
    assert response.status_code == 400
    assert '链接无效或已过期' in response.get_data(as_text=True)
