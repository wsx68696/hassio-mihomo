# Repository Guidelines

## Project layout

- `mihomo/` is the Home Assistant OS (HAOS) amd64 app. `config.json` is the Supervisor manifest, `run.py` is the container entry point, and `setup.html` is the configuration UI.
- `install.sh` runs on the HAOS host and imports the packaged app through Supervisor. `scripts/` fetches verified inputs, runs integration checks, packages the installer, and handles publication. `sources.lock.json` pins upstream inputs.
- `tests/` contains Python `unittest` suites and shared fixtures. User-facing installation guidance lives in `README.md`, and app configuration guidance lives in `mihomo/DOCS.md`.

## Local checks

Run the relevant CI checks from the repository root. Python 3.13 and PyYAML 6.0.3 match the app image.

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q mihomo scripts tests tools
sh -n install.sh
```

For TUN, networking, or host installer changes, follow the setup in `.github/workflows/build.yml`. `scripts/test_network.py` uses the built amd64 image and isolated Docker networking. `scripts/test_vm.py` uses QEMU and the verified official HAOS OVA and OTA.

## Change conventions

- Match the surrounding Python style and keep `install.sh` compatible with POSIX `sh`. Add regression cases to the corresponding `tests/test_*.py` suite when needed.
- Preserve Supervisor protection mode and AppArmor. Limit TUN and nftables cleanup to app-owned resources and keep LAN, Docker, and device discovery traffic direct.
- Preserve settings in `/data` across reinstalls and updates. Validate candidate configuration and runtime assets before activation and preserve the last working state on failure.

## Releases

Keep `version` in `mihomo/config.json` and `INSTALLER_VERSION` in `install.sh` in sync when preparing an app release. Treat published versions as immutable. The `main` workflow validates the build and checks anonymous access to the matching GHCR image before publishing the installer release.
