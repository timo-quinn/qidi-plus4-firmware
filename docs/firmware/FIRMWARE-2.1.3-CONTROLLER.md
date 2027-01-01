# Plus4 2.1.3 Box controller compared with 2.1.1

[USB package comparison](FIRMWARE-2.1.3.md) · [Controller evidence](../../analysis/firmware/2.1.3/controller-diff.json) · [All 146 wrappers](../../analysis/firmware/2.1.3/controller-wrappers.csv)

**The controller now supplies seven more defaults while `self.initialized` is
false.** Both builds return the same 13 top-level fields once initialized.
This was the only change to application behaviour identified in the recovered
methods. The comparison found no change to how the controller loads filament,
reads RFID or operates the dryer. A separate [live Box guard review](#live-box-guard-review)
confirmed that both Box outputs still used the wrong MCU clock on 2.1.3.

## What a status client sees

`MultiColorController.__init__` sets `initialized` to false. The
`_handle_klippy_ready` handler sets it to true before it finishes looking up
adapters. The flag selects a branch inside `get_status(eventtime)`. The
returned dictionary does not expose the flag. A disconnected Box and an
uninitialized controller are different conditions.

| Status field | 2.1.1 before initialization | 2.1.3 before initialization | Source once initialized in both builds |
| --- | --- | --- | --- |
| `extruder_limit_state` | Absent | `False` | Hall filament width sensor diameter greater than 0.5 |
| `auto_init_detect` | Absent | `0` | Saved variables |
| `auto_read_rfid` | Absent | `0` | Saved variables |
| `auto_reload_detect` | Absent | `0` | Saved variables |
| `enable_box` | Absent | `0` | Saved variables |
| `load_retry_num` | Absent | `0` | Saved variables |
| `box_count` | Absent | `0` | Box adapter count |

Both fallback responses also contain empty dictionaries for `task`, `box`,
`extra` and `filament_dry_extra`, an empty list for `box_warning_info`, and
the same `operation` dictionary with `box_button_state=0`, `operate_state=0`
and `active_slot="slot16"`.

A client reading the 2.1.3 fallback can now find all 13 keys. Key presence
alone cannot establish readiness. Treat an early zero count or disabled
setting as provisional until fresh status arrives. These writes populate
the response only. They do not change saved settings or issue hardware
commands. The [2.1.1 live review](FIRMWARE-2.1.1-LIVE-REVIEW.md#exact-live-box-schemas-and-a-slot-state-distinction)
also explains why `operation.active_slot` and `box_extras.loaded_slot`
can disagree even after startup.

## Material update request

The 2.1.3 Klipper endpoint `multi_color_controller/set_filament_info`
has a type mismatch. The [controller wrapper](../../analysis/firmware/2.1.3/controller-wrappers.csv)
`MultiColorController._handle_set_filament_info` at ELF `0x66b50` calls
`web_request.get_dict` four times. The native initialiser at
`0x1024c–0x102a8` calls `PyTuple_Pack` with these arguments, resolved
using the module state offsets in the ELF debug information.

| Cached tuple | Name offset | Arguments |
| --- | --- | --- |
| 35 | `0x17d0` | `slot`, `None` |
| 36 | `0xea0` | `color`, `None` |
| 37 | `0x1990` | `vendor`, `None` |
| 38 | `0x10f8` | `filament`, `None` |

In the same package, `klippy/webhooks.py` lines 62–81 require any supplied
argument to `get_dict` to be a dictionary. Yet the handler compares the
slot with integer 16 to select the external spool, processes colour as
text and looks up a preset by vendor and filament. A scalar slot would
fail the initial type check. A JSON object cannot equal integer 16.
The G-code command has its own argument parser.

Moonraker's `components/klippy_connection.py` lines 388–396 register
non-reserved Klippy endpoints dynamically. A callback that sends no result
defaults to an empty object in Klipper and Moonraker normalises it to
`"ok"`. This static analysis does not establish that a stock request
succeeded. No printer request was made. The [independent client bridge](../../unofficial/handover/SLICER.md#import-and-label-a-spool)
uses validated scalars and updates display labels only.

## Evidence in the two binaries

The 30 December 2026 comparison used the official USB controllers.
The 2.1.1 controller also matched the retained Aliyun OTA module byte for
byte. Addresses below are ELF virtual addresses. Add `0x100000` for the
Ghidra listings. The [evidence file](../../analysis/firmware/2.1.3/controller-diff.json)
records both module hashes, each additional call site, default value,
local pseudocode line and the two branch inventories.

| `MultiColorController.get_status` | 2.1.1 | 2.1.3 |
| --- | --- | --- |
| Wrapper entry | `0x42df0` | `0x410b8` |
| Branch if the flag is false | `0x42fc8` → `0x43c6c` | `0x41290` → `0x41f34` |
| Fallback top-level keys | 6 | 13 |
| Fallback `PyDict_SetItem` calls, including three nested operation fields | 9 | 16 |
| Initialized top-level keys | 13 | 13 |

The 2.1.3 fallback allocates its outer dictionary with
`_PyDict_NewPresized(13)`. Seven new calls to `PyDict_SetItem` at
`0x4209c` through `0x42114` precede construction of `operation`. The first
value resolves to `_Py_FalseStruct` via the relocation at `0xa4f10`.
The next six use the Cython module's `__pyx_int_0` object. The distinction
between Boolean false and integer zero survives serialization.

The initialized path starts at the first Box adapter lookup, lines 26363
and 24895 of the respective exports. Through the closing brace, the two
pseudocode blocks match after numbering branch labels in first-use order
and renaming two 2.1.1 temporaries (`lVar16` to `lVar15`, `p_Var15` to
`p_Var16`). This comparison retains field names, constants and calls.

## Why the other routines changed size

The [wrapper inventory](../../analysis/firmware/2.1.3/controller-wrappers.csv)
pairs the same 146 Cython symbols. After accounting for branch labels and
relocated strings, 117 wrappers matched. The remaining 29 break down as follows.

| Wrappers | Difference | Evidence |
| ---: | --- | --- |
| 26 | Keyword argument parsing | DWARF shows that 13 wrappers gained an inline `__Pyx_GetKwValue_FASTCALL` and 13 lost one. Direct calls to the helper and its comparison routines change in opposite directions. |
| 1 | `ExternalAdapter.bite` | One additional inline `__Pyx_PyObject_GetAttrStr` replaces a helper call. The generated C call site is line 31873. |
| 1 | Module-level `load_config` | Same size. Traceback locations shift by 15 generated C lines and seven Python lines. |
| 1 | `MultiColorController.get_status` | The seven fallback writes above. |

For example, the load, unload, eject and RFID enable wrappers each grew
from 2,248 to 2,880 bytes. Each inlines a keyword lookup for `gcmd`. The
recovered handlers still parse the argument, handle a missing value and
dispatch to the corresponding adapter method. The 817 named `__pyx_k_`
literals also match by symbol and content. There is no evidence here of a
new filament sequence or a fix for the [Box clock issue](../fixes/QIDI-BOX-OUTPUT-CLOCK-GUARD.md).
The separate `box_extras.so` and the Box MCU image match 2.1.1 by SHA-256.

## Live Box guard review

**Keep the output-clock guard. Switch the motion sensor to polling and
disable automatic insertion while validating the change.** The read-only
review on 30 December 2026 covered one Plus4 upgraded from 2.1.1 with its
configuration preserved. The loaded controller matched the 2.1.3 release
hash. Klipper was ready, one Box was online and the motion sensor was
enabled. The controller's `box_warning_info` list was empty.

`hlab printer klippee box-guard-status <printer>` reported three configuration
warnings despite successful clock correction. The check flags any
`debounce_us` entry, regardless of its value. It does not detect resets.

| Live evidence | Interpretation |
| --- | --- |
| `corrected_count=2` | The guard corrected both `b_output` and `e_output` from `mcu` to the pin owner `mcu_box1` at startup. |
| `use_irq=True` on `^mcu_box1:PB0` | The motion sensor still uses the affected interrupt handler. |
| `debounce_us=50` | The same handler ignores this interval. Increasing it cannot fix the problem. |
| `reload_all_guarded=True`, `qidi_box_auto_insert=1` | The wrapper is active and the saved opt-in allows automatic insertion. |

### Output timing and motion sensing

The startup log and Moonraker's `box_output_clock_guard` object agreed on
both corrections. The installed [guard](../../qidibox-modules/box_output_clock_guard.py)
matched the repository copy. This confirms the [cross-MCU timing defect](../fixes/QIDI-BOX-OUTPUT-CLOCK-GUARD.md)
seen on [2.1.1](FIRMWARE-2.1.1-LIVE-REVIEW.md#the-output-clock-defect-remains-the-status-shim-needs-a-different-assessment).
Correcting output timestamps does not protect the Box MCU from watchdog resets.

The live MCU reported `KLP_MCU_MKS_V1_1.1.1`. The 36,280-byte
`mcu_box_to_v1_1.1.1.bin` on the host matched the image from the
[watchdog investigation](../fixes/QIDI-BOX-WATCHDOG-RESET.md#exact-firmware-identity)
by SHA-256. This review did not read back MCU flash. The installed
`filament_motion_sensor.py` and `buttons_irq.so` also matched the
[earlier drivers](../../analysis/firmware/2.1.1/matched-files.csv).
The MCU stores the requested debounce interval but never checks it in the
[PB0 interrupt path](../fixes/QIDI-BOX-WATCHDOG-RESET.md#pb0-failure-mechanism).
A sustained stream of edges can prevent the main task from servicing the watchdog.

To address both sensor warnings, set `use_irq: False` and remove
`debounce_us`. The polled driver registers the same `encoder_event`
callback (`filament_motion_sensor.py` lines 19–32). The check-only preview
for `hlab printer firmware fixes <printer> --box-motion-polling --check`
listed only the active `box.cfg` and `/home/mks/cfg_with_1` through
`cfg_with_4`. Keep the managed profile and its validation rules consistent
with those files. The profile reviewed here explicitly required IRQ mode
and 50 µs debounce, so a later deployment could undo the change.

### Automatic insertion

The installed `box_stepper.so` and `box_extras.so` matched the
[2.1.1 and 2.1.3 packages](../../analysis/firmware/2.1.3/comparison.json).
Their [2.1.1 decompilations](../../analysis/firmware/2.1.1/README.md#reproduction)
show why the controller's RFID setting alone cannot prevent lane motion.

1. In the `box_stepper` export, `runout_button_callback` checks
   `can_load_slot` and `slot_not_unload` before issuing
   `RELOAD_ALL RFID=1 FIRST=<stepper_num>` followed by `M400`
   (`decompiled.c` lines 6254–6416).
2. The [guard's command handler](../../qidibox-modules/box_output_clock_guard.py#L117-L126)
   checks the separate saved variable `qidi_box_auto_insert`. With it set
   to `0`, the guard blocks `RFID=1` and forwards manual calls. Polling
   leaves this opt-in unchanged.
3. In `box_extras`, `cmd_RELOAD_ALL` checks the print and endstop state.
   The `auto_read_rfid == 1` check gates `start_rfid_read`. The call to
   `slot_load` falls outside that branch (`decompiled.c` lines 63549–63676
   and 64478–64730). Disabling RFID reading alone can still allow lane motion.

### Limits of the reset evidence

The retained USB log showed nine transitions from the Box application to
the bootloader and back before the upgrade. The last two coincided with
explicit Klipper MCU reset commands. The cause of the other seven remains
unknown. No new Box reset appeared in the available logs after the upgrade.
No print had run on 2.1.3. The review made no changes and did not exercise
the feeder. Verify motion detection and manual loading under supervision
before [re-enabling automatic insertion](../fixes/QIDI-BOX-WATCHDOG-RESET.md#safe-isolation-procedure).

## Reproduce the comparison

1. Follow the [USB extraction steps](FIRMWARE-2.1.3.md#inputs-and-reproduction).
   Copy each `home/mks/klipper/klippy/extras/multi_color_controller.so`
   into its own version directory, `2.1.1/` or `2.1.3/`. Check the hashes
   against [comparison.json](../../analysis/firmware/2.1.3/comparison.json).
2. Use the pinned Ghidra image in [controller-diff.json](../../analysis/firmware/2.1.3/controller-diff.json)
   and the [2.1.1 headless invocation](../../analysis/firmware/2.1.1/README.md#reproduction)
   for each module. Substitute `multi_color_controller.so` for `mqtt.so`.
   Place `decompiled.c`, `disassembly.txt` and `coroutines.c` beside each
   module. Use separate projects and keep raw exports under ignored
   `artifacts/`.
3. With `pyelftools==0.33` installed, run the
   [comparison tool](../../tools/Compare-QidiController.py) from the
   repository root. The first argument is the parent of both version
   directories. The second names a new CSV for comparison.

```console
python tools/Compare-QidiController.py artifacts/vendor-firmware/2026-12-30/native/multi_color_controller artifacts/controller-wrappers.csv
```

The tool verifies the two ELF hashes and pairs each wrapper with its
Ghidra address. It numbers labels by first use, substitutes the digest
of each referenced NUL-terminated string for its address in `.rodata`,
and reports changes in DWARF inline instances. A normalized match means
the compared pseudocode matches under these rules. For the 29 differences,
inspect the helper calls and status writes separately. The direct-call
counts in the JSON use Capstone 5.0.9 with ARM64 targets resolved by ELF
symbol or procedure linkage table entry. They exclude indirect calls.

Ghidra 12.1.2 recovered 155 of 156 selected routines in each build, including
all 146 wrappers, plus both separately exported generator bodies. The Cython
module initializer `__pyx_pymod_exec_multi_color_controller` timed out at
90 seconds and again at 180 seconds with the [named exporter](../../tools/ghidra/ExportNamedDecompilation.java).
The controller class constructor and ready handler both decompiled. The
comparison cannot establish complete binary equivalence, whether a client
observes the fallback during startup, or physical Box behaviour. The static
comparison did not execute the vendor modules. The [repository notice](../../NOTICE)
covers derived evidence.
