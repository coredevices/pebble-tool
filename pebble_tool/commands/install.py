__author__ = 'katharine'

import os
import os.path
import tempfile
from progressbar import ProgressBar, Bar, FileTransferSpeed, Timer, Percentage

from libpebble2.communication.transports.websocket import WebsocketTransport, MessageTargetPhone
from libpebble2.communication.transports.websocket.protocol import WebSocketInstallBundle, WebSocketInstallStatus
from libpebble2.exceptions import TimeoutError
from libpebble2.services.install import AppInstaller
from libpebble2.util.bundle import PebbleBundle
from libpebble2.util.platform import platform_for_hardware

from .base import PebbleCommand
from ..sdk.app_bundle import is_app_bundle, make_pbw
from ..util import project_pbw
from ..util.logs import PebbleLogPrinter, QemuLogPrinter
from ..util.xsbug import XsbugCtrlPrinter, launch_xsbug, wait_for_listener, should_debug_moddable
from ..exceptions import ToolError


class InstallCommand(PebbleCommand):
    """Installs the given app on the watch."""
    command = 'install'

    def __call__(self, args):
        super(InstallCommand, self).__call__(args)
        
        # --- NEW THROTTLE INJECTION ---
        if args.throttle is not None:
            delay = args.throttle
            import time
            import logging
            from libpebble2.communication import PebbleConnection
            
            logging.getLogger(__name__).info("Injecting %ss transfer throttle to prevent emulator buffer overflow...", delay)
            
            original_send = PebbleConnection.send_packet
            
            def throttled_send(self, packet):
                time.sleep(delay)
                return original_send(self, packet)
                
            PebbleConnection.send_packet = throttled_send
        # ------------------------------

        # For a moddable project built with --debug, launch xsbug and start bridging
        # the JS debugger before the app boots so it can connect on startup.
        xsbug_printer = None
        if should_debug_moddable():
            launch_xsbug()
            wait_for_listener()
            xsbug_printer = XsbugCtrlPrinter(self.pebble)

        # A --debug build produces a `_debug`-suffixed bundle; prefer it when present.
        pbw = args.pbw or project_pbw()

        try:
            ToolAppInstaller(self.pebble, pbw).install(force_install=args.force)
        except IOError as e:
            if args.pbw is None:
                raise ToolError("You must either run this command from a project directory or specify the pbw "
                                "to install.")
            else:
                raise ToolError(str(e))
        
        # Start log printers
        log_printer = None
        qemu_log_printer = None
        
        if args.logs:
            log_printer = PebbleLogPrinter(self.pebble)
        if args.qemu_logs:
            qemu_log_printer = QemuLogPrinter(self.pebble)
        
        # If both are enabled, run them concurrently
        if log_printer and qemu_log_printer:
            import threading
            
            # Start QEMU log printer in background thread
            qemu_thread = threading.Thread(target=qemu_log_printer.wait)
            qemu_thread.daemon = True
            qemu_thread.start()
            
            # Run app log printer in main thread (so Ctrl+C works properly)
            try:
                log_printer.wait()
            except KeyboardInterrupt:
                log_printer.stop()
                qemu_log_printer.stop()
                if xsbug_printer:
                    xsbug_printer.stop()
                raise
        elif log_printer:
            try:
                log_printer.wait()
            finally:
                if xsbug_printer:
                    xsbug_printer.stop()
        elif qemu_log_printer:
            try:
                qemu_log_printer.wait()
            finally:
                if xsbug_printer:
                    xsbug_printer.stop()
        elif xsbug_printer:
            xsbug_printer.wait()

    @classmethod
    def add_parser(cls, parser):
        parser = super(InstallCommand, cls).add_parser(parser)
        parser.add_argument('pbw', help="Path to the app to install: a pbw or an app bundle (.pbb).", nargs='?',
                            default=None)
        parser.add_argument('--throttle', nargs='?', const=0.004, type=float, 
                            help="Throttle transfer (in seconds) to prevent QEMU timeouts with large apps. Defaults to 0.002.")
        parser.add_argument('--force', action="store_true",
                            help="Install even if the pbw has no build for the connected watch's platform: the best "
                                 "of its builds that the watch can run is installed.")
        parser.add_argument('--logs', action="store_true", help="Enable logs")
        parser.add_argument('--qemu_logs', action="store_true", help="Enable QEMU serial logs (emulator only)")
        return parser


