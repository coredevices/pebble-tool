"""pebble make-pbw: the pbw for a platform out of an app bundle."""

import os

from pebble_tool.commands.base import BaseCommand
from pebble_tool.exceptions import ToolError
from pebble_tool.sdk.app_bundle import EXTENSION, is_app_bundle, make_pbw, platform_named, project_output


class MakePbwCommand(BaseCommand):
    """Makes the pbw for a platform out of an app bundle (.pbb), as the app store does for a watch."""
    command = 'make-pbw'

    def __call__(self, args):
        super(MakePbwCommand, self).__call__(args)
        bundle = args.bundle or project_output('.')
        if not os.path.exists(bundle):
            raise ToolError("No app bundle at {}: build the project, or name one.".format(bundle))
        if not is_app_bundle(bundle):
            raise ToolError("{} is not an app bundle. A project that is not flexible builds a pbw.".format(bundle))
        stem = bundle[:-len(EXTENSION)] if bundle.endswith(EXTENSION) else bundle
        output = args.output or '{}-{}.pbw'.format(stem, args.platform)
        directory = make_pbw(bundle, platform_named(args.platform), output, any_fit=args.force)
        print("Wrote {} with the {} binary.".format(output, directory))

    @classmethod
    def add_parser(cls, parser):
        parser = super(MakePbwCommand, cls).add_parser(parser)
        parser.add_argument('bundle', nargs='?', default=None,
                            help="The app bundle. Defaults to the one the project in the current directory built.")
        parser.add_argument('--platform', required=True, help="The platform of the watch the pbw is for.")
        parser.add_argument('--output', '-o', help="Where to write the pbw. Defaults to <bundle>-<platform>.pbw.")
        parser.add_argument('--force', action='store_true',
                            help="Take the best binary the watch can run, even one not built for it.")
        return parser
