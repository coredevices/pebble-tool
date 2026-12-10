"""App bundles: what a flexible project builds, and the pbw made out of one for a watch."""

from __future__ import annotations

import json
import zipfile

import pytest

platform_module = pytest.importorskip('libpebble2.util.platform')

from pebble_tool.exceptions import ToolError  # noqa: E402
from pebble_tool.sdk import app_bundle  # noqa: E402

ANY = {'version': 1, 'name': 'any', 'abi': 'armv7m', 'flexible': True,
       'display': {'shape': 'any', 'color': 'any', 'maxWidth': 512, 'maxHeight': 512},
       'requires': [], 'limits': {'app_memory': 65536}}
ROUND = dict(ANY, name='round-any', display=dict(ANY['display'], shape='round'))


def _bundle(path, binaries, index=True):
    """binaries: {directory: (platform, [resource packs])}"""
    listed = []
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('appinfo.json', '{"uuid": "x"}')
        z.writestr('pebble-js-app.js', 'js')
        for directory, (platform, packs) in binaries.items():
            manifest = {'application': {'name': 'pebble-app.bin'},
                        'resources': {'name': 'app_resources.pbpack', 'size': 7, 'crc': 1, 'timestamp': 5}}
            if platform:
                manifest['platform'] = platform
            z.writestr(directory + '/pebble-app.bin', directory + ' binary')
            z.writestr(directory + '/app_resources.pbpack', 'default')
            if packs:
                manifest['resourcePacks'] = packs
                for pack in packs:
                    z.writestr(directory + '/' + pack['name'], pack['name'])
            z.writestr(directory + '/manifest.json', json.dumps(manifest))
            listed.append({'directory': directory})
        if index:
            z.writestr('bundle.json', json.dumps({'formatVersion': 1, 'binaries': listed}))
    return str(path)


def _read(path):
    with zipfile.ZipFile(path) as z:
        return {name: z.read(name).decode() for name in z.namelist()}


def test_a_pbw_is_not_an_app_bundle(tmp_path):
    assert app_bundle.is_app_bundle(_bundle(tmp_path / 'a.pbb', {'any': (ANY, [])}))
    assert not app_bundle.is_app_bundle(_bundle(tmp_path / 'a.pbw', {'emery': (None, [])}, index=False))
    assert not app_bundle.is_app_bundle(str(tmp_path / 'missing.pbb'))


def test_the_pbw_for_a_watch_has_its_binary_as_that_of_its_platform(tmp_path):
    bundle = _bundle(tmp_path / 'a.pbb', {'any': (ANY, [])})
    out = str(tmp_path / 'out.pbw')
    assert app_bundle.make_pbw(bundle, app_bundle.platform_named('emery'), out) == 'any'
    files = _read(out)
    assert sorted(files) == ['appinfo.json', 'emery/app_resources.pbpack', 'emery/manifest.json',
                             'emery/pebble-app.bin', 'pebble-js-app.js']
    assert files['emery/pebble-app.bin'] == 'any binary'
    # Nothing an installer that predates flexible binaries would not know.
    manifest = json.loads(files['emery/manifest.json'])
    assert 'platform' not in manifest and 'resourcePacks' not in manifest
    assert not app_bundle.is_app_bundle(out)


def test_the_pbw_has_the_resource_pack_the_watch_takes(tmp_path):
    packs = [{'name': 'app_resources~200w.pbpack', 'minWidth': 200, 'minHeight': 0, 'size': 9, 'crc': 2},
             {'name': 'app_resources~color.pbpack', 'minWidth': 0, 'minHeight': 0, 'size': 8, 'crc': 3,
              'color': True}]
    bundle = _bundle(tmp_path / 'a.pbb', {'any': (ANY, packs)})

    def resources(platform):
        out = str(tmp_path / (platform + '.pbw'))
        app_bundle.make_pbw(bundle, app_bundle.platform_named(platform), out)
        files = _read(out)
        return files[platform + '/app_resources.pbpack'], json.loads(files[platform + '/manifest.json'])['resources']

    assert resources('flint') == ('default', {'name': 'app_resources.pbpack', 'size': 7, 'crc': 1, 'timestamp': 5})
    content, info = resources('emery')
    assert content in ('app_resources~200w.pbpack', 'app_resources~color.pbpack')
    assert info['name'] == 'app_resources.pbpack' and info['timestamp'] == 5
    assert (info['size'], info['crc']) == {'app_resources~200w.pbpack': (9, 2),
                                           'app_resources~color.pbpack': (8, 3)}[content]


def test_a_binary_built_for_the_platform_comes_first(tmp_path):
    bundle = _bundle(tmp_path / 'a.pbb', {'any': (ANY, []), 'basalt': (None, [])})
    out = str(tmp_path / 'out.pbw')
    assert app_bundle.make_pbw(bundle, app_bundle.platform_named('basalt'), out) == 'basalt'
    assert _read(out)['basalt/pebble-app.bin'] == 'basalt binary'


def test_no_binary_for_the_watch(tmp_path):
    bundle = _bundle(tmp_path / 'a.pbb', {'round-any': (ROUND, [])})
    with pytest.raises(ToolError, match='no binary for flint'):
        app_bundle.make_pbw(bundle, app_bundle.platform_named('flint'), str(tmp_path / 'out.pbw'))


def test_a_format_this_does_not_know(tmp_path):
    path = tmp_path / 'a.pbb'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('bundle.json', json.dumps({'formatVersion': 2, 'binaries': []}))
    with pytest.raises(ToolError, match='format 2'):
        app_bundle.make_pbw(str(path), app_bundle.platform_named('emery'), str(tmp_path / 'out.pbw'))


def test_unknown_platform():
    with pytest.raises(ToolError, match='Unknown platform'):
        app_bundle.platform_named('quartz')


def test_a_flexible_project_built_an_app_bundle(tmp_path):
    project = tmp_path / 'app'
    (project / 'build').mkdir(parents=True)
    assert app_bundle.project_output(str(project)).endswith('build/app.pbw')
    (project / 'build' / 'app.pbb').write_text('')
    assert app_bundle.project_output(str(project)).endswith('build/app.pbb')
