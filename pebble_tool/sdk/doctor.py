"""Finds what ties an app's C source to one display or to the hardware of one watch.

A fixed-size build is compiled for one platform, so a display size written into the source, or a
feature decided by the preprocessor, is right for the watch the binary runs on. A flexible binary
runs on every watch: it lays out from the window bounds and asks for the shape and colour depth of
the display and for features when it runs. This reads source the way a person would, without compiling it, so it works on any project and
for any platform.
"""

from __future__ import annotations

import os
import re
from collections import namedtuple

Finding = namedtuple('Finding', 'path line column level rule message')

WARNING = 'warning'
NOTE = 'note'

# The displays an app may have been written for, by platform.
DISPLAYS = {
    'aplite': (144, 168),
    'basalt': (144, 168),
    'chalk': (180, 180),
    'diorite': (144, 168),
    'emery': (200, 228),
    'flint': (144, 168),
    'gabbro': (260, 260),
}

# What a flexible binary asks of the display when it runs, unless its project narrows it down to one
# shape or colour depth: {what: (the defines no build of it is given, the macros that ask)}.
SHAPE = 'shape'
COLOR = 'color'
DISPLAY_KINDS = {
    SHAPE: (('PBL_ROUND', 'PBL_RECT'),
            ('PBL_IF_ROUND_ELSE', 'PBL_IF_RECT_ELSE', 'ACTION_BAR_WIDTH', 'STATUS_BAR_LAYER_HEIGHT'),
            'platform_display_is_round()'),
    COLOR: (('PBL_COLOR', 'PBL_BW'),
            ('PBL_IF_COLOR_ELSE', 'PBL_IF_BW_ELSE', 'COLOR_FALLBACK'),
            'platform_display_is_color()'),
}

# Features a flexible binary asks for when it runs.
FEATURE_DEFINES = ('PBL_MICROPHONE', 'PBL_HEALTH', 'PBL_SMARTSTRAP', 'PBL_SMARTSTRAP_POWER', 'PBL_COMPASS',
                   'PBL_TOUCH', 'PBL_RGB_BACKLIGHT', 'PBL_SPEAKER', 'PBL_BAROMETER')
FEATURE_MACROS = ('PBL_IF_MICROPHONE_ELSE', 'PBL_IF_HEALTH_ELSE')
# Decided when the app is built, in a flexible build too.
BUILD_TIME_MACROS = {'PBL_IF_SMARTSTRAP_ELSE': 'PlatformFeatureSmartstrap'}

IGNORE = 'pebble-doctor: ignore'

SOURCE_DIRS = ('src', 'worker_src', 'include')
SOURCE_SUFFIXES = ('.c', '.h')

_NUMBER_RE = re.compile(r'(?<![\w.])(\d+)[uUlL]*(?![\w.])')
_GEOMETRY_RE = re.compile(r'\b(GRect|GSize|GPoint)\s*\(')
_SIZE_MACRO_RE = re.compile(r'\bPBL_DISPLAY_(WIDTH|HEIGHT)\b')
_FEATURE_MACRO_RE = re.compile(r'\b(%s)\b' % '|'.join(FEATURE_MACROS))
_BUILD_TIME_MACRO_RE = re.compile(r'\b(%s)\b' % '|'.join(BUILD_TIME_MACROS))
_FEATURE_DEFINE_RE = re.compile(r'\b(%s)\b' % '|'.join(FEATURE_DEFINES))
_PLATFORM_DEFINE_RE = re.compile(r'\bPBL_PLATFORM_(?!TYPE_CURRENT\b|SWITCH)[A-Z0-9_]+\b')
_MODEL_RE = re.compile(r'\bwatch_info_get_model\s*\(')
_CONDITION_RE = re.compile(r'^[ \t]*#[ \t]*(if|ifdef|ifndef|elif)\b')


