"""targetPlatforms entries that ask for capabilities instead of naming a platform."""

from __future__ import annotations

from pebble_tool.sdk.manager import resolve_target_platforms

# What an SDK's pebble_sdk_platform.py gives pebble-tool: the platforms, and whether one is asked for.
SDK_PLATFORMS = '''
pebble_platforms = {
    "chalk": {"TAGS": ["chalk", "color", "round"]},
    "emery": {"TAGS": ["emery", "color", "rect", "mic"]},
    "flint": {"TAGS": ["flint", "bw", "rect", "mic"]},
    "gabbro": {"TAGS": ["gabbro", "color", "round", "mic"]},
}


def platform_matches(platform_name, selectors):
    tags = set(pebble_platforms[platform_name]["TAGS"])
    return any(set(selector.split("~")) <= tags for selector in selectors)
'''


def make_sdk(tmp_path, source, platforms=('emery', 'flint', 'gabbro')):
    tools = tmp_path / 'pebble' / 'common' / 'tools'
    tools.mkdir(parents=True)
    (tools / 'pebble_sdk_platform.py').write_text(source)
    for platform in platforms:
        (tmp_path / 'pebble' / platform).mkdir()
    return str(tmp_path)


def test_names_stay_as_written(tmp_path) -> None:
    sdk = make_sdk(tmp_path, SDK_PLATFORMS)
    assert resolve_target_platforms(['flint', 'basalt', 'emery'], sdk) == ['flint', 'basalt', 'emery']


def test_capabilities_become_the_platforms_the_sdk_has(tmp_path) -> None:
    sdk = make_sdk(tmp_path, SDK_PLATFORMS)
    # chalk is round too, but this SDK cannot build for it.
    assert resolve_target_platforms(['round'], sdk) == ['gabbro']
    assert resolve_target_platforms(['emery', 'rect~mic', 'round'], sdk) == ['emery', 'flint', 'gabbro']


def test_an_sdk_that_only_takes_names(tmp_path) -> None:
    sdk = make_sdk(tmp_path, 'pebble_platforms = {"emery": {}}\n')
    assert resolve_target_platforms(['emery', 'round'], sdk) == ['emery', 'round']
    assert resolve_target_platforms(['emery'], str(tmp_path / 'none')) == ['emery']


# An SDK that builds flexible binaries.
FLEXIBLE_SDK = SDK_PLATFORMS + '''

def flexible_targets(selectors, installed):
    if "bogus" in selectors:
        raise ValueError("bogus")
    builds = []
    for shape, color, platform in (("rect", "color", "emery"), ("rect", "bw", "flint"),
                                   ("round", "color", "gabbro")):
        if not selectors or shape in selectors:
            builds += [shape + "-" + color, platform]
    return builds + [s for s in selectors if s in installed and s not in builds]
'''


def test_builds_of_a_flexible_project(tmp_path) -> None:
    from pebble_tool.sdk.manager import resolve_builds, sdk_has_flexible
    sdk = make_sdk(tmp_path, FLEXIBLE_SDK, platforms=('chalk', 'emery', 'flint', 'gabbro'))
    assert sdk_has_flexible(sdk)
    assert resolve_builds(['rect', 'chalk'], True, sdk) == ['rect-color', 'emery', 'rect-bw', 'flint', 'chalk']
    # Without entries it is every class.
    assert resolve_builds(None, True, sdk) == ['rect-color', 'emery', 'rect-bw', 'flint', 'round-color',
                                               'gabbro']
    # Entries the SDK refuses are left to the build to report.
    assert resolve_builds(['emery', 'bogus'], True, sdk) == ['emery', 'bogus']
    # Not flexible: the platforms, as before.
    assert resolve_builds(['rect~mic'], False, sdk) == ['emery', 'flint']


def test_flexible_needs_an_sdk_that_builds_it(tmp_path) -> None:
    from pebble_tool.sdk.manager import resolve_builds, sdk_has_flexible
    sdk = make_sdk(tmp_path, SDK_PLATFORMS)
    assert not sdk_has_flexible(sdk)
    assert resolve_builds(['round'], True, sdk) == ['gabbro']


# An SDK whose flexible binaries are for classes of display alone.
CLASS_SDK = '''
pebble_platforms = {
    "chalk": {"FROZEN_AT_REVISION": 86,
              "DESCRIPTOR": {"display": {"shape": "round", "color": True}, "features": ["mic"]}},
    "emery": {"DESCRIPTOR": {"display": {"shape": "rect", "color": True}, "features": ["mic", "touch"]}},
    "flint": {"DESCRIPTOR": {"display": {"shape": "rect", "color": False}, "features": ["mic"]}},
    "gabbro": {"DESCRIPTOR": {"display": {"shape": "round", "color": True}, "features": ["mic", "touch"]}},
    "slate": {"DESCRIPTOR": {"display": {"shape": "rect", "color": True}, "features": []}},
}

def flexible_targets(selectors, installed):
    return list(selectors) or ["any"]

def parse_flexible_name(name):
    name, _, tags = name.partition("+")
    classes = {"any": ("any", "any"), "rect-any": ("rect", "any"), "any-color": ("any", True),
               "round-color": ("round", True)}
    if name not in classes:
        return None
    return classes[name] + (tags.split("+") if tags else [],)
'''


def test_platforms_a_flexible_project_runs_on(tmp_path) -> None:
    from pebble_tool.sdk.manager import run_platforms
    # slate is not installed.
    sdk = make_sdk(tmp_path, CLASS_SDK, platforms=('chalk', 'emery', 'flint', 'gabbro'))
    # The platforms of the SDK that are still built for; one of the old ones only by name.
    assert run_platforms(['any'], sdk) == ['emery', 'flint', 'gabbro']
    assert run_platforms(['any', 'chalk'], sdk) == ['chalk', 'emery', 'flint', 'gabbro']
    assert run_platforms(['rect-any'], sdk) == ['emery', 'flint']
    assert run_platforms(['round-color', 'flint'], sdk) == ['flint', 'gabbro']
    assert run_platforms(['any+touch'], sdk) == ['emery', 'gabbro']
    assert run_platforms(['emery'], sdk) == ['emery']


def test_platforms_a_flexible_project_runs_on_with_an_abi(tmp_path) -> None:
    from pebble_tool.sdk.manager import run_platforms
    # Newer SDKs end a class with the ABI it is built for.
    source = CLASS_SDK.replace('if tags else [],)', 'if tags else [], "armv7m")')
    assert '"armv7m"' in source
    sdk = make_sdk(tmp_path, source, platforms=('emery', 'flint', 'gabbro'))
    assert run_platforms(['rect-any'], sdk) == ['emery', 'flint']


def test_a_flexible_package_says_so(tmp_path) -> None:
    from pebble_tool.sdk.manager import resolve_builds
    source = CLASS_SDK.replace('def flexible_targets(selectors, installed):\n    return list(selectors) or ["any"]',
                               'def flexible_targets(selectors, installed, package=False):\n'
                               '    return ["any", "emery"] if package else ["any"]')
    assert 'package=False' in source
    sdk = make_sdk(tmp_path, source)
    assert resolve_builds(None, True, sdk) == ['any']
    assert resolve_builds(None, True, sdk, package=True) == ['any', 'emery']
