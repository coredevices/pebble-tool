
__author__ = 'katharine'

from six import iteritems

import bz2
import errno
import hashlib
import json
import logging
import os
import os.path
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from importlib.metadata import PackageNotFoundError, version

from libpebble2.communication.transports.websocket import WebsocketTransport
from libpebble2.exceptions import ConnectionError
from packaging.version import parse as parse_version

from pebble_tool.account import get_default_account
from pebble_tool.exceptions import MissingEmulatorError, ToolError
from pebble_tool.util import get_persist_dir
from pebble_tool.util.analytics import post_event
from . import sdk_path, get_sdk_persist_dir, sdk_manager


def pypkjs_env(account):
    """pypkjs' environment: plugins' Pebble.oauth signs in through the appstore broker as the
    `pebble login` user."""
    env = dict(os.environ)
    if account.is_logged_in and getattr(account, 'credential_path', None):
        env['PYPKJS_FIREBASE_CREDENTIALS'] = account.credential_path
    if os.getenv('PEBBLE_APPSTORE_API_BASE'):
        env['PYPKJS_APPSTORE_API_BASE'] = os.environ['PEBBLE_APPSTORE_API_BASE']
    return env

def pypkjs_takes_console():
    try:
        return parse_version(version('pypkjs')) >= parse_version('3.1.0')
    except PackageNotFoundError:
        return False

logger = logging.getLogger("pebble_tool.sdk.emulator")
black_hole = open(os.devnull, 'w')

_qemu_version_cache = None

def get_qemu_version():
    """Detect the QEMU major version. Returns the major version as an int, or None if detection fails."""
    global _qemu_version_cache
    if _qemu_version_cache is not None:
        return _qemu_version_cache
    qemu_bin = os.environ.get('PEBBLE_QEMU_PATH', 'qemu-pebble')
    try:
        result = subprocess.check_output([qemu_bin, '--version'], stderr=subprocess.STDOUT, text=True)
        match = re.search(r'version (\d+)\.', result)
        if match:
            _qemu_version_cache = int(match.group(1))
            return _qemu_version_cache
    except (subprocess.CalledProcessError, OSError):
        pass
    return None

def _to_text(data):
    if data is None:
        return ''
    if isinstance(data, bytes):
        return data.decode('utf-8', 'replace')
    return str(data)

def get_emulator_info_path():
    return os.path.join(tempfile.gettempdir(), 'pb-emulator.json')


def get_all_emulator_info():
    try:
        with open(get_emulator_info_path()) as f:
            return json.load(f)
    except (OSError, IOError):
        return {}


def get_emulator_info(platform, version=None):
    info = get_all_emulator_info().get(platform, None)

    # If we have nothing for the platform, it's None
    if info is None:
        return None

    # If a specific version was requested, return that directly.
    if version is not None:
        return info.get(version, None)

    # If a version wasn't requested, look for one that's alive.
    # If exactly one is alive, return that.
    alive = []
    for sdk_version, sdk_info in iteritems(info):
        if ManagedEmulatorTransport.is_emulator_alive(platform, sdk_version):
            alive.append(sdk_version)
        else:
            # Clean up dead entries that are left hanging around.
            update_emulator_info(platform, sdk_version, None)
    if len(alive) > 1:
        raise ToolError("There are multiple {} emulators (versions {}) running. You must specify a version."
                        .format(platform, ', '.join(alive)))
    elif len(alive) == 0:
        return None
    else:
        return info[alive[0]]


def update_emulator_info(platform, version, new_content):
    try:
        with open(get_emulator_info_path()) as f:
            content = json.load(f)
    except (OSError, IOError):
        content = {}

    if new_content is None:
        del content.get(platform, {version: None})[version]
    else:
        content.setdefault(platform, {})[version] = new_content
    with open(get_emulator_info_path(), 'w') as f:
        json.dump(content, f, indent=4)


