"""CLI and QMP regression tests for Emery touchscreen input."""

import argparse
import itertools
import json
import os
import socket
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pebble_tool.commands import base, emucontrol
from pebble_tool.exceptions import ToolError
from pebble_tool.sdk import emulator
from pebble_tool.util import touch


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.delenv('PEBBLE_EMULATOR', raising=False)
    monkeypatch.setattr(base, 'get_pebble_platforms', lambda: ['emery', 'flint'])
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers()
    for command in (emucontrol.EmuTouchCommand, emucontrol.EmuSwipeCommand, emucontrol.EmuTapCommand):
        command.add_parser(commands)
    monkeypatch.setattr(base, 'post_event', MagicMock())

    def run(line):
        args = parser.parse_args(line.split())
        args.func(args)

    return run


@pytest.fixture
def managed(monkeypatch, tmp_path):
    if os.name != 'posix' or not hasattr(socket, 'AF_UNIX'):
        pytest.skip("Unix socket host required")
    # Keep test socket paths short even under long pytest temp directories.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(emulator, 'get_persist_dir', lambda: '.')
    path = emulator._emery_socket('4.44', create=True)
    assert (tmp_path / 'qmp').stat().st_mode & 0o777 == 0o700
    state = {'emery': {'4.44': {'version': '4.44', 'pypkjs': {'pid': 102},
                                'qemu': {'pid': 101, 'vnc': True, 'sunlight': True, 'qmp_socket': path}}}}
    monkeypatch.setattr(emulator, 'get_all_emulator_info', lambda: state)
    monkeypatch.setattr(emulator.ManagedEmulatorTransport, '_is_pid_running', staticmethod(lambda pid: pid > 0))
    monkeypatch.setattr(emulator.ManagedEmulatorTransport, '__init__',
                        lambda *a, **kw: pytest.fail('unexpected managed transport'))
    return state


@pytest.fixture
def monitor(monkeypatch, managed):
    connection = MagicMock()
    monkeypatch.setattr(touch.socket, 'socket', connection)
    monkeypatch.setattr(touch.time, 'sleep', lambda seconds: None)
    stream = connection.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value
    replies = [
        {'QMP': {}}, {'return': {}}, {'event': 'RESUME'},
        {'return': [{'name': 'Pebble Touch', 'absolute': True, 'current': True}]},
    ]
    stream.readline.side_effect = lambda limit: json.dumps(replies.pop(0) if replies else {'return': {}}).encode()
    sent = []
    stream.write.side_effect = lambda data: sent.append(json.loads(data))
    return connection, replies, sent


