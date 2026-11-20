# QIDI Box status compatibility

For copy-and-paste installation steps, use the
[log-space and Box status installation guide](INSTALL-LOG-AND-BOX-FIXES.md#3-fix-the-qidi-box-is_tool_change-error).

QIDI1's stock 1.8.2 `multi_color_controller.so` reads
`box_extras.tool_change.is_tool_change`. Its installed `box_extras.so` does not
provide that attribute, although its native `TOOL_CHANGE_START` and
`TOOL_CHANGE_END` handlers already maintain the saved `is_tool_change` flag.
The result is a recurring adapter exception and incomplete Box status.

For **2.1.1**, distinguish that old consumer failure from a shim still reporting
`corrected`. The rewritten controller no longer references `tool_change` or
`is_tool_change` in the inspected binary/recovered routines, even though the
native property is still absent. Continued need for this shim on that new
status path is therefore unproven. The
[live follow-up](../firmware/FIRMWARE-2.1.1-LIVE-REVIEW.md#the-output-clock-defect-remains-the-status-shim-needs-a-different-assessment)
records the evidence; removal and a fresh unshimmed startup were not tested.

[`box_status_compat.py`](../../qidibox-modules/box_status_compat.py) adds the
missing read-only property at `klippy:connect`. It reads the current saved flag
on every access, including changes made by native commands and macros. It
does not replace the compiled modules, register command wrappers, move motors,
write saved variables, or change heater control. Existing implementations of
the attribute are retained. If `box_extras` is absent, the overlay reports
`inactive-no-box` and permits startup. QIDI's `box_detect` can temporarily omit
the Box configuration while detecting hardware and arranging another Klipper
start; treating that state as fatal prevents its recovery cycle. The overlay
does not force-load the Box or edit `box.cfg`. When the Box is loaded, missing
or incompatible prerequisite APIs still stop configuration loading with an
explicit error.

Back up the managed configuration and any existing module before installation.
Copy the extra to `~/klipper/klippy/extras/box_status_compat.py`, then add this
section after the Box configuration through the normal managed-config path:

```ini
[box_status_compat]
```

Reload Klipper while idle. For a changed Python module, restart the Klipper
host service so it cannot reuse an old import. Check that Klipper is ready,
the `box_status_compat` object reports `corrected` or `already-provided` when
the Box is configured (or `inactive-no-box` when it is absent), and
`multi_color_controller.operation.error` no longer reports the compatibility
exception. Retain the original native `BOX_PRINT_START`, `INIT_MAPPING_VALUE`
and `TRY_RESUME_PRINT` commands; replacing the whole Box module with an older
source build would remove those commands.

Removal is the reverse: remove the managed section, remove or restore the extra,
and restart Klipper while idle. This corrects a status API mismatch; it is not
a fix or test for MCU timing, USB stability, or physical filament handling.
