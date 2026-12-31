# Plus4 hardware verification

This is a source checkout checklist for alpha.10. Keep the completed copy,
device identities, captures, profiles and measurements outside Git. The
package is for development. It has no OS, automatic flasher or rollback
service. Keep the working stock installation intact.

## Reproduce the ARM64 check

First [build and verify the package](README.md#build-and-simulate). Run
the following from the source root with the verified output directory as
the only build context.

```sh
docker buildx build --platform linux/amd64 -f unofficial/arm64.Dockerfile \
  --output type=cacheonly artifacts/unofficial/0.1.0-alpha.10
```

The [test image](arm64.Dockerfile) fetches Ubuntu 24.04 packages and
uses QEMU in the container. The test runs offline with an ARM64 Python
interpreter, CFFI and the package's original shared library. It checks
both CoreXY directions, Z and extruder allocation. It generates cold
fan and encoder observation profiles, rejects a chamber heat request
on a passive profile and checks the main and control pages. The regular simulator separately
rebuilds the helper for its own CPU and exercises virtual SD playback.
Neither check measures real-time behavior.

## Record evidence on an isolated bench

Record the package checksum, board revisions, probe and fan layout,
display resource version, Box count, expected result and actual result.
Mark missing evidence as unknown. Keep observations of the stock host
separate from results with independent controllers.

| Area | Available evidence | Physical checks still needed |
| --- | --- | --- |
| Host | ARM64 library check and Python 3.12 emulation | Separate boot medium, tested restoration, runtime dependencies, serial ownership and recovery on the target board. The Python 3.10+ tools cannot run in the stock Python 3.7 environment. |
| Mainboard and toolhead | Cross-built applications, bootloaders and matching protocol dictionaries | Verify controller identities, flash layout and recovery on spare hardware. Verify both UARTs, reset behavior and sensor readings before considering active tests. |
| Probe and motion | [Beacon profile capture](printer/README.md#capture-a-beacon-configuration), model inversion and motion calculations | Independent measurements of probe response, offsets, homing direction, travel, Z alignment, mesh repeatability and service clearances. No automatic cutting, wiping or purging is qualified. |
| Thermal channels | Declared pin comparison, heater target checks and simulated shutdown commands | Identify each sensor and output independently. Validate protection and shutdown on a suitable bench before thermal commissioning. Prior PID values alone cannot establish this. |
| Display | [2.1.3 event replay](screen/README.md#paired-controls-on-213) and native pause through a local socket | Verify actual ready, wake, page transitions, touch edges and numeric events on the panel. Verify one gesture produces one action and a paused job stays paused. The existing panel UI is still required. |
| Box inputs | Four-lane mapping, two thermistors, humidity, encoder and switch simulation | Reconcile each physical lane and polarity, the shared path and encoder counts. Measure gaps during normal feed, retraction and re-prime before selecting a motion limit. |
| Box outputs | Decoded indicator and [cold fan](box/README.md#cold-fan-identification) packets, constrained unloaded drive interface | Identify fan and LED routing, duration, physical direction and stop behavior. No loaded automatic transport, native tag decoding or dryer heating is qualified. |

Keep the first display observation status-only. Do not share a UART
with the stock daemon. Record page and widget numbers, edge order,
duplicate events and whether the panel changed page before the reply.
Exclude keyboard contents, filenames, network details and credentials.
Use those observations to update the synthetic tests before expanding
the list of accepted controls.
