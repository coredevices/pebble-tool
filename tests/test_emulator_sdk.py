import bz2
import os

import pytest

from pebble_tool.sdk import emulator


@pytest.fixture
def sdks(tmp_path, monkeypatch):
    """Two installed SDKs, 1.0 the active one, each with its own QEMU and flash image."""
    for version in ('1.0', '2.0'):
        qemu = tmp_path / version / 'toolchain' / 'bin' / 'qemu-pebble'
        qemu.parent.mkdir(parents=True)
        qemu.write_text('')
        qemu.chmod(0o755)
        flash = tmp_path / version / 'sdk-core' / 'pebble' / 'emery' / 'qemu' / 'qemu_spi_flash.bin.bz2'
        flash.parent.mkdir(parents=True)
        flash.write_bytes(bz2.compress(version.encode()))
    (tmp_path / 'current').symlink_to(tmp_path / '1.0')
    monkeypatch.setattr(emulator.sdk_manager, 'sdk_dir', str(tmp_path))
    monkeypatch.setenv('PATH', str(tmp_path / '1.0' / 'toolchain' / 'bin'))
    monkeypatch.delenv('PEBBLE_QEMU_PATH', raising=False)
    monkeypatch.delenv('PEBBLE_EXTRA_PATH', raising=False)
    return tmp_path


def test_qemu_is_of_the_sdk_asked_for(sdks):
    assert emulator.find_qemu('2.0') == str(sdks / '2.0' / 'toolchain' / 'bin' / 'qemu-pebble')


def test_qemu_from_the_environment_wins(sdks, monkeypatch):
    extra = sdks / '1.0' / 'toolchain' / 'bin'
    monkeypatch.setenv('PEBBLE_EXTRA_PATH', str(extra))
    assert emulator.find_qemu('2.0') == str(extra / 'qemu-pebble')
    monkeypatch.setenv('PEBBLE_QEMU_PATH', '/my/qemu')
    assert emulator.find_qemu('2.0') == '/my/qemu'


def test_flash_image_is_of_the_sdk_asked_for(sdks):
    transport = emulator.ManagedEmulatorTransport.__new__(emulator.ManagedEmulatorTransport)
    transport.platform, transport.version = 'emery', '2.0'
    path = os.path.join(str(sdks), 'out', 'flash.bin')
    transport._copy_spi_image(path)
    with open(path, 'rb') as f:
        assert f.read() == b'2.0'


def test_flash_image_of_a_firmware_checkout_is_used_in_place(sdks):
    transport = emulator.ManagedEmulatorTransport.__new__(emulator.ManagedEmulatorTransport)
    transport.platform, transport.version = 'emery', 'tintin'
    core = sdks / 'tintin' / 'sdk-core'
    core.mkdir(parents=True)
    assert transport._get_spi_path() == str(core / 'pebble' / 'emery' / 'qemu' / 'qemu_spi_flash.bin')
