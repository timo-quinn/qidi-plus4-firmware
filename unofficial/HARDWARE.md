# Plus4 hardware verification

This is a source checkout checklist for alpha.17. Keep the completed copy,
device identities, captures, profiles and measurements outside Git. The
package is for development. It has no OS, automatic flasher or rollback
service. Keep the working stock installation intact.

The separate [supervised handover](handover/README.md) prototype tests
host recovery with disposable services. It is outside the alpha.17 package
and requires separate review before any attended hardware trial.

## Reproduce the ARM64 check

First [build and verify the package](README.md#build-and-simulate). Run
the following from the source root with the verified output directory as
the only build context.

```sh
docker buildx build --platform linux/amd64 -f unofficial/arm64.Dockerfile \
  --output type=cacheonly artifacts/unofficial/0.1.0-alpha.17
```

The [test image](arm64.Dockerfile) fetches Ubuntu 24.04 packages and
uses QEMU in the container. The test runs offline with an ARM64 Python
interpreter, CFFI and the package's original shared library. It checks
both CoreXY directions, Z and extruder allocation. It generates cold
fan and encoder observation profiles, rejects a chamber heat request
on a passive profile and checks startup, main-to-control navigation and
idle heater-off gestures without dispatching a command.
It also checks stationary tag configuration and a frame checksum,
the dryer power-loss state and a synthetic service route. The regular simulator separately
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
| Probe and motion | [Beacon profile capture](printer/README.md#capture-a-beacon-configuration), model inversion and [simulated service travel](printer/README.md#service-geometry) | Independent measurements of probe response, offsets, homing direction, travel, Z alignment, mesh repeatability and service clearances. No automatic cutting, wiping or purging is qualified. |
| Paused jobs | File-output SD edit and direct resume refusal, supervised transfer, missing replacement, refill prompt and cancellation cleanup | Check stop latency and queued steps. Confirm the open job stays paused on refusal, cancelled overrides clear and no automatic feed or restart occurs. |
| Thermal channels | Declared pin comparison, heater target checks and simulated shutdown commands | Identify each sensor and output independently. Validate protection and shutdown on a suitable bench before thermal commissioning. Prior PID values alone cannot establish this. |
| Display | [2.1.3 event replay](screen/README.md#paired-controls-on-213) and GLOBAL initialization, speed adjustment, native pause and two-touch cancellation through a local socket | Verify actual ready, wake, page transitions, touch edges and numeric events on the panel. Verify page 53 opens, back preserves the pause, a single touch cannot cancel and confirmation applies only to the same job. Check automatic page transitions, Z and time readouts, including pause and cancellation after a slicer time update. The existing panel UI is still required. |
| Box inputs | Four-lane mapping, two thermistors, humidity, encoder and switch simulation, [stationary tag register tests](box/README.md#independent-spool-reader) | Reconcile each physical lane and polarity, the shared path and encoder counts. Check both chip selects, RF field shutdown and known tag results with a single stationary spool. Measure gaps during normal feed, retraction and re-prime before selecting a motion limit. |
| File preview | [ColPic 3 encoder and paired page 5 replay](handover/SLICER.md#panel-thumbnails) | With print starts disabled, confirm colours and aspect ratio on a dedicated 2.1.3 panel. Check a large transfer, touches during transfer, returning to the list and selecting a file without a preview. Check for missed touches, UART errors and stale artwork. |
| Box outputs | Decoded indicator, [independent fan](box/README.md#cold-fan-identification) and [retained fan](handover/README.md#retained-box-fan-checks) packets, constrained unloaded drive interface, simulated transport and dryer packets | Identify fan and LED routing, duration, physical direction and stop behavior. Compare the panel and LEDs with two future lanes empty. Verify the lane needed first takes priority. Compare path release, stable readings and manual re-arm with the prompts for transfers within one Box and across Boxes. No loaded automatic transport, native tag decoding or dryer heating is qualified. |

Keep the first display observation status-only. Do not share a UART
with the stock daemon. Record page and widget numbers, edge order,
duplicate events and whether the panel changed page before the reply.
Exclude keyboard contents, filenames, network details and credentials.
Use those observations to update the synthetic tests before expanding
the list of accepted controls.

For [sleep and wake](handover/README.md#panel-sleep-and-wake), pair a
bench display with simulated printer inputs. Record the elapsed idle time
and the order of sleep, wake, ready, page replies and finger releases.
Check that serial writes stop while asleep. Try waking from a preview,
the Box selection and a cancellation prompt. No start, feed or cancel
should be sent. Simulate runout and completion while the display sleeps.
Check that the paused job and Home appear respectively on wake.

## Evidence required to replace the simulated fixtures

| Fixture | Collect on a separate test rig | Reject if |
| --- | --- | --- |
| [Service route](printer/README.md#service-geometry) | Record the unobstructed service plane, entry, cutter approach and contact, chute, brush limits and the separate approach from the print area. | A segment crosses the build, clamp or chute boundary, or the route cannot return to entry. |
| Lane transport | Correlate lane, path, encoder, downstream switch and direction changes for each lane. Record the distance and time between transitions, with a stop and a repeat observation. | More than one path is occupied, an unexpected drive moves, or a stale input looks like a successful transfer. |
| [Insertion](handover/README.md#automatic-spool-insertion) | Measure the initial approach from lane presence, both repeat approaches from park, switch release, tip clearance and encoder gaps in both directions. Check disarm, motor release, stop latency and absence of a second start while held. | The encoder cannot see the tip in time, the tip reaches the printer inlet, an unrelated lane moves, a switch bounces or a stopped operation restarts. |
| Stationary spool | Compare material, palette and manufacturer against a known test label with one spool present. Repeat after removing it and after interrupting power. | A previous result survives a failed read, the wrong reader responds or the field remains active. |
| Dryer | Independently identify both probes, ambient sensor, heater routing and fans. Establish airflow feedback, thermal limits and independent cutoff behavior. | Airflow is inferred solely from commanded fan power, readings diverge or a fault can restore heat. |

File-output mode substitutes switch transitions, a homed position, filament
delivery, elapsed time, airflow and temperatures. A correct packet trace
can establish which messages were emitted. It cannot supply the physical
evidence above. No generated commissioning profile enables the simulated
heater output, automatic loaded drives or service travel.
