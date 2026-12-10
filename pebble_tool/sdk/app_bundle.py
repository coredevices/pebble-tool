"""App bundles (.pbb): what a flexible project builds.

A bundle holds every binary of the project with its resource packs, in the directories a pbw has, and
a bundle.json at its root that lists them. It is not installed as it is: the pbw for a watch is made
out of it, with the one binary and the resources that watch takes.
"""

import json
import os
import zipfile

from libpebble2.util.bundle import PebbleBundle
from libpebble2.util.platform import KNOWN_PLATFORMS

from pebble_tool.exceptions import ToolError

INDEX = 'bundle.json'
FORMAT_VERSION = 1
EXTENSION = '.pbb'


def is_app_bundle(path):
    """Whether the file is an app bundle rather than a pbw."""
    try:
        with zipfile.ZipFile(path) as z:
            return INDEX in z.namelist()
    except (IOError, zipfile.BadZipfile):
        return False


def read_index(z):
    index = json.loads(z.read(INDEX).decode('utf-8'))
    if index.get('formatVersion') != FORMAT_VERSION:
        raise ToolError("This app bundle is of format {}, which this version of the pebble tool does not "
                        "know. Update the pebble tool.".format(index.get('formatVersion')))
    return index


def platform_named(name):
    """The platform to make a pbw for, by name."""
    try:
        return KNOWN_PLATFORMS[name]
    except KeyError:
        raise ToolError("Unknown platform '{}': one of {}.".format(name, ", ".join(KNOWN_PLATFORMS)))


def make_pbw(bundle_path, platform, out_path, any_fit=False):
    """Write the pbw for a watch of the platform out of the bundle: its binary in the directory of the
    watch's platform, with the resource pack the watch takes as its resources. Whatever installs it
    needs to know neither flexible binaries nor resource packs. Returns the bundle's directory the
    binary came from."""
    bundle = PebbleBundle(bundle_path, platform=platform, any_fit=any_fit)
    try:
        index = read_index(bundle.zip)
        directory = bundle.get_binary_directory()
        if not directory:
            built = ", ".join(b['directory'] for b in index['binaries'])
            raise ToolError("This app bundle has no binary for {} (it has {}).".format(platform.name, built))
        manifest = dict(bundle.get_manifest())
        # A watch with a platform of that name is given the binary as the one for it. One without is
        # given the directory as it is, for an installer that reads what the binary is for.
        named = platform.name in KNOWN_PLATFORMS
        out_dir = platform.name if named else directory
        if named:
            manifest.pop('platform', None)

        files = {}  # name in the pbw's directory -> path in the bundle
        for part in ('application', 'worker'):
            if part in manifest:
                files[manifest[part]['name']] = directory + '/' + manifest[part]['name']
        if 'resources' in manifest:
            default = manifest['resources']
            pack = bundle.get_resources_info()
            files[default['name']] = directory + '/' + pack['name']
            manifest['resources'] = dict(default, size=pack['size'], crc=pack['crc'])
            manifest.pop('resourcePacks', None)
        layouts = manifest.get('app_layouts')
        if layouts and directory + '/' + layouts in bundle.zip.namelist():
            files[layouts] = directory + '/' + layouts

        directories = tuple(b['directory'] + '/' for b in index['binaries'])
        with zipfile.ZipFile(out_path, 'w', zipfile.ZIP_DEFLATED) as out:
            for name in bundle.zip.namelist():
                # What is not of one binary: appinfo.json, the JS, and whatever the project ships.
                if name != INDEX and not name.startswith(directories) and not name.endswith('/'):
                    out.writestr(name, bundle.zip.read(name))
            for name, source in sorted(files.items()):
                out.writestr(out_dir + '/' + name, bundle.zip.read(source))
            out.writestr(out_dir + '/' + PebbleBundle.MANIFEST_FILENAME, json.dumps(manifest))
        return directory
    finally:
        bundle.close()


def project_output(project_dir='.', debug=False):
    """What the project last built: its app bundle if it is flexible, else its pbw."""
    stem = os.path.basename(os.path.abspath(project_dir)) + ('_debug' if debug else '')
    bundle = os.path.join(project_dir, 'build', stem + EXTENSION)
    return bundle if os.path.exists(bundle) else os.path.join(project_dir, 'build', stem + '.pbw')