def pixels(events):
    assert [e['data']['axis'] for e in events] == ['x', 'y']
    assert all(e['type'] == 'abs' for e in events)
    return tuple(e['data']['value'] * size // 32767 for e, size in zip(events, (200, 228)))


DOWN = {'type': 'btn', 'data': {'button': 'left', 'down': True}}
UP = {'type': 'btn', 'data': {'button': 'left', 'down': False}}


def test_touch(cli, monitor, managed):
    original = deepcopy(managed)
    connect, _, sent = monitor
    cli('emu-touch --emulator emery 199 227')
    assert managed == original
    connect.assert_called_once_with(socket.AF_UNIX, socket.SOCK_STREAM)
    sock = connect.return_value.__enter__.return_value
    sock.connect.assert_called_once_with(original['emery']['4.44']['qemu']['qmp_socket'])
    assert [r['execute'] for r in sent] == ['qmp_capabilities', 'query-mice', 'input-send-event', 'input-send-event']
    press = sent[2]['arguments']['events']
    assert pixels(press[:-1]) == (199, 227)
    assert press[-1] == DOWN
    assert sent[3]['arguments']['events'] == [UP]


def test_swipe(cli, monitor, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(touch.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(touch.time, 'sleep', lambda delay: now.__setitem__(0, now[0] + delay))
    _, _, sent = monitor
    cli('emu-swipe --emulator emery 198 0 0 226 --duration 32')
    press, middle, end, release = [r['arguments']['events'] for r in sent[2:]]
    assert pixels(press[:-1]) == (198, 0)
    assert press[-1] == DOWN
    assert pixels(middle) == (99, 113)
    assert pixels(end) == (0, 226)
    assert release == [UP]
    assert now[0] == pytest.approx(0.032)


@pytest.mark.parametrize('line', [
    'emu-touch -1 0', 'emu-touch 200 0', 'emu-touch 1 -1', 'emu-touch 0 228',
    'emu-swipe 0 0 200 1', 'emu-swipe 0 228 0 0', 'emu-swipe 2 3 2 3',
    'emu-touch 1 1 --duration 0', 'emu-swipe 0 0 1 1 --duration 10001',
])
def test_invalid_before_connection(cli, line, monkeypatch):
    monkeypatch.setattr(emulator, 'get_all_emulator_info', lambda: pytest.fail('unexpected lookup'))
    with pytest.raises(ToolError):
        cli(line + " --emulator emery")


def test_no_touch_device(cli, monitor):
    _, replies, sent = monitor
    replies[-1] = {'return': []}
    with pytest.raises(ToolError, match='Pebble Touch'):
        cli('emu-touch --emulator emery 0 0')
    assert len(sent) == 2


@pytest.mark.parametrize('press_acknowledged', [True, False])
def test_release_on_input_error(cli, monitor, press_acknowledged):
    connection, replies, _ = monitor
    if press_acknowledged:
        replies.append({'return': {}})
    replies.append({'error': {'desc': 'VM not running'}})
    with pytest.raises(ToolError, match='VM not running'):
        cli('emu-swipe --emulator emery 0 0 10 20')
    release = connection.return_value.__enter__.return_value.sendall.call_args[0][0]
    assert json.loads(release)['arguments']['events'] == [UP]


def test_accelerometer_tap_unchanged(cli, monkeypatch):
    monkeypatch.setattr(base.PebbleCommand, '__call__',
                        lambda self, args: setattr(self, 'pebble', SimpleNamespace(transport=object())))
    send = MagicMock()
    monkeypatch.setattr(emucontrol, 'send_data_to_qemu', send)
    cli('emu-tap --direction z-')
    packet = send.call_args.args[1]
    assert isinstance(packet, emucontrol.QemuTap)
    assert packet.axis == emucontrol.QemuTap.Axis.Z
    assert packet.direction == -1


@pytest.mark.parametrize('flags', ['', '--emulator flint'])
def test_explicit_emery_required(cli, flags, monkeypatch):
    monkeypatch.setenv('PEBBLE_EMULATOR', 'emery')
    with pytest.raises(SystemExit) as error:
        cli('emu-touch 1 2 ' + flags)
    assert error.value.code == 2


def test_stale_or_legacy_monitor(cli, managed, monitor):
    qemu = managed['emery']['4.44']['qemu']
    del qemu['qmp_socket']
    qemu['qmp'] = 4567
    with pytest.raises(ToolError, match='private QMP'):
        cli('emu-touch --emulator emery 0 0')
    qemu['pid'] = 0
    with pytest.raises(ToolError, match='running'):
        cli('emu-touch --emulator emery 0 0')
    monitor[0].assert_not_called()


def test_reject_public_monitor_directory(cli, managed, monitor, tmp_path):
    (tmp_path / 'qmp').chmod(0o755)
    with pytest.raises(ToolError, match='private QMP'):
        cli('emu-touch --emulator emery 0 0')
    monitor[0].assert_not_called()


def test_select_sdk(cli, managed, monitor):
    managed['emery']['4.45'] = {'version': '4.45', 'qemu': {'pid': 103}}
    with pytest.raises(ToolError, match='--sdk'):
        cli('emu-touch --emulator emery 0 0')
    cli('emu-touch --emulator emery --sdk 4.44 0 0')
    monitor[0].assert_called_once()


@pytest.mark.parametrize('platform,major,options', [
    ('emery', 7, 'server=on,wait=off'), ('emery', 6, 'server,nowait'), ('flint', 7, None),
])
def test_managed_qmp_launch(monkeypatch, tmp_path, platform, major, options):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(emulator, 'get_persist_dir', lambda: '.')
    monkeypatch.setattr(emulator, 'get_emulator_info_path', lambda: 'state.json')
    monkeypatch.setattr(emulator, 'get_qemu_version', lambda: major)
    monkeypatch.setattr(emulator, 'pypkjs_takes_console', lambda: True)
    monkeypatch.setattr(emulator.sdk_manager, 'path_for_sdk', lambda version: '.')
    monkeypatch.setattr(emulator.sdk_manager, 'root_path_for_sdk', lambda version: '.')
    flash = tmp_path / 'pebble' / platform / 'qemu' / 'qemu_micro_flash.bin'
    flash.parent.mkdir(parents=True)
    flash.touch()
    cls = emulator.ManagedEmulatorTransport
    ports = itertools.count(4000)
    monkeypatch.setattr(cls, '_choose_port', lambda self: next(ports))
    monkeypatch.setattr(cls, '_get_spi_path', lambda self: str(flash))
    monkeypatch.setattr(cls, '_wait_for_qemu', lambda self: None)
    monkeypatch.setattr(emulator.time, 'sleep', lambda seconds: None)
    launch = MagicMock()
    launch.return_value.poll.return_value = None
    launch.return_value.pid = 101
    monkeypatch.setattr(emulator.subprocess, 'Popen', launch)
    transport = cls(platform, '4.44')
    transport._spawn_qemu()
    transport.pypkjs_pid = 102
    transport._save_state()
    command = launch.call_args.args[0]
    saved = emulator.get_emulator_info(platform, '4.44')['qemu']
    if options and os.name == 'posix' and hasattr(socket, 'AF_UNIX'):
        path = saved['qmp_socket']
        assert command.count('-qmp') == 1
        assert command[command.index('-qmp') + 1] == f'unix:{path},{options}'
        monkeypatch.setattr(cls, '_is_pid_running', staticmethod(lambda pid: True))
        assert cls(platform, '4.44').qmp_socket == path
    else:
        assert '-qmp' not in command
        assert 'qmp_socket' not in saved
