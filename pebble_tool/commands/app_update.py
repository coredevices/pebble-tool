"""Read or edit an existing Pebble Appstore listing without uploading a release."""

import json
import os
import re
from io import BytesIO
from pathlib import Path

import requests
from PIL import Image

from pebble_tool.commands.base import BaseCommand
from pebble_tool.commands.oauth_connector import DEFAULT_APPSTORE_API_BASE, firebase_token, resolve_app_id
from pebble_tool.commands.publish import PublishCommand
from pebble_tool.exceptions import ToolError


def _icon(filename):
    path = Path(filename).expanduser()
    try:
        with path.open("rb") as stream:
            data = stream.read(int(4.4 * 1024 * 1024) + 1)
        if len(data) > 4.4 * 1024 * 1024:
            raise ToolError("Icon exceeds 4.4 MB: {}".format(path))
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "GIF"]) as image:
            image.verify()
            return path.name, data, Image.MIME[image.format]
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ToolError("Cannot read icon {}. Use a valid PNG, JPEG or GIF.".format(path)) from exc


class AppUpdateCommand(BaseCommand):
    """Show or edit an existing appstore listing without building or publishing a release."""

    command = "app-update"

    def __call__(self, args):
        super().__call__(args)
        fields = {"title": args.name, "description": args.description,
                  "website": args.website, "source": args.source}
        if args.name is not None and not args.name.strip():
            raise ToolError("--name cannot be blank.")
        if args.category is not None:
            if not args.category.strip():
                raise ToolError("--category cannot be blank.")
            fields["category"] = PublishCommand._normalize_category_value(args.category)

        # Use multipart even for text-only edits. An explicit empty string clears a field.
        parts = {key: (None, value) for key, value in fields.items() if value is not None}
        for key, path in (("iconSmall", args.icon_small), ("iconLarge", args.icon_large)):
            if path is not None:
                parts[key] = _icon(path)

        token = firebase_token(args)
        app_id = resolve_app_id(args.api_base, token, args.app_id, args.uuid)
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", app_id):
            raise ToolError("Invalid appstore app ID.")
        url = "{}/api/dashboard/apps/{}".format(args.api_base.rstrip("/"), app_id)
        method = "PATCH" if parts else "GET"
        try:
            response = requests.request(method, url, headers={"Authorization": "Bearer " + token},
                                        files=parts or None, timeout=60, allow_redirects=False)
        except requests.RequestException as exc:
            raise ToolError("Appstore {} failed: {}".format(method, exc)) from exc
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or not 200 <= response.status_code < 300:
            error = payload.get("error") if isinstance(payload, dict) else None
            raise ToolError("Appstore {} failed ({}): {}".format(
                method, response.status_code, error or "Unexpected response"))
        if parts and payload.get("success") is True:
            print("Updated app {}.".format(app_id))
        elif not parts and isinstance(payload.get("app"), dict):
            print(json.dumps(payload["app"], indent=2, ensure_ascii=False))
        else:
            raise ToolError("Unexpected appstore {} response.".format(method))

    @classmethod
    def add_parser(cls, parser):
        parser = super().add_parser(parser)
        parser.description = "With no changes, print the current listing as JSON. Only supplied fields are updated."
        target = parser.add_mutually_exclusive_group()
        target.add_argument("--app-id", help="Appstore ID from the app's listing URL.")
        target.add_argument("--uuid", help="App UUID. Defaults to the current project's UUID.")
        parser.add_argument("--name", help="Listing title.")
        parser.add_argument("--description", help="Listing description.")
        parser.add_argument("--website", help="Website URL.")
        parser.add_argument("--source", help="Source code URL.")
        parser.add_argument("--category", help="Watchapp category key or ID, as in pebble publish.")
        parser.add_argument("--icon-small", metavar="FILE", help="Small icon (PNG, JPEG or GIF).")
        parser.add_argument("--icon-large", metavar="FILE", help="Large icon (PNG, JPEG or GIF).")
        parser.add_argument("--api-base", default=os.getenv("PEBBLE_APPSTORE_API_BASE", DEFAULT_APPSTORE_API_BASE),
                            help="Appstore backend base URL.")
        parser.add_argument("--firebase-id-token", help="Firebase ID token. Defaults to PEBBLE_FIREBASE_ID_TOKEN or login.")
        return parser
