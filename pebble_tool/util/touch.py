"""Single-finger input for the managed Emery emulator via QEMU's QMP monitor."""

import json
import socket
import time

from pebble_tool.exceptions import ToolError


WIDTH, HEIGHT = 200, 228


def _read(stream):
    line = stream.readline(65536)
    if not line:
        raise ToolError("QEMU closed the touch monitor connection.")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ToolError("Invalid QMP message from QEMU.")
    return message


def _execute(stream, command, **arguments):
    request = {'execute': command, 'arguments': arguments}
    stream.write(json.dumps(request).encode() + b'\r\n')
    stream.flush()
    deadline = time.monotonic() + 3
    while True:
        if time.monotonic() >= deadline:
            raise ToolError(f'Timed out waiting for {command}.')
        reply = _read(stream)
        if 'event' in reply:
            continue
        if 'error' in reply:
            raise ToolError(f"QEMU {command} failed: {reply['error']}")
        if 'return' not in reply:
            raise ToolError(f"Invalid QEMU response to {command}.")
        return reply['return']


def _position(x, y):
    # hw/misc/pebble_touch.c truncates value * size / INPUT_EVENT_ABS_MAX.
    # Aim at the pixel center so both edges round-trip without overflow.
    return [{'type': 'abs', 'data': {'axis': axis, 'value': int((pixel + 0.5) * 32767 / size)}}
            for axis, pixel, size in [('x', x, WIDTH), ('y', y, HEIGHT)]]


def _button(down):
    return {'type': 'btn', 'data': {'button': 'left', 'down': down}}


def gesture(path, start, end, duration_ms):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect(path)
            with sock.makefile('rwb') as stream:
                if 'QMP' not in _read(stream):
                    raise ToolError("Expected a QMP greeting from QEMU.")
                _execute(stream, 'qmp_capabilities')
                mice = _execute(stream, 'query-mice')
                if not isinstance(mice, list) or not any(
                        isinstance(m, dict) and m.get('current') and m.get('absolute')
                        and m.get('name') == 'Pebble Touch' for m in mice):
                    raise ToolError("This emulator has no active Pebble Touch device. Use a touch-enabled Emery SDK.")

                try:
                    _execute(stream, 'input-send-event', events=_position(*start) + [_button(True)])
                    steps = max(1, duration_ms // 16) if end else 1
                    began = time.monotonic()
                    for i in range(1, steps + 1):
                        deadline = began + duration_ms * i / (1000 * steps)
                        time.sleep(max(0, deadline - time.monotonic()))
                        if end:
                            point = [round(a + (b - a) * i / steps) for a, b in zip(start, end)]
                            _execute(stream, 'input-send-event', events=_position(*point))
                except BaseException:
                    # QEMU may have accepted the press even if its reply was lost.
                    # Send a release without waiting for a potentially stale reply.
                    try:
                        sock.sendall(json.dumps({'execute': 'input-send-event',
                                                 'arguments': {'events': [_button(False)]}}).encode() + b'\r\n')
                    except OSError:
                        pass
                    raise
                _execute(stream, 'input-send-event', events=[_button(False)])
    except (OSError, ValueError) as exc:
        raise ToolError(f"Emulator touch monitor failed: {exc}") from exc
