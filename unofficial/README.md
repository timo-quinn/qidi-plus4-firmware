# Plus4 Unofficial 0.1.0-alpha.2

[Firmware index](../docs/firmware/README.md) · [Builder](plus4_firmware.py) · [Tests](tests/test_plus4_firmware.py) · [Board settings](configs/README.md)

Plus4 Unofficial is an experimental, headless ARM64 package for the Plus4
X-7 V1.0 reference hardware. It builds the host helper, both Klipper
applications and both Katapult bootloaders from upstream source. The
build needs no QIDI firmware download, printer backup or vendor binary.

**For inspection only. Do not install or flash this alpha.** The mainboard
Katapult image is experimental. Boot, printing and recovery on physical
hardware remain unverified.

## Package contents

The builder fetches pinned commits of [Klipper](https://github.com/Klipper3d/klipper),
[Moonraker](https://github.com/Arksine/moonraker) and
[Katapult](https://github.com/Arksine/katapult). The Debian package stages
their sources and licenses, Klipper's compiled ARM64 helper, the four
controller images and the matching [build configurations](configs/README.md)
under `/usr/share/plus4-unofficial/`. The `recipe/` directory preserves the
`unofficial/` source layout, so the same build commands work from the
extracted recipe with network access.

| Controller | Katapult start | Reserved space | Klipper start |
| --- | --- | --- | --- |
| Mainboard STM32F401 | `0x08000000` | 32 KiB | `0x08008000` |
| Toolhead STM32F103 | `0x08000000` | 8 KiB | `0x08002000` |

The [existing migration procedure](../docs/migration/MAINLINE-MIGRATION.md)
retains QIDI's resident mainboard bootloader. This independent build
provides Katapult for that region. The migration procedure does not
validate replacing the resident bootloader.

The [smoke test configuration](configs/smoke-test-printer.cfg)
describes the two UART connections with `kinematics: none` and no motion
or heater pins. A host OS, printing profile, QIDI Box integration and stock
touchscreen support are outside this alpha. The package does not install
runtime dependencies, activate services, migrate existing configuration
or flash controllers.

## Development

Maintain the builder, tests and documentation here. The `configs/` directory
holds the board settings and inert smoke test shared with the migration CLI.
Run `python -m pytest -q unofficial/tests` from the repository root after
installing the [test dependencies](../requirements-test.txt).

## Build and verify

Use an x86-64 Ubuntu 24.04 build machine with network access to GitHub.
Run the following commands from the repository root.

```sh
sudo apt-get update
sudo apt-get install --no-install-recommends \
  git make gcc-arm-none-eabi binutils-arm-none-eabi libnewlib-arm-none-eabi \
  gcc-aarch64-linux-gnu libc6-dev-arm64-cross dpkg-dev python3
python3 -m unofficial.plus4_firmware build
python3 -m unofficial.plus4_firmware verify
```

The default output directory is `artifacts/unofficial/0.1.0-alpha.2/`.
For a separate build, pass the same `--out DIRECTORY` to both commands.
The three release files are `plus4-unofficial-0.1.0-alpha.2-arm64.deb`,
`manifest.json` and `SHA256SUMS`.

The builder refuses to overwrite a previous build. Verification checks
the resolved board configurations during compilation, then inspects the
image sizes, stack pointers, reset vectors and ARM64 helper. It checks
the source revisions recorded in the bundled Git archives and compares
the staged host files with those archives. Unexpected files or Debian
maintainer scripts fail verification. The manifest lists the source
commits and SHA-256 hashes for each packaged file.

To check the files and inspect package contents without installing anything,
run these commands inside the output directory or the unpacked Actions artifact.

```sh
sha256sum -c SHA256SUMS
dpkg-deb --contents plus4-unofficial-0.1.0-alpha.2-arm64.deb
```

## GitHub builds

The [firmware workflow](../.github/workflows/plus4-firmware.yml) builds
and verifies the package on pull requests, pushes to `main` and manual runs.
The workflow makes the verified files available as an Actions artifact.
Only pushing a version tag matching the builder, such as
`plus4-v0.1.0-alpha.2`, triggers publication as a GitHub prerelease.
The release job rechecks the downloaded artifact's checksums and attaches
the same three files. A successful build verifies package contents only.
