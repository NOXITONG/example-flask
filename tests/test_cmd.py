import os
import subprocess
import tempfile
from pathlib import Path

import pytest

import routes.cmd as cmd_module
from tokens import create_token

APP_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def fake_subprocess(monkeypatch):
    """Replace subprocess.run with a recorder that writes ps output to stdout."""
    calls = []

    def _run(args, **kwargs):
        calls.append({'args': args, 'kwargs': kwargs})
        stdout = kwargs.get('stdout')
        if stdout is not None:
            stdout.write('UID  PID  PPID  C  STIME  TTY  TIME  CMD\n'
                         'root    1     0  0  10:00  ?    0:00  init\n')
        return subprocess.CompletedProcess(args=args, returncode=0)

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


def test_cmd_route_uses_ps_ef_without_shell(client, fake_subprocess):
    token = create_token('true')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert len(fake_subprocess) == 1
    call = fake_subprocess[0]
    assert call['args'] == ['ps', '-ef']
    assert call['kwargs'].get('shell') is not True
    assert 'stdout' in call['kwargs']


def test_cmd_route_redirects_the_process_list_into_the_temp_dir(
        client, fake_subprocess):
    token = create_token('true')
    response = client.get('/cmd?t=' + token)

    assert response.status_code == 200
    assert 'init' in response.get_data(as_text=True)


def test_cmd_route_removes_the_temp_file_after_the_request(
        client, fake_subprocess, monkeypatch):
    # Track the temp file path by patching NamedTemporaryFile
    temp_paths = []
    real_ntf = tempfile.NamedTemporaryFile

    def tracking_ntf(*args, **kwargs):
        handle = real_ntf(*args, **kwargs)
        temp_paths.append(handle.name)
        return handle

    monkeypatch.setattr(cmd_module.tempfile, 'NamedTemporaryFile', tracking_ntf)
    monkeypatch.setattr(cmd_module, 'CMD_KEY', 'test-key')

    token = create_token('true')
    assert client.get('/cmd?t=' + token).status_code == 200

    for path in temp_paths:
        assert not os.path.exists(path)


def test_cmd_route_removes_the_temp_file_when_the_command_fails(
        client, monkeypatch):
    monkeypatch.setattr(cmd_module, 'CMD_KEY', 'test-key')
    temp_paths = []
    real_ntf = tempfile.NamedTemporaryFile

    def tracking_ntf(*args, **kwargs):
        handle = real_ntf(*args, **kwargs)
        temp_paths.append(handle.name)
        return handle

    monkeypatch.setattr(cmd_module.tempfile, 'NamedTemporaryFile', tracking_ntf)

    def _boom(args, **kwargs):
        raise OSError('ps failed')

    monkeypatch.setattr(subprocess, 'run', _boom)

    token = create_token('true')
    with pytest.raises(OSError):
        client.get('/cmd?t=' + token)

    for path in temp_paths:
        assert not os.path.exists(path)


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