def _emery_socket(version, create=False):
    if os.name != 'posix' or not hasattr(socket, 'AF_UNIX'):
        return None
    directory = os.path.join(get_persist_dir(), 'qmp')
    # Keep the Unix socket name short and independent of SDK version syntax.
    name = hashlib.sha256(version.encode()).hexdigest()[:16]
    path = os.path.join(directory, name)
    if len(os.fsencode(path)) >= 104 or ',' in path:
        return None
    if create:
        os.makedirs(directory, mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700:
        return path
    return None


def running_emery_socket(version=None):
    if os.name != 'posix' or not hasattr(socket, 'AF_UNIX'):
        raise ToolError("Emery touch requires Unix domain sockets on a POSIX host.")
    running = [info for sdk, info in get_all_emulator_info().get('emery', {}).items()
               if (version is None or sdk == version)
               and info['qemu']['pid'] > 0
               and ManagedEmulatorTransport._is_pid_running(info['qemu']['pid'])]
    if not running:
        raise ToolError("No matching managed Emery emulator is running.")
    if len(running) > 1:
        raise ToolError("Multiple Emery emulators are running. Select one with --sdk.")
    info = running[0]
    path = info['qemu'].get('qmp_socket')
    try:
        if path and path == _emery_socket(info['version']):
            return path
    except OSError as exc:
        raise ToolError(f"Cannot access the private Emery monitor: {exc}") from exc
    raise ToolError("Running Emery has no private QMP monitor. Start it with this tool to enable touch.")


class ManagedEmulatorTransport(WebsocketTransport):
    qmp_socket = None

    def __init__(self, platform, version=None, vnc_enabled=False, sunlight_enabled=False):
        self.platform = platform
        self.version = version
        self.vnc_enabled = vnc_enabled
        self.sunlight_enabled = sunlight_enabled
        self.websockify_pid = None
        #: Whether connecting launched the emulator, rather than finding it running.
        self.spawned_qemu = False
        self._find_ports()
        super(ManagedEmulatorTransport, self).__init__('ws://localhost:{}/'.format(self.pypkjs_port))

    def connect(self):
        self._spawn_processes()
        for i in range(10):
            time.sleep(0.5)
            try:
                super(ManagedEmulatorTransport, self).connect()
            except ConnectionError:
                continue
            else:
                return
        super(ManagedEmulatorTransport, self).connect()

    def _find_ports(self):
        info = get_emulator_info(self.platform, self.version)
        qemu_running = False
        if info is not None:
            self.version = info['version']
            existing_vnc = info['qemu'].get('vnc', False)
            existing_sunlight = info['qemu'].get('sunlight', False)
            if (self._is_pid_running(info['qemu']['pid']) and existing_vnc == self.vnc_enabled and
                    existing_sunlight == self.sunlight_enabled):
                qemu_running = True
                self.qemu_port = info['qemu']['port']
                self.qemu_serial_port = info['qemu']['serial']
                self.qemu_pid = info['qemu']['pid']
                self.qemu_gdb_port = info['qemu'].get('gdb', None)
                self.qemu_monitor_port = info['qemu'].get('monitor', None)
                self.qmp_socket = info['qemu'].get('qmp_socket')
                # Old emulator metadata may not include a monitor port; force respawn in that case.
                if self.qemu_monitor_port is None:
                    logger.info("Killing existing QEMU because monitor port metadata is missing.")
                    os.kill(info['qemu']['pid'], signal.SIGKILL)
                    if self._is_pid_running(info['pypkjs']['pid']):
                        os.kill(info['pypkjs']['pid'], signal.SIGKILL)
                    qemu_running = False
                    self.qemu_pid = None
            else:
                # Kill existing QEMU if VNC or sunlight state doesn't match
                if (self._is_pid_running(info['qemu']['pid']) and
                        (existing_vnc != self.vnc_enabled or
                         existing_sunlight != self.sunlight_enabled)):
                    logger.info("Killing existing QEMU because VNC/sunlight state changed "
                                "(was vnc=%s sunlight=%s, now vnc=%s sunlight=%s)",
                                existing_vnc, existing_sunlight, self.vnc_enabled, self.sunlight_enabled)
                    os.kill(info['qemu']['pid'], signal.SIGKILL)
                    # Also kill pypkjs since it depends on QEMU
                    if self._is_pid_running(info['pypkjs']['pid']):
                        os.kill(info['pypkjs']['pid'], signal.SIGKILL)
                    # Kill websockify if it was running
                    if existing_vnc and 'websockify' in info and self._is_pid_running(info['websockify']['pid']):
                        os.kill(info['websockify']['pid'], signal.SIGKILL)
                self.qemu_pid = None

            if self._is_pid_running(info['pypkjs']['pid']):
                if qemu_running:
                    self.pypkjs_port = info['pypkjs']['port']
                    self.pypkjs_pid = info['pypkjs']['pid']
                else:
                    logger.info("pypkjs is alive, but qemu is not, so we're killing it.")
                    os.kill(info['pypkjs']['pid'], signal.SIGKILL)
                    self.pypkjs_pid = None
            else:
                self.pypkjs_pid = None
        else:
            self.qemu_pid = None
            self.pypkjs_pid = None

        if self.qemu_pid is None:
            # If VNC is enabled and we need to spawn QEMU, kill any other QEMU using VNC
            if self.vnc_enabled:
                all_info = get_all_emulator_info()
                for plat, versions in all_info.items():
                    for ver, ver_info in versions.items():
                        if ver_info.get('qemu', {}).get('vnc', False):
                            if self._is_pid_running(ver_info['qemu']['pid']):
                                logger.info("Killing existing QEMU with VNC (pid %d) from %s/%s to free VNC display :1", 
                                          ver_info['qemu']['pid'], plat, ver)
                                os.kill(ver_info['qemu']['pid'], signal.SIGKILL)
                                # Also kill associated pypkjs
                                if self._is_pid_running(ver_info['pypkjs']['pid']):
                                    os.kill(ver_info['pypkjs']['pid'], signal.SIGKILL)
                                # And websockify if it exists
                                if 'websockify' in ver_info and self._is_pid_running(ver_info['websockify']['pid']):
                                    os.kill(ver_info['websockify']['pid'], signal.SIGKILL)
            
            self.qemu_port = self._choose_port()
            self.qemu_serial_port = self._choose_port()
            self.qemu_gdb_port = self._choose_port()
            self.qemu_monitor_port = self._choose_port()

        if self.pypkjs_pid is None:
            self.pypkjs_port = self._choose_port()
        
        # Handle websockify for VNC mode
        if self.vnc_enabled:
            # Check if we have a websockify for our current platform/version
            if info is not None and 'websockify' in info and self._is_pid_running(info['websockify']['pid']) and qemu_running:
                # Check if websockify is responsive
                if self._is_websockify_responsive():
                    logger.info("Existing websockify (pid %d) is responsive, reusing it.", info['websockify']['pid'])
                    self.websockify_pid = info['websockify']['pid']
                else:
                    # Kill unresponsive websockify
                    logger.info("Existing websockify (pid %d) is unresponsive, killing it.", info['websockify']['pid'])
                    os.kill(info['websockify']['pid'], signal.SIGKILL)
                    self.websockify_pid = None
            else:
                self.websockify_pid = None

    def _spawn_processes(self):
        if self.version is None:
            sdk_path()  # Force an SDK to be installed.
            self.version = sdk_manager.get_current_sdk()
        if self.qemu_pid is None:
            logger.info("Spawning QEMU.")
            self._spawn_qemu()
            self.spawned_qemu = True
        else:
            logger.info("QEMU is already running.")

        if self.pypkjs_pid is None:
            logger.info("Spawning pypkjs.")
            self._spawn_pypkjs()
        else:
            logger.info("pypkjs is already running.")
        
        # Spawn websockify if VNC is enabled
        if self.vnc_enabled:
            if self.websockify_pid is None:
                print("Launching VNC...")
                logger.info("Spawning websockify for VNC access.")
                self._spawn_websockify()
                # Pause to avoid Connection Refused error in GitHub Codespaces
                time.sleep(1)
            else:
                logger.info("websockify is already running.")

        self._save_state()

    @staticmethod
    def _read_machine(qemu_dir):
        """The machine the SDK's qemu.json says to run the firmware on, or None
        for SDKs without one."""
        path = os.path.join(qemu_dir, 'qemu.json')
        if not os.path.exists(path):
            return None
        try:
            with open(path) as f:
                machine = json.load(f)
        except (OSError, ValueError) as e:
            raise MissingEmulatorError("Can't launch emulator: can't read {}: {}".format(path, e))
        if not isinstance(machine, dict) or not machine.get('machine'):
            raise MissingEmulatorError("Can't launch emulator: {} names no machine".format(path))
        return machine

    @staticmethod
    def _machine_args(machine, spi_flash, audio_args, sunlight):
        """QEMU arguments for the machine of an SDK's qemu.json."""
        args = ['-machine', machine['machine']]
        if machine.get('cpu'):
            args += ['-cpu', machine['cpu']]
        if machine.get('memory'):
            args += ['-m', '{}B'.format(machine['memory'])]
        args += ['-drive', 'if=mtd,format=raw,file={}'.format(spi_flash)]
        if machine.get('audio'):
            args += audio_args
        if sunlight:
            args += ['-global', 'pebble-display.sunlight=true']
        return args

    @staticmethod
    def _sunlight_device_globals(platform, use_new_boards):
        """QEMU -global args enabling sunlight mode for a platform's display."""
        if platform in ('basalt', 'chalk'):
            return ['-global', 'pebble-snowy-display.sunlight=true']
        elif platform in ('emery', 'gabbro'):
            if use_new_boards:
                return ['-global', 'pebble-display.sunlight=true']
            else:
                return ['-global', 'pebble-snowy-display.sunlight=true']
        elif platform == 'flint' and use_new_boards:
            return ['-global', 'pebble-display.sunlight=true']
        else:
            return []

    def _save_state(self):
        d = {
            'qemu': {
                'pid': self.qemu_pid,
                'port': self.qemu_port,
                'serial': self.qemu_serial_port,
                'gdb': self.qemu_gdb_port,
                'monitor': self.qemu_monitor_port,
                'vnc': self.vnc_enabled,
                'sunlight': self.sunlight_enabled,
            },
            'pypkjs': {
                'pid': self.pypkjs_pid,
                'port': self.pypkjs_port,
                'console': pypkjs_takes_console(),
            },
            'version': self.version,
        }
        if self.qmp_socket:
            d['qemu']['qmp_socket'] = self.qmp_socket
        # Add websockify info if VNC is enabled
        if self.vnc_enabled and self.websockify_pid:
            d['websockify'] = {
                'pid': self.websockify_pid,
            }
        update_emulator_info(self.platform, self.version, d)


    def _spawn_qemu(self):
        qemu_bin = os.environ.get('PEBBLE_QEMU_PATH', 'qemu-pebble')
        qemu_micro_flash = os.path.join(sdk_manager.path_for_sdk(self.version), 'pebble', self.platform, 'qemu',
                                        "qemu_micro_flash.bin")
        qemu_spi_flash = self._get_spi_path()

        for path in (qemu_micro_flash, qemu_spi_flash):
            if not os.path.exists(path):
                raise MissingEmulatorError("Can't launch emulator: missing required file at {}".format(path))

        qemu_major = get_qemu_version()
        logger.info("Detected QEMU major version: %s", qemu_major)

        new_qemu = qemu_major is not None and qemu_major >= 7

        if new_qemu:
            tcp_opts = "server=on,wait=off"
            fw_args = ["-kernel", qemu_micro_flash]
        else:
            tcp_opts = "server,nowait"
            fw_args = ["-pflash", qemu_micro_flash]

        command = [
            qemu_bin,
            "-rtc", "base=localtime",
            "-serial", "null",
            "-serial", "tcp::{},{}".format(self.qemu_port, tcp_opts),
            "-serial", "tcp::{},{}".format(self.qemu_serial_port, tcp_opts),
        ] + fw_args + [
            "-gdb", "tcp::{},{}".format(self.qemu_gdb_port, tcp_opts),
            "-monitor", "tcp::{},{}".format(self.qemu_monitor_port, tcp_opts),
        ]
        if self.platform == 'emery':
            try:
                self.qmp_socket = _emery_socket(self.version, create=True)
            except OSError as exc:
                logger.warning("Cannot set up Emery touch monitor: %s", exc)
                self.qmp_socket = None
            if self.qmp_socket:
                command.extend(["-qmp", f"unix:{self.qmp_socket},{tcp_opts}"])

        if self.vnc_enabled:
            command.extend(["-L", os.path.join(sdk_manager.root_path_for_sdk(self.version), 'toolchain', 'lib', 'pc-bios')])
            command.extend(["-vnc", ":1"])

        # qemu_emery / qemu_flint / qemu_gabbro board defs are only produced
        # by SDKs > 4.9.148. Older SDKs use the legacy machine names.
        # Unparseable versions (tintin, dev builds) default to the new boards.
        from packaging.version import parse as parse_version
        sdk_version = None
        version_base = self.version.split('-')[0] if self.version else ''
        if re.match(r'^\d+(\.\d+)*$', version_base):
            sdk_version = parse_version(version_base)
        use_new_boards = sdk_version is None or sdk_version > parse_version('4.9.148')

        if use_new_boards:
            emery_machine = 'pebble-emery'
            gabbro_machine = 'pebble-gabbro'
            flint_machine = 'pebble-flint'
            emery_cpu = 'cortex-m33'
            gabbro_cpu = 'cortex-m33'
        else:
            emery_machine = 'pebble-robert-bb' if sdk_version < parse_version('4.9') else 'pebble-snowy-emery-bb'
            gabbro_machine = 'pebble-spalding-gabbro-bb'
            flint_machine = 'pebble-silk-bb'
            emery_cpu = 'cortex-m4'
            gabbro_cpu = 'cortex-m4'

        if use_new_boards:
            if self.vnc_enabled:
                audio_driver = 'none'
            else:
                audio_driver = 'coreaudio' if platform.system() == 'Darwin' else 'sdl'
            audio_args = ['-audio', 'driver={},id=audio0'.format(audio_driver)]
        else:
            audio_args = []

        if new_qemu:
            spi_pflash = ['-drive', 'if=none,id=spi-flash,file={},format=raw'.format(qemu_spi_flash)]
        else:
            spi_pflash = ['-pflash', qemu_spi_flash]

        # New qemu-pebble boards expose flash as if=mtd; legacy machines keep
        # their original flash arg (spi_pflash for emery/gabbro, -mtdblock for flint).
        if use_new_boards:
            new_mtd_flash = ['-drive', 'if=mtd,format=raw,file={}'.format(qemu_spi_flash)]
            emery_flash = new_mtd_flash
            gabbro_flash = new_mtd_flash
            flint_flash = new_mtd_flash
        else:
            emery_flash = spi_pflash
            gabbro_flash = spi_pflash
            flint_flash = ['-mtdblock', qemu_spi_flash]

        platform_args = {
            'gabbro': [
                '-machine', gabbro_machine,
                '-cpu', gabbro_cpu,
            ] + gabbro_flash,
            'flint': [
                '-machine', flint_machine,
                '-cpu', 'cortex-m4',
            ] + flint_flash + audio_args,
            'emery': [
                '-machine', emery_machine,
                '-cpu', emery_cpu,
            ] + emery_flash + audio_args,
            'diorite': [
                '-machine', 'pebble-silk-bb',
                '-cpu', 'cortex-m4',
                '-mtdblock', qemu_spi_flash,
            ],
            'chalk': [
                '-machine', 'pebble-s4-bb',
                '-cpu', 'cortex-m4',
            ] + spi_pflash,
            'basalt': [
                '-machine', 'pebble-snowy-bb',
                '-cpu', 'cortex-m4',
            ] + spi_pflash,
            'aplite': [
                '-machine', 'pebble-bb2',
                '-cpu', 'cortex-m3',
                '-mtdblock', qemu_spi_flash,
            ]
        }

        machine = self._read_machine(os.path.dirname(qemu_micro_flash))
        if machine is not None:
            command.extend(self._machine_args(machine, qemu_spi_flash, audio_args, self.sunlight_enabled))
        else:
            command.extend(platform_args[self.platform])
            if self.sunlight_enabled:
                command.extend(self._sunlight_device_globals(self.platform, use_new_boards))

        if new_qemu and not self.vnc_enabled:
            display_type = 'sdl'
            command.extend(['-display', '{},show-cursor=on'.format(display_type)])

        # Prepare environment with bundled dylibs for macOS
        env = os.environ.copy()
        if platform.system() == 'Darwin':
            toolchain_lib_path = os.path.join(sdk_manager.root_path_for_sdk(self.version), 'toolchain', 'lib')
            # Use DYLD_LIBRARY_PATH (not DYLD_FALLBACK_LIBRARY_PATH) to ensure bundled libraries
            # take precedence over system libraries like Homebrew's glib
            existing_dyld_path = env.get('DYLD_LIBRARY_PATH', '')
            if existing_dyld_path:
                env['DYLD_LIBRARY_PATH'] = toolchain_lib_path + ':' + existing_dyld_path
            else:
                env['DYLD_LIBRARY_PATH'] = toolchain_lib_path
            logger.debug("Set DYLD_LIBRARY_PATH=%s", env['DYLD_LIBRARY_PATH'])

        logger.info("Qemu command: %s", subprocess.list2cmdline(command))
        # Detached into its own process group so a terminal Ctrl+C doesn't kill it.
        process = subprocess.Popen(command, stdout=self._get_output(), stderr=self._get_output(), env=env,
                                   start_new_session=True)
        time.sleep(0.2)
        if process.poll() is not None:
            try:
                subprocess.check_output(command, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace', env=env)
            except subprocess.CalledProcessError as e:
                out = getattr(e, 'stdout', None) or getattr(e, 'output', None)
                raise MissingEmulatorError("Couldn't launch emulator:\n{}".format(_to_text(out).strip()))
        self.qemu_pid = process.pid
        self._wait_for_qemu()

    def _wait_for_qemu(self):
        logger.info("Waiting for the firmware to boot.")
        for i in range(60):
            time.sleep(0.2)
            try:
                s = socket.create_connection(('localhost', self.qemu_serial_port))
            except socket.error:
                logger.debug("QEMU not ready yet.")
                pass
            else:
                break
        else:
            post_event("qemu_launched", success=False, reason="qemu_launch_timeout")
            raise ToolError("Emulator launch timed out.")
        received = b''
        while True:
            try:
                received += s.recv(256)
            except socket.error as e:
                # Ignore "Interrupted system call"
                if e.errno != errno.EINTR:
                    raise
            if b"<SDK Home>" in received or b"<Launcher>" in received or b"Ready for communication" in received:
                break
        s.close()
        post_event("qemu_launched", success=True)
        logger.info("Firmware booted.")

    def _copy_spi_image(self, path):
        sdk_qemu_spi_flash = os.path.join(sdk_path(), 'pebble', self.platform, 'qemu', 'qemu_spi_flash.bin.bz2')
        if not os.path.exists(sdk_qemu_spi_flash):
            raise MissingEmulatorError("Your SDK does not support the Pebble Emulator.")
        else:
            try:
                os.makedirs(os.path.dirname(path))
            except OSError as e:
                if e.errno != errno.EEXIST:
                    raise

            # Copy the compressed file.
            with bz2.BZ2File(sdk_qemu_spi_flash) as from_file:
                with open(path, 'wb') as to_file:
                    while True:
                        data = from_file.read(512)
                        if not data:
                            break
                        to_file.write(data)

    def _get_spi_path(self):
        platform = self.platform

        if sdk_manager.get_current_sdk() == 'tintin':
            sdk_qemu_spi_flash = os.path.join(sdk_manager.path_for_sdk(self.version), 'pebble', platform, 'qemu',
                                              'qemu_spi_flash.bin')
            return sdk_qemu_spi_flash

        path = os.path.join(get_sdk_persist_dir(platform, self.version), 'qemu_spi_flash.bin')
        if not os.path.exists(path):
            self._copy_spi_image(path)
        return path

    def _spawn_websockify(self):
        command = [
            sys.executable, "-m", "websockify",
            '--heartbeat=30',              # Send heartbeat every 30 seconds to keep connection alive
            '6080',                        # WebSocket port (fixed)
            'localhost:5901'               # VNC server (QEMU on display :1)
        ]
        
        logger.info("websockify command: %s", subprocess.list2cmdline(command))
        # Detached into its own process group so a terminal Ctrl+C doesn't kill it.
        process = subprocess.Popen(command, stdout=self._get_output(), stderr=self._get_output(),
                                   start_new_session=True)
        time.sleep(0.5)
        if process.poll() is not None:
            try:
                subprocess.check_output(command, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
            except subprocess.CalledProcessError as e:
                out = getattr(e, 'stdout', None) or getattr(e, 'output', None)
                raise MissingEmulatorError("Couldn't launch websockify:\n{}".format(_to_text(out).strip()))
        self.websockify_pid = process.pid
        logger.info("Websockify running on port 6080, proxying to VNC display :1")

    def _spawn_pypkjs(self):
        layout_file = os.path.join(sdk_manager.path_for_sdk(self.version), 'pebble', self.platform, 'qemu',
                                   "layouts.json")

        command = [
            sys.executable, "-m", "pypkjs",
            "--qemu", "localhost:{}".format(self.qemu_port),
            "--port", str(self.pypkjs_port),
            "--persist", get_sdk_persist_dir(self.platform, self.version),
            '--debug',
        ]
        if pypkjs_takes_console():
            command.extend(["--console", "localhost:{}".format(self.qemu_serial_port)])
        if os.path.exists(layout_file):
            command.extend(["--layout", layout_file])

        account = get_default_account()
        if account.is_logged_in:
            command.extend(['--oauth', account.bearer_token])
        if logger.getEffectiveLevel() <= logging.DEBUG:
            command.append('--debug')
        logger.info("pypkjs command: %s", subprocess.list2cmdline(command))
        # Detached into its own process group so a terminal Ctrl+C doesn't kill it.
        process = subprocess.Popen(command, stdout=self._get_output(), stderr=self._get_output(),
                                   start_new_session=True, env=pypkjs_env(account))
        time.sleep(0.5)
        if process.poll() is not None:
            try:
                subprocess.check_output(command, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
            except subprocess.CalledProcessError as e:
                out = getattr(e, 'stdout', None) or getattr(e, 'output', None)
                raise MissingEmulatorError("Couldn't launch pypkjs:\n{}".format(_to_text(out).strip()))
        self.pypkjs_pid = process.pid

    def _get_output(self):
        if logger.getEffectiveLevel() <= logging.DEBUG:
            return None
        else:
            return black_hole

    @classmethod
    def _choose_port(cls):
        sock = socket.socket()
        sock.bind(('', 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    @classmethod
    def _is_pid_running(cls, pid):
        # PBL-21228: This isn't going to work on Windows.
        try:
            os.kill(pid, 0)
        except OSError as e:
            if e.errno == 3:
                return False
            else:
                raise
        return True
    
    def _is_websockify_responsive(self):
        """Quick check if websockify is actually responding to HTTP"""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)

            if sock.connect_ex(('localhost', 6080)) != 0:
                sock.close()
                return False

            sock.send(b"GET / HTTP/1.0\r\n\r\n")
            
            # Just check for HTTP response header (first 12 bytes is enough)
            response = sock.recv(12)
            sock.close()
            
            # Any HTTP response means it's alive (broken websockify sends nothing)
            return b"HTTP" in response
        except:
            return False

    @classmethod
    def is_emulator_alive(cls, platform, version=None):
        info = get_emulator_info(platform, version or sdk_manager.get_current_sdk())
        if info is None:
            return False
        return cls._is_pid_running(info['pypkjs']['pid']) and cls._is_pid_running(info['qemu']['pid'])


class ExternalQemuTransport(WebsocketTransport):
    """Transport that connects to an external QEMU instance and spawns pypkjs."""

    def __init__(self, qemu_host, qemu_port, platform, version=None, console=None):
        self.qemu_host = qemu_host
        self.qemu_port = qemu_port
        self.console = console
        self.platform = platform
        self.version = version
        self.pypkjs_pid = None
        self._spawned_pypkjs = False

        # Check if a pypkjs is already running for this QEMU port
        existing = self.get_existing_pypkjs_info(qemu_host, qemu_port)
        if existing is not None:
            self.pypkjs_port = existing['pypkjs_port']
            self.pypkjs_pid = existing['pypkjs_pid']
            logger.info("Reusing existing pypkjs (pid %d) on port %d for QEMU %s:%d",
                        self.pypkjs_pid, self.pypkjs_port, qemu_host, qemu_port)
        else:
            self.pypkjs_port = self._choose_port()

        super(ExternalQemuTransport, self).__init__('ws://localhost:{}/'.format(self.pypkjs_port))

    @property
    def spawned_pypkjs(self):
        """Whether connecting launched pypkjs, rather than reusing one."""
        return self._spawned_pypkjs

    def connect(self):
        if self.pypkjs_pid is None or not self._is_pid_running(self.pypkjs_pid):
            self._spawn_pypkjs()
        for i in range(10):
            time.sleep(0.5)
            try:
                super(ExternalQemuTransport, self).connect()
            except (ConnectionError, OSError) as e:
                logger.debug("Connection attempt %d failed: %s", i + 1, e)
                continue
            else:
                return
        super(ExternalQemuTransport, self).connect()

    @staticmethod
    def _get_state_file_path(qemu_port):
        """Get the path to the state file for a given QEMU port."""
        return os.path.join(tempfile.gettempdir(), 'pb-qemu-pypkjs-{}.json'.format(qemu_port))

    @classmethod
    def get_existing_pypkjs_info(cls, qemu_host, qemu_port):
        """Check if a pypkjs is already running for the given QEMU port.

        Returns a dict with 'pypkjs_pid' and 'pypkjs_port' if a live pypkjs
        is found, or None if not.
        """
        state_file = cls._get_state_file_path(qemu_port)
        try:
            with open(state_file) as f:
                info = json.load(f)
        except (OSError, IOError, ValueError):
            return None

        pid = info.get('pypkjs_pid')
        port = info.get('pypkjs_port')
        if pid is None or port is None:
            return None

        if cls._is_pid_running(pid):
            return info
        else:
            # Stale state file -- clean it up
            logger.debug("Cleaning up stale pypkjs state file for QEMU port %d (pid %d not running)",
                         qemu_port, pid)
            try:
                os.remove(state_file)
            except OSError:
                pass
            return None

    def _write_state_file(self):
        """Write pypkjs connection info to a state file for other commands to discover."""
        state_file = self._get_state_file_path(self.qemu_port)
        info = {
            'pypkjs_pid': self.pypkjs_pid,
            'pypkjs_port': self.pypkjs_port,
            'qemu_host': self.qemu_host,
            'qemu_port': self.qemu_port,
        }
        # Write atomically via temp file + rename to avoid races
        tmp_fd, tmp_path = tempfile.mkstemp(dir=tempfile.gettempdir(), suffix='.tmp')
        try:
            with os.fdopen(tmp_fd, 'w') as f:
                json.dump(info, f, indent=4)
            os.replace(tmp_path, state_file)
            logger.debug("Wrote pypkjs state file: %s", state_file)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _remove_state_file(self):
        """Remove the state file for this QEMU port."""
        state_file = self._get_state_file_path(self.qemu_port)
        try:
            os.remove(state_file)
            logger.debug("Removed pypkjs state file: %s", state_file)
        except OSError:
            pass

    def _kill_existing_pypkjs(self):
        """Kill any existing pypkjs processes connected to the target QEMU."""
        # First clean up any state file
        self._remove_state_file()
        try:
            # Use lsof to find processes connected to the QEMU port
            result = subprocess.run(
                ['lsof', '-i', ':{}'.format(self.qemu_port), '-t'],
                capture_output=True, text=True
            )
            if result.returncode != 0 or not result.stdout.strip():
                return

            pids = result.stdout.strip().split('\n')
            for pid in pids:
                pid = pid.strip()
                if not pid:
                    continue
                try:
                    # Check if this is a python process running pypkjs
                    cmdline_result = subprocess.run(
                        ['ps', '-p', pid, '-o', 'command='],
                        capture_output=True, text=True
                    )
                    cmdline = cmdline_result.stdout.strip()
                    if 'pypkjs' in cmdline:
                        logger.info("Killing existing pypkjs process (pid %s)", pid)
                        os.kill(int(pid), signal.SIGKILL)
                        time.sleep(0.2)
                except (ValueError, OSError) as e:
                    logger.debug("Failed to check/kill pid %s: %s", pid, e)
        except Exception as e:
            logger.debug("Failed to check for existing pypkjs: %s", e)

    def _spawn_pypkjs(self):
        if self.version is None:
            sdk_path()  # Force an SDK to be installed.
            self.version = sdk_manager.get_current_sdk()

        # Kill any existing pypkjs connected to this QEMU
        self._kill_existing_pypkjs()

        layout_file = os.path.join(sdk_manager.path_for_sdk(self.version), 'pebble', self.platform, 'qemu',
                                   "layouts.json")

        command = [
            sys.executable, "-m", "pypkjs",
            "--qemu", "{}:{}".format(self.qemu_host, self.qemu_port),
            "--port", str(self.pypkjs_port),
            "--persist", get_sdk_persist_dir(self.platform, self.version),
            '--debug',
        ]
        if self.console:
            if not pypkjs_takes_console():
                raise ToolError("--qemu-console needs pypkjs 3.1.0 or later.")
            command.extend(["--console", self.console])
        if os.path.exists(layout_file):
            command.extend(["--layout", layout_file])

        account = get_default_account()
        if account.is_logged_in:
            command.extend(['--oauth', account.bearer_token])
        if logger.getEffectiveLevel() <= logging.DEBUG:
            command.append('--debug')
        logger.info("pypkjs command: %s", subprocess.list2cmdline(command))
        # Detached into its own process group so a terminal Ctrl+C doesn't kill it.
        process = subprocess.Popen(command, stdout=self._get_output(), stderr=self._get_output(),
                                   start_new_session=True, env=pypkjs_env(account))
        time.sleep(0.5)
        if process.poll() is not None:
            try:
                subprocess.check_output(command, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
            except subprocess.CalledProcessError as e:
                out = getattr(e, 'stdout', None) or getattr(e, 'output', None)
                raise MissingEmulatorError("Couldn't launch pypkjs:\n{}".format(_to_text(out).strip()))
        self.pypkjs_pid = process.pid
        self._spawned_pypkjs = True
        logger.info("pypkjs spawned with pid %d, listening on port %d", self.pypkjs_pid, self.pypkjs_port)
        self._write_state_file()

    def _get_output(self):
        if logger.getEffectiveLevel() <= logging.DEBUG:
            return None
        else:
            return black_hole

    @classmethod
    def _choose_port(cls):
        sock = socket.socket()
        sock.bind(('', 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    @staticmethod
    def _is_pid_running(pid):
        try:
            os.kill(pid, 0)
        except OSError as e:
            if e.errno == 3:
                return False
            else:
                raise
        return True