class ToolAppInstaller(object):
    def __init__(self, pebble, pbw=None, quiet=False):
        self.pebble = pebble
        self.pbw = pbw or project_pbw()
        self.quiet = quiet
        self.progress_bar = ProgressBar(widgets=[Percentage(), Bar(marker='=', left='[', right=']'), ' ',
                                                 FileTransferSpeed(), ' ', Timer(format='%s')])

    def install(self, force_install=False):
        if isinstance(self.pebble.transport, WebsocketTransport):
            self._install_via_websocket(self.pebble, self.pbw, force_install=force_install)
        else:
            self._install_via_serial(self.pebble, self.pbw, force_install=force_install)

    def _install_via_serial(self, pebble, pbw, force_install=False):
        if not force_install:
            self._check_platform(pebble, pbw)
        # Forced, the best binary the watch can run is installed, whatever platform it was built for.
        installer = AppInstaller(pebble, pbw, any_fit=force_install)
        self.progress_bar.maxval = installer.total_size
        self.progress_bar.start()
        installer.register_handler("progress", self._handle_pp_progress)
        installer.install(force_install=force_install)
        self.progress_bar.finish()

    def _handle_pp_progress(self, sent, total_sent, total_size):
        self.progress_bar.update(total_sent)

    @staticmethod
    def _check_platform(pebble, pbw):
        """Refuse a pbw with nothing built for this watch, which the phone would only fail to install
        without saying why. A watch libpebble2 doesn't recognise is left to the phone, which knows more boards."""
        platform = pebble.watch_platform
        if platform == 'unknown':
            return
        hardware = pebble.watch_info.running.hardware_platform
        bundle = PebbleBundle(pbw, hardware=hardware, platform=pebble.watch_platform_info)
        names = bundle.zip.namelist()
        built = sorted(path[:-len('/' + PebbleBundle.MANIFEST_FILENAME)] for path in names
                       if path.endswith('/' + PebbleBundle.MANIFEST_FILENAME))
        if not built and PebbleBundle.MANIFEST_FILENAME not in names:
            return  # Nothing for the watch, e.g. a plugin-only pbw.
        if not bundle.should_permit_install():
            # What the watch would run all the same.
            fits = PebbleBundle(pbw, hardware=hardware, platform=pebble.watch_platform_info, any_fit=True)
            manifest = fits.get_real_path(PebbleBundle.MANIFEST_FILENAME)
            forced = (", or install its {} build with --force".format(manifest.rpartition('/')[0] or 'aplite')
                      if manifest and fits.should_permit_install() else "")
            raise ToolError("This pbw has no {platform} build{has}. Add \"{platform}\" to targetPlatforms in "
                            "package.json and rebuild{forced}.".format(
                                platform=platform, has=" (it has {})".format(", ".join(built)) if built else "",
                                forced=forced))

    def _install_via_websocket(self, pebble, pbw, force_install=False):
        if not force_install:
            self._check_platform(pebble, pbw)
        if is_app_bundle(pbw):
            # The phone is given the pbw for this watch, as the app store gives it.
            fd, made = tempfile.mkstemp(prefix='pebble-install-', suffix='.pbw')
            os.close(fd)
            try:
                platform = (pebble.watch_platform_info
                            or platform_for_hardware(pebble.watch_info.running.hardware_platform))
                if platform is None:
                    raise ToolError("Cannot tell what this watch is like, to make the pbw for it out of the "
                                    "app bundle.")
                make_pbw(pbw, platform, made, any_fit=force_install)
                return self._send_via_websocket(pebble, made)
            finally:
                os.remove(made)
        return self._send_via_websocket(pebble, pbw)

    def _send_via_websocket(self, pebble, pbw):
        with open(pbw, 'rb') as f:
            if not self.quiet:
                print("Installing app...")
            pebble.transport.send_packet(WebSocketInstallBundle(pbw=f.read()), target=MessageTargetPhone())
            try:
                result = pebble.read_transport_message(MessageTargetPhone, WebSocketInstallStatus, timeout=300)
            except TimeoutError:
                raise ToolError("Timed out waiting for install confirmation.")
            if result.status != WebSocketInstallStatus.StatusCode.Success:
                raise ToolError("App install failed.")
            else:
                if not self.quiet:
                    print("App install succeeded.")
