import os
import subprocess
from pathlib import Path

import pytest

import routes.cmd as cmd_module
from tokens import create_token

APP_DIR = Path(__file__).resolve().parent.parent

PS_OUTPUT = ('UID  PID  PPID  C  STIME  TTY  TIME  CMD\n'
            'root    1     0  0  10:00  ?    0:00  init\n')


@pytest.fixture
def fake_subprocess(monkeypatch):
    """Replace subprocess.run with a recorder returning captured ps output."""
    calls = []

    def _run(args, **kwargs):
        calls.append({'args': args, 'kwargs': kwargs})
        return subprocess.CompletedProcess(args=args, returncode=0,
                                          stdout=PS_OUTPUT)

    monkeypatch.setattr(subprocess, 'run', _run)
    monkeypatch.setattr(cmd_module, 'CMD_KEY', 'test-key')
    return calls


def test_cmd_route_returns_200_and_writes_nothing_to_cwd(
        client, monkeypatch, tmp_path, fake_subprocess):
    workdir = tmp_path / 'workdir'
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    token = create_token('echo hello')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert list(workdir.iterdir()) == []


def test_cmd_route_does_not_create_a_log_file_in_the_app_directory(
        client, fake_subprocess):
    before = set(os.listdir(APP_DIR))

    token = create_token('echo hello')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert set(os.listdir(APP_DIR)) == before
    assert not (APP_DIR / 'cmd.log').exists()


def test_cmd_route_uses_ps_ef_capture_output_without_shell(
        client, fake_subprocess):
    token = create_token('true')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert len(fake_subprocess) == 1
    call = fake_subprocess[0]
    assert call['args'] == ['ps', '-ef']
    assert call['kwargs'].get('shell') is not True
    assert call['kwargs'].get('capture_output') is True
    assert call['kwargs'].get('text') is True


def test_cmd_route_returns_the_captured_process_list(client, fake_subprocess):
    token = create_token('true')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'UID  PID' in body
    assert 'init' in body


def test_cmd_route_propagates_subprocess_failures(client, monkeypatch):
    monkeypatch.setattr(cmd_module, 'CMD_KEY', 'test-key')

    def _boom(args, **kwargs):
        raise OSError('ps failed')

    monkeypatch.setattr(subprocess, 'run', _boom)

    token = create_token('true')
    with pytest.raises(OSError):
        client.get('/cmd?t=' + token)


def test_cmd_without_token_returns_400(client, monkeypatch):
    monkeypatch.setattr(cmd_module, 'CMD_KEY', 'test-key')
    response = client.get('/cmd')
    assert response.status_code == 400
    assert '链接无效或已过期' in response.get_data(as_text=True)


def test_cmd_with_invalid_token_returns_400(client, monkeypatch):
    monkeypatch.setattr(cmd_module, 'CMD_KEY', 'test-key')
    response = client.get('/cmd?t=bad')
    assert response.status_code == 400
    assert '链接无效或已过期' in response.get_data(as_text=True)
