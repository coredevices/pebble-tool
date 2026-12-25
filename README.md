# Pebble Tool

The command-line tool for the Pebble SDK.

## About

The Pebble SDK now runs in Python 3. This includes:
1. The command-line tool to build and install apps and watchfaces (this repository).
2. The SDK code in PebbleOS (https://github.com/coredevices/PebbleOS/tree/main/sdk). This isn't fully working yet, so pebble-tool currently uses a patched version of the existing SDK core (version 4.3) that has been modified for Python 3.
3. pypkjs (https://github.com/coredevices/pypkjs), which allows PebbleKitJS code to run in the QEMU emulator.

Previously, the Pebble SDK was installed by downloading a tar file containing pebble-tool, the toolchain, and executables for PebbleOS QEMU and pebble-tool. Users had to decide where to extract the file, add the binaries to their PATH, and configure a virtualenv.

Now, pebble-tool is a standalone command-line tool that can be installed through pip/uv. The toolchain (arm-none-eabi) and QEMU binary are no longer bundled, but instead installed when `pebble sdk install` is run.

## Installation

Instructions are at https://developer.repebble.com/sdk

It's super simple: install a few platform-specific dependencies, then install pebble-tool via `uv`.

For developers of `pebble-tool`, use:
```sh
uv run pebble.py
```

## Update an existing appstore listing

Run `pebble login`, then run these commands from your project directory.

```sh
pebble app-update
pebble app-update --description "New listing text"
pebble app-update --name "My app" --category tools --icon-small small.png --icon-large large.png
```

With no edits, the command prints the listing as JSON. Changes take effect immediately
without building or uploading a release. Only supplied fields change. Use `--website ""`
or `--source ""` to clear a link. Categories apply to watchapps only.

Outside a project, pass `--uuid` with the project UUID or `--app-id` with the ID from
the appstore URL. For automation, set `PEBBLE_FIREBASE_ID_TOKEN` to a Firebase ID token
for the linked developer. GitHub Actions OIDC tokens cannot update listings.

## Touch input on Emery

Start a managed Emery emulator with a touch-enabled SDK first. These commands
press the center of the screen and swipe upward, respectively.

```sh
pebble emu-touch --emulator emery 100 114
pebble emu-swipe --emulator emery 100 200 100 25 --duration 350
```

Coordinates are watch pixels from the top left. X increases to the right
(0–199) and Y increases downward (0–227). A swipe takes two distinct
points in start-to-end order. Both commands release automatically.
Use `--duration` for a hold or swipe of 1–10000 milliseconds. Defaults
are 80 ms for a touch and 300 ms for a swipe.

Both commands require `--emulator emery` and leave the running app, VNC and
sunlight settings intact. Use `--sdk VERSION` to select among running Emery
instances. Touch requires a private QMP Unix socket on a POSIX host. If the
emulator predates this feature, restart it once when ready to enable touch.
Keep using `emu-tap` for accelerometer taps.

## Testing
Test coverage can be run locally with:
```sh
uv run pytest
```

## Troubleshooting

If you run into issues, try uninstalling and re-installing. You can remove the latest SDK with
```shell
pebble sdk uninstall 4.4
```

You can also delete pebble-tool's entire data directory, located at ~/.pebble-sdk on Linux and ~/Library/Application Support/Pebble SDK on Mac.
