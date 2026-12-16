import argparse
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from PIL import Image

from pebble_tool.commands.app_update import AppUpdateCommand
from pebble_tool.exceptions import ToolError


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("PEBBLE_FIREBASE_ID_TOKEN", "firebase")
    monkeypatch.setenv("PEBBLE_APPSTORE_API_BASE", "https://example.com/")
    monkeypatch.setattr("pebble_tool.commands.base.post_event", lambda *args: None)
    monkeypatch.setattr("pebble_tool.commands.oauth_connector.PebbleProject",
                        lambda: SimpleNamespace(uuid="abc"))
    lookup = Mock()
    lookup.return_value.json.return_value = {"app_lookup": {"by_app_uuid": {"ABC": "app1", "def": "app2"}}}
    monkeypatch.setattr(requests, "get", lookup)
    request = Mock()
    request.return_value.status_code = 200
    request.return_value.json.return_value = {"success": True}
    monkeypatch.setattr(requests, "request", request)
    return request


def run(*flags):
    parser = argparse.ArgumentParser()
    AppUpdateCommand.add_parser(parser.add_subparsers())
    args = parser.parse_args(["app-update", *flags])
    args.func(args)


def test_description_only_uses_project_uuid_and_multipart(api):
    run("--description", "Line 1\nLine 2 🕒")
    requests.get.assert_called_once_with("https://example.com/api/v1/developer/me",
                                         headers={"Authorization": "Bearer firebase"}, timeout=60)
    assert api.call_args.args == ("PATCH", "https://example.com/api/dashboard/apps/app1")
    assert api.call_args.kwargs["files"] == {"description": (None, "Line 1\nLine 2 🕒")}
    assert api.call_args.kwargs["headers"] == {"Authorization": "Bearer firebase"}


def test_show_explicit_uuid_is_read_only(api, capsys):
    api.return_value.json.return_value = {"app": {"title": "Hello"}}
    run("--uuid", "DEF")
    assert api.call_args.args == ("GET", "https://example.com/api/dashboard/apps/app2")
    assert api.call_args.kwargs["files"] is None
    assert json.loads(capsys.readouterr().out) == {"title": "Hello"}


def test_app_id_icons_and_explicit_clear(api, tmp_path):
    icon = tmp_path / "icon.png"
    Image.new("RGB", (25, 25)).save(icon)
    run("--app-id", "existing", "--name", "New", "--category", "game", "--source", "",
        "--website", "https://example.com", "--icon-small", str(icon), "--icon-large", str(icon),
        "--firebase-id-token", "override")
    requests.get.assert_not_called()
    assert api.call_args.args == ("PATCH", "https://example.com/api/dashboard/apps/existing")
    assert api.call_args.kwargs["headers"] == {"Authorization": "Bearer override"}
    file = ("icon.png", icon.read_bytes(), "image/png")
    assert api.call_args.kwargs["files"] == {
        "title": (None, "New"), "category": (None, "games"), "source": (None, ""),
        "website": (None, "https://example.com"), "iconSmall": file, "iconLarge": file,
    }


@pytest.mark.parametrize("flags", [
    ["--uuid", "unknown"], ["--app-id", "../apps"], ["--name", " "], ["--category", ""],
    ["--icon-small", "missing.png"],
])
def test_invalid_inputs_do_not_patch(api, flags):
    with pytest.raises(ToolError):
        run("--description", "New", *flags)
    api.assert_not_called()


def test_invalid_icon_prevents_partial_edit(api, tmp_path):
    icon = tmp_path / "broken.png"
    icon.write_text("not an image")
    with pytest.raises(ToolError, match="Cannot read icon"):
        run("--description", "New", "--icon-large", str(icon))
    api.assert_not_called()


def test_server_error_is_visible(api):
    api.return_value.status_code = 403
    api.return_value.json.return_value = {"error": "Developer account not linked"}
    with pytest.raises(ToolError, match="Developer account not linked"):
        run("--name", "New")


def test_no_false_success_on_unexpected_response(api):
    api.return_value.json.side_effect = ValueError()
    with pytest.raises(ToolError, match="Unexpected response"):
        run("--description", "New")


def test_timeout_does_not_retry_write(api):
    api.side_effect = requests.Timeout()
    with pytest.raises(ToolError, match="PATCH failed"):
        run("--description", "New")
    api.assert_called_once()
