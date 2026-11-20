# Plus4 2.1.1: installed-printer follow-up

[Earlier static analysis](FIRMWARE-2.1.1.md) · [Fuller file comparison](FIRMWARE-2.1.1-INSTALLED-FILES.md) · [Sanitized runtime evidence](../../analysis/firmware/2.1.1/live-runtime-summary.json)

The **20 November 2026** review inspected the upgraded printer while ready and
idle, with its original screen connected and the screen service running.
It adds live status, command-registration and compatibility evidence to the
earlier static report. It found no unexplained divergence from the reviewed
payload, but it did identify an unresolved clock defect, an apparently obsolete
status-shim dependency, and status fields that clients must keep distinct.

## Installed files and actual operating configuration

Of the 1,165 regular payload paths, **1,158 now match the 2.1.1 payload exactly**.
The other seven match the pre-upgrade copies that hlab deliberately preserved:
`printer.cfg`, `gcode_macro.cfg`, `moonraker.conf`, `box.cfg`, `box1.cfg`,
`cfg_with_1` and `scripts/plr/plr.sh`. There are no unexplained differences in
this set. This verifies supplied paths, rather than every file on the printer.
[Live file checks](../../analysis/firmware/2.1.1/live-runtime-summary.json)

In particular, the active printer and G-code macro files remain byte-identical
to their immediate pre-upgrade copies. The upgrade therefore did not install
the vendor's default homing, print-start/end, wiping or purge macros on this
machine. This resolves what actually changed here; it does not establish a
clean vendor-to-vendor 1.8.2/2.1.1 macro diff. The retained PLR wrapper also
matters: the payload still contains QIDI's legacy recovery builder, rather than
this repository's hardened implementation.
[Preserved-file evidence](../../analysis/firmware/2.1.1/live-runtime-summary.json) · [PLR comparison](FIRMWARE-2.1.1-INSTALLED-FILES.md#two-extra-differences-come-from-local-customization)

The fuller pre-upgrade backup confirms that Fluidd v1.30.4, the supplied Python
environment files and AIC wireless files already matched the payload before
installation. Those were previously uncaptured comparison paths, rather than
newly discovered software upgrades.
[File comparison](FIRMWARE-2.1.1-INSTALLED-FILES.md#components-now-confirmed-already-present)

## The output-clock defect remains; the status shim needs a different assessment

The installed `box_output_clock_guard` reports **two corrections** under the
new `box_extras.so`: both `b_output` and `e_output` originally referenced
primary `mcu`, although their pins belong to `mcu_box1`. It changed each
reference to the owning MCU and reports `reload_all_guarded: true`. This is
direct initialization evidence that the cross-MCU reference defect survives
2.1.1. It does not require or constitute an output actuation test.
[Guard status](../../analysis/firmware/2.1.1/live-runtime-summary.json) · [Guard mechanism](../fixes/QIDI-BOX-OUTPUT-CLOCK-GUARD.md)

`box_status_compat` also reports `corrected`, showing that the native
`ToolChange.is_tool_change` property is still absent when the shim loads.
However, that is **not evidence that the rewritten controller still needs the
shim**. The old controller's recovered code reads this property; the new
controller binary contains neither `is_tool_change` nor `tool_change`, and
its recovered routines contain no matching attribute reference. The former
consumer appears to have been removed by the rewrite. This is a new distinction
from the 1.8.2 failure, not proof that QIDI implemented the missing property.
[Old consumer](../../analysis/components/1.8.2/klipper/multi_color_controller/decompiled.c#L103711) · [Literal counts and live shim status](../../analysis/firmware/2.1.1/live-runtime-summary.json)

The shim was left installed. Its removal and a fresh startup without it were
not tested, so continued necessity should be recorded as unproven rather than
claiming either a remaining status failure or a validated removal procedure.
[Existing shim behaviour](../fixes/QIDI-BOX-STATUS-COMPAT.md)

## Exact live Box schemas and a slot-state distinction

| Object/field | Idle observation | Client implication |
| --- | --- | --- |
| `multi_color_controller.box` | Dictionary with 441 flattened fields, including `box0_*` through `box3_*` | Do not parse this as the nested BoxExtras structure. |
| `multi_color_controller.task` | `{}` | An idle sample does not establish active-flow task fields. |
| `multi_color_controller.operation.active_slot` | `slot16` | This adapter operation value is not interchangeable with loaded-slot state. |
| `box_extras.boxes` | Four nested records; `is_online` values `[1, 0, 0, 0]` | Array length is not the number of physically connected Boxes. |
| `box_extras.loaded_slot` and `last_load_slot` | Both `slot1` | These are a separate status source from `operation.active_slot`. |
| Saved `slot_sync` / `extrude_state` | `slot1` / `1` | Saved legacy mapping agrees with BoxExtras in this sample. |

[Captured schemas and values](../../analysis/firmware/2.1.1/live-runtime-summary.json)

The slot disagreement is reproducible in idle status and should be preserved
by an integration instead of silently selecting one field as the universal
current tool. The recovered `BaseAdapter.get_operation_status` reads its own
`active_slot` attribute, and `disable_active_slot` assigns `slot16`; it does not
read BoxExtras' `loaded_slot` in that getter. This supports separate operation
and loaded-filament state. It does not establish a failed physical load, or
prove how the two states synchronize during a new operation.
[Named adapter API](../../analysis/firmware/2.1.1/native-api-diff.json) · [Runtime sample](../../analysis/firmware/2.1.1/live-runtime-summary.json)

The active motion-sensor configuration still uses `use_irq=True` and
`debounce_us=50`, as did both compared templates. This upgrade did not apply the
separate polling mitigation. Its presence is configuration evidence, rather
than a reproduced watchdog failure on 2.1.1.
[Sensor configuration](../../analysis/firmware/2.1.1/live-runtime-summary.json) · [Existing watchdog investigation](../fixes/QIDI-BOX-WATCHDOG-RESET.md)

## Registration and local transport are now observed

The live `gcode.commands` status contains **360 commands**, while
`/printer/gcode/help` lists only **272**. Klipper deliberately reports help text
for a subset of registered handlers, so help output alone cannot establish
that a command disappeared. The source's `get_status`, `_build_status_commands`
and `get_command_help` implementations make that distinction explicit.
[Captured counts and command checks](../../analysis/firmware/2.1.1/live-runtime-summary.json) · [Unchanged G-code source hash](../../analysis/firmware/2.1.1/matched-files.csv)

The controller's old `MULTI_COLOR_LOAD`, `MULTI_COLOR_UNLOAD`,
`MULTI_COLOR_SWAP`, `QUERY_MULTI_COLOR`, `QUERY_SAVE_VARIABLES` and
`USER_CONFIRM_CONTINUE` are absent from the full registry. The new control/flow
commands are present, alongside retained `EXTRUDER_LOAD`, `EXTRUDER_UNLOAD`,
`BOX_PRINT_START`, `INIT_MAPPING_VALUE` and `TOOL_CHANGE_START/END`.
`RFID_READ` and `READ_RFID` both exist; a recovered method named
`cmd_SLOT_RFID_READ` does not imply a registered command called `SLOT_RFID_READ`.
A limited scan of active macros found no literal calls to the removed commands;
this does not validate dynamic Jinja-generated calls or physical sequences.
[Full-registry checks](../../analysis/firmware/2.1.1/live-runtime-summary.json)

Klipper's read-only `list_endpoints` reply confirms registration of
`multi_color_controller/set_filament_info` and
`multi_color_controller/flow_stop`. Neither mutating endpoint was invoked.
Their HTTP bridging remains supported by the readable Moonraker connection
code; this review does not substitute a POST operation test for discovery.
[Endpoint list](../../analysis/firmware/2.1.1/live-runtime-summary.json) · [Original endpoint analysis](FIRMWARE-2.1.1.md#local-moonraker-and-agent-integration)

A six-second local WebSocket subscription returned Box/controller/print status
and subsequent **`notify_status_update`** notifications. The same connection
also received **`notify_proc_stat_update`**, whose `config_items` included all
six new user/MQTT/P2P defaults described by the static report. Configuration
values were excluded from the evidence. The new
`notify_moonraker_status_update` was not observed during this short local
sample; it must not be assumed to replace ordinary LAN notifications.
[Sanitized WebSocket observation](../../analysis/firmware/2.1.1/live-runtime-summary.json)

## Health and boundaries

The installed version reports SOC `V2.1.1` and UI `V211`; Klipper still reports
`v0.12.0-65-g96ab9069-dirty`, and Moonraker
`v0.8.0-379-g346a3d7-dirty`. The three stock MCU version reports remain the
previous toolhead/mainboard builds and Box `KLP_MCU_MKS_V1_1.1.1`; these are
runtime version reports, not new flash readbacks. Klipper, Moonraker and the
screen service are running with zero systemd restarts. Moonraker reports no
failed components or warnings, and the sampled recent Klippy log tail contains
no attribute errors, unknown commands, timing shutdowns or tracebacks.
[Version and health evidence](../../analysis/firmware/2.1.1/live-runtime-summary.json)

The screen's normal home page and live temperatures were also confirmed by
the owner after enabling its previously disabled host service. Service
enablement was an explicit local action, not an inferred vendor release change.
Similarly, the installation preserved custom configuration and mitigations;
it is not a clean factory-default 2.1.1 runtime.

This review sent HTTP GET queries, a read-only Klipper endpoint-list request
and temporary WebSocket subscriptions. It did not alter configuration, restart
services, move axes, heat, load/unload filament, trigger RFID movement, simulate
runout, start a print, or exercise cloud/P2P operation. Those remain the limits
on physical and behavioural conclusions.

## Reproducing the read-only checks

Use the retained upgrade manifest to identify preserved paths, and compare
SHA-256 hashes for the public payload inventory against the installed regular
files. Query `/printer/info`, `/server/info`, `/printer/objects/list` and
`/printer/objects/query` for `gcode`, `multi_color_controller`, `box_extras`,
the two compatibility extras, `save_variables`, the configured MCUs and the
active `configfile` object. Retain only schema, the specific nonsecret state
fields described above and preservation booleans; do not publish configuration
contents or general database values. Send `list_endpoints` through Klipper's
Unix socket and a temporary `printer.objects.subscribe` request through local
Moonraker `/websocket`, without calling any operation endpoints. The evidence
records the six-second observation window. Binary literal counts can be
reproduced with `bytes.count()` on the two hash-pinned controller files.
