import json

import pytest

from pebble_tool.exceptions import MissingEmulatorError
from pebble_tool.sdk.emulator import ManagedEmulatorTransport

AUDIO = ['-audio', 'driver=none,id=audio0']


def _write(tmp_path, content):
    (tmp_path / 'qemu.json').write_text(content)


def test_no_description_for_older_sdks(tmp_path):
    assert ManagedEmulatorTransport._read_machine(str(tmp_path)) is None


def test_reads_the_description(tmp_path):
    machine = {'machine': 'pebble', 'cpu': 'cortex-m4', 'memory': 262144, 'audio': True}
    _write(tmp_path, json.dumps(machine))
    assert ManagedEmulatorTransport._read_machine(str(tmp_path)) == machine


@pytest.mark.parametrize('content', ['{', '[]', '{"cpu": "cortex-m4"}'])
def test_refuses_a_bad_description(tmp_path, content):
    _write(tmp_path, content)
    with pytest.raises(MissingEmulatorError):
        ManagedEmulatorTransport._read_machine(str(tmp_path))


def test_machine_args():
    machine = {'machine': 'pebble,psram-size=0x1000000', 'cpu': 'cortex-m33', 'memory': 524288, 'audio': True}
    assert ManagedEmulatorTransport._machine_args(machine, 'spi.bin', AUDIO, False) == [
        '-machine', 'pebble,psram-size=0x1000000',
        '-cpu', 'cortex-m33',
        '-m', '524288B',
        '-drive', 'if=mtd,format=raw,file=spi.bin',
    ] + AUDIO


def test_machine_args_leave_the_defaults():
    machine = {'machine': 'pebble', 'cpu': None, 'memory': None, 'audio': False}
    assert ManagedEmulatorTransport._machine_args(machine, 'spi.bin', AUDIO, True) == [
        '-machine', 'pebble',
        '-drive', 'if=mtd,format=raw,file=spi.bin',
        '-global', 'pebble-display.sunlight=true',
    ]