def blank(text):
    """The source with comments and string and character literals turned into spaces, so that nothing
    in them is taken for code and every character stays where it was."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if text.startswith('//', i):
            end = text.find('\n', i)
            end = n if end < 0 else end
            out.append(' ' * (end - i))
            i = end
        elif text.startswith('/*', i):
            end = text.find('*/', i + 2)
            end = n if end < 0 else end + 2
            out.append(''.join(ch if ch == '\n' else ' ' for ch in text[i:end]))
            i = end
        elif c in '"\'':
            end = i + 1
            while end < n and text[end] != c and text[end] != '\n':
                end += 2 if text[end] == '\\' else 1
            end = min(end + 1, n)
            out.append(c + ' ' * (end - i - 2) + c if end - i >= 2 else ' ')
            i = end
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def _names(platforms):
    platforms = sorted(platforms)
    if len(platforms) == 1:
        return platforms[0]
    return '{} and {}'.format(', '.join(platforms[:-1]), platforms[-1])


class _Displays(object):
    def __init__(self, displays):
        self.sizes = {}
        for name, size in displays.items():
            self.sizes.setdefault(tuple(size), []).append(name)
        self.dimensions = {}
        for (width, height), names in self.sizes.items():
            self.dimensions.setdefault(width, set()).update(names)
            self.dimensions.setdefault(height, set()).update(names)

    def in_line(self, values):
        """The displays a line of numbers spells out: (size, platforms, how it is written)."""
        for (width, height), names in sorted(self.sizes.items()):
            for divisor, what in ((1, 'the display size'), (2, 'half the display size')):
                if width % divisor or height % divisor:
                    continue
                w, h = width // divisor, height // divisor
                if (values.count(w) >= 2) if w == h else (w in values and h in values):
                    yield (w, h), names, what


def _function_spans(code):
    """Where the source is inside a function body, as a list of (start, end)."""
    spans = []
    depth = 0
    start = None
    last = ''
    i = 0
    n = len(code)
    line_start = True
    while i < n:
        c = code[i]
        if line_start and code[i:].lstrip(' \t').startswith('#'):
            # A preprocessor line, with its continuations.
            while i < n:
                end = code.find('\n', i)
                end = n if end < 0 else end
                continued = code[i:end].rstrip().endswith('\\')
                i = end + 1
                if not continued:
                    break
            continue
        if c == '{':
            if depth == 0 and start is None and last == ')':
                start = i
                function_depth = depth
            depth += 1
        elif c == '}':
            depth -= 1
            if start is not None and depth == function_depth:
                spans.append((start, i))
                start = None
        if not c.isspace():
            last = c
        line_start = c == '\n'
        i += 1
    if start is not None:
        spans.append((start, n))
    return spans


def _statement_start(code, pos):
    start = max(code.rfind(ch, 0, pos) for ch in ';{}')
    return code[start + 1:pos].lstrip()


def _needs_constant(code, pos, spans):
    """Why the expression at pos has to be a constant, or None if it may be computed."""
    if not any(start < pos < end for start, end in spans):
        return 'outside a function'
    statement = _statement_start(code, pos)
    if re.match(r'(const\s+)?static\b', statement):
        return 'in the initializer of a static variable'
    if re.match(r'case\b[^:]*$', statement):
        return 'in a case label'
    return None


def decided_by(target_platforms, platforms=()):
    """What of the display a flexible project with these targetPlatforms decides when it is built:
    SHAPE if each of its flexible binaries is for one shape, COLOR if each is for one colour depth.
    An entry that names a platform is no flexible binary."""
    entries = [set(entry.split('~')) for entry in target_platforms or [''] if entry not in platforms]
    decided = set()
    if entries and all(tags & {'rect', 'round'} for tags in entries):
        decided.add(SHAPE)
    if entries and all(tags & {'color', 'bw'} for tags in entries):
        decided.add(COLOR)
    return decided


def check_source(text, path='', displays=None, decided=()):
    """The findings in the text of one C file. `decided` is what of the display the project decides
    when it is built, of SHAPE and COLOR."""
    asked = {kind: value for kind, value in DISPLAY_KINDS.items() if kind not in decided}
    display_define = {define: kind for kind, (defines, _, _) in asked.items() for define in defines}
    display_macro = {macro: kind for kind, (_, macros, _) in asked.items() for macro in macros}
    display_define_re = re.compile(r'\b(%s)\b' % '|'.join(display_define)) if asked else None
    display_macro_re = re.compile(r'\b(%s)\b' % '|'.join(display_macro)) if asked else None
    displays = _Displays(displays or DISPLAYS)
    code = blank(text)
    lines = text.split('\n')
    spans = _function_spans(code)
    findings = []

    def add(pos, level, rule, message):
        line = code.count('\n', 0, pos)
        if IGNORE in lines[line]:
            return
        column = pos - (code.rfind('\n', 0, pos) + 1)
        findings.append(Finding(path, line + 1, column + 1, level, rule, message))

    offset = 0
    for line in code.split('\n'):
        condition = _CONDITION_RE.match(line)
        if condition:
            for m in _FEATURE_DEFINE_RE.finditer(line):
                add(offset + m.start(), WARNING, 'feature-at-build-time',
                    '{} is decided when the app is built: a flexible binary also runs on watches that '
                    'differ in it, so ask when the app runs, or require the feature in targetPlatforms'
                    .format(m.group(1)))
            for m in display_define_re.finditer(line) if display_define_re else ():
                kind = display_define[m.group(1)]
                add(offset + m.start(), WARNING, 'display-at-build-time',
                    '{} is decided when the app is built: one flexible binary runs on displays of '
                    'every {}, so ask {} when the app runs, or narrow targetPlatforms down to one'
                    .format(m.group(1), 'shape' if kind == SHAPE else 'colour depth', asked[kind][2]))
            for m in _PLATFORM_DEFINE_RE.finditer(line):
                add(offset + m.start(), WARNING, 'platform-name',
                    '{} names a platform: a flexible binary is built for no platform by name, go by the '
                    'window bounds and the features instead'.format(m.group(0)))
        for m in _SIZE_MACRO_RE.finditer(line):
            add(offset + m.start(), WARNING, 'display-size',
                '{} is not defined in a flexible build: take the size from the window, '
                'layer_get_bounds(window_get_root_layer(window))'.format(m.group(0)))
        if not condition:
            _check_numbers(line, offset, displays, add)
        offset += len(line) + 1

    for m in _FEATURE_MACRO_RE.finditer(code):
        line_start = code.rfind('\n', 0, m.start()) + 1
        if _CONDITION_RE.match(code[line_start:m.start() + 1]):
            why = 'in a preprocessor condition'
        else:
            why = _needs_constant(code, m.start(), spans)
        if why:
            add(m.start(), WARNING, 'feature-constant',
                '{} is used {}, where only a constant works: in a flexible build it is asked when the '
                'app runs, so set the value in code that runs'.format(m.group(1), why))

    for m in display_macro_re.finditer(code) if display_macro_re else ():
        line_start = code.rfind('\n', 0, m.start()) + 1
        if _CONDITION_RE.match(code[line_start:m.start() + 1]):
            why = 'in a preprocessor condition'
        else:
            why = _needs_constant(code, m.start(), spans)
        if why:
            kind = display_macro[m.group(1)]
            add(m.start(), WARNING, 'display-constant',
                '{} is used {}, where only a constant works: one flexible binary runs on displays of '
                'every {} and asks when the app runs, so set the value in code that runs, or narrow '
                'targetPlatforms down to one'
                .format(m.group(1), why, 'shape' if kind == SHAPE else 'colour depth'))

    for m in _BUILD_TIME_MACRO_RE.finditer(code):
        add(m.start(), WARNING, 'feature-at-build-time',
            '{} is decided when the app is built: a flexible binary also runs on watches that differ in '
            'it, so ask platform_has_feature({}) when the app runs, or require the feature in '
            'targetPlatforms'.format(m.group(1), BUILD_TIME_MACROS[m.group(1)]))

    for m in _MODEL_RE.finditer(code):
        add(m.start(), NOTE, 'watch-model',
            'watch_info_get_model() does not know watches newer than the SDK: go by the window bounds '
            'and the features instead')

    return sorted(findings, key=lambda f: (f.line, f.column))


def _check_numbers(line, offset, displays, add):
    numbers = [(m.start(), int(m.group(1))) for m in _NUMBER_RE.finditer(line)]
    if not numbers:
        return
    values = [value for _, value in numbers]
    reported = set()
    for (w, h), names, what in displays.in_line(values):
        pos = next(p for p, value in numbers if value in (w, h))
        reported.update((w, h))
        size = '{} and {} are'.format(w, h) if w != h else '{} twice is'.format(w)
        add(offset + pos, WARNING, 'display-size',
            '{} {} of {}: lay out from the window bounds'.format(size, what, _names(names)))
    # A lone number is only taken for a size where one is expected.
    for m in _GEOMETRY_RE.finditer(line):
        end = _closing(line, m.end() - 1)
        for pos, value in numbers:
            if m.end() <= pos < end and value in displays.dimensions and value not in reported:
                reported.add(value)
                add(offset + pos, NOTE, 'display-size',
                    '{} in {}() is a side of the display of {}: if it stands for the display, take it '
                    'from the window bounds'.format(value, m.group(1), _names(displays.dimensions[value])))


def _closing(line, opening):
    depth = 0
    for i in range(opening, len(line)):
        if line[i] == '(':
            depth += 1
        elif line[i] == ')':
            depth -= 1
            if depth == 0:
                return i
    return len(line)


def source_files(project_dir):
    """The C sources and headers of a project."""
    files = []
    for directory in SOURCE_DIRS:
        for root, dirs, names in os.walk(os.path.join(project_dir, directory)):
            dirs.sort()
            files += [os.path.join(root, name) for name in sorted(names) if name.endswith(SOURCE_SUFFIXES)]
    return files


def check_files(paths, relative_to=None, displays=None, decided=()):
    findings = []
    for path in paths:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
        shown = os.path.relpath(path, relative_to) if relative_to else path
        findings += check_source(text, shown, displays, decided)
    return findings
