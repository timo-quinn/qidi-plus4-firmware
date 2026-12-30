# Plus4 2.1.3 vs. 2.1.1 xindi

[Firmware comparison](FIRMWARE-2.1.3.md) · [Reviewed routines](../../analysis/firmware/2.1.3/xindi-routines.csv) · [Coverage and call sites](../../analysis/firmware/2.1.3/xindi-diff.json)

The 2.1.3 host application changes how often the printer reports to QIDI
and how it handles a binding that the service no longer recognises. It also
checks for a USB disk before starting diagnostics and collects more data
when the user exports logs.

This comparison uses `/root/xindi/build/xindi` from both official Plus4 USB
packages. It describes the recovered code paths. We did not run the vendor
binaries, contact a printer or exercise any network service.

## Device reporting

| Periodic worker | 2.1.1 | 2.1.3 |
| --- | --- | --- |
| Wake interval | 43,200,000 ms (12 hours) | 1 hour |
| Account bound | Attempt after each sleep | Attempt after at least 1 hour |
| Account unbound | Attempt after each sleep | Attempt after at least 12 hours |
| Binding state changes | Read the state when reporting | Reset the elapsed time when a change is observed |
| No IP on either interface | Still reaches the report call | Skip this iteration |

Both builds start `runPeriodicReport` on a detached thread from `main`.
The new loop uses a steady clock and checks Wi-Fi before falling back
to Ethernet. A change from unbound to bound at the first hourly check
resets the clock. If the printer stays bound and has an address, the next
hourly check can send a report. The loop resets the clock again when
the synchronous call returns, without testing delivery success.

The report still sends the serial number, binding flag, MAC address, IP
address, firmware version and region to the same device status endpoint.
The periodic worker is only one of four direct callers. `json_parse`,
`parseConfigItem` and `parseMoonrakerDatabase` can also call
`QRCodeUtils::reportDevice`. The one-hour and twelve-hour intervals
therefore describe only the periodic worker.

The thread launch, worker and report routine have no visible LAN-only
guard in either build. Account binding and LAN mode are separate settings.
An unbound printer with an IP address can still reach the report call.
Actual egress depends on the running system and its network.

In the local Ghidra exports, see 2.1.1 lines 32–76 and 2.1.3 lines
38–104 for the timer. The calls in the two workers are at ELF addresses
`0x4d63b4` and `0x4e18d4`. The six request fields are visible at
2.1.3 lines 7648–7720.

## Binding loss and P2P

The 2.1.1 report error callback prints a message. Its replacement parses
a nonempty response body and reads the top-level JSON field `code` as
an integer. **Application code 40004** means that the service could not
find the binding. This branch calls `triggerClearUserInfo`. An HTTP
status alone, a timeout with no body or an unparseable response does
not meet the condition. The success callback still passes the response
to `parseAndSaveDeviceReportResponse`.

| 2.1.3 path | Effect | ELF evidence |
| --- | --- | --- |
| Report error callback | Compares the value with `0x9c44` (40004), then invokes the new handler | `0x776640–0x776690` |
| `triggerClearUserInfo` | Stops P2P, notifies `clear_user_info` observers and clears local user information | `0x72b680–0x72b6ec` |
| New observer | Uses an atomic flag to suppress repeat handling. Stops P2P, clears the user and passes four empty strings to `saveMqttConfig` | `0x728de8–0x728ecc` |
| `stopP2P` | Stops the manager and clears four stored P2P settings and the corresponding in-memory state | `0x72b74c–0x72ba64` |
| `tryStartP2PConfig` | Checks binding first. If unbound, stops the manager and returns before initialisation | `0x729fc4–0x729fe0` |
| Binding recovery | The bind-success observer resets the flag and tries P2P again. Saving a nonempty binding now does the same | `0x728da0–0x728dac`, `0x73fcd0–0x73fd00` |

The flag guards the observer only. The outer handler also calls
`clearUserInfo` directly. That routine already stopped P2P and cleared
P2P settings in 2.1.1. The new behaviour is the route from the report
error to local cleanup, including the MQTT settings. The code does not
establish that a remote account is deleted or that a printer must be
paired again after every disconnect.

### Changes at startup

In 2.1.1, `main` starts `open_update_device` and `open_bind_thread`
immediately after `mks_get_version`. In 2.1.3 those two
`pthread_create` calls are gone, reducing the count in `main` from
seven to five. Both functions remain in the binary. The multicolour
threads and the periodic reporter still start. Removing those launch
sites alone does not establish that firmware updates or binding have
been removed.

`P2P::start` is 852 bytes in both builds. Following its data reference
to the argument of `pgSetConfig` reveals changes hidden by the matching
function sizes.

| SDK setting | 2.1.1 | 2.1.3 |
| --- | ---: | ---: |
| `ForwardSpeed` | 1000000 | 0 |
| `Digest` | 0 | 1 |
| `Debug` | Absent | 0 |
| `NetCardFilterMode` | 2 | 2 |

The interface filter list is unchanged. The units and meaning of zero
for `ForwardSpeed` were not verified. The log callback now includes the
numeric SDK level and still calls `redactP2PLog`. The P2P static
initializer drops one output-stream construction and its exit handler.
The revised client version `01.02.01.03` appears in the common HTTP
headers, user agent, QR data and server-sent event callback. The older
value was `01.02.01.01`.

## USB log export

The touchscreen click handler still calls `print_log`. In 2.1.1 it ran
`check_network_log` before checking for a disk. In 2.1.3 a failed disk
check goes straight to the failure page. With a disk present it builds
a single report, logs it if the file logger is available, and flushes
the logger before copying files.

- The printer section includes the device alias and serial, MQTT status,
  LAN and binding flags, timelapse status, compiled and selected regions,
  client version and uptime. The time section uses `timedatectl` with a
  `date` fallback.
- A synchronous local Moonraker request to `/access/users/list` adds
  each returned username, account source and creation time. There are
  separate paths for errors and an empty list.
- The exporter now checks the results of creating `QD_Log` and copying
  the main printer logs. Either failure selects page `0x34`. The
  QIDILink and Wi-Fi copies remain best effort. Page `0x33` does not
  guarantee those additional files were copied.

**Review the exported files before sharing them.** Along with account
and device identifiers, the report can include the Wi-Fi network name,
local addresses, DNS servers and external network details. The
Moonraker user report belongs to log export. Those fields do not appear
in the six-field periodic device report.

### What the network report checks

The old report already checked link state, routes, DNS, MQTT and FRP.
The replacement adds DHCP lease details, compares advertised and active
DNS, lists multiple default routes and checks which interface and source
address the kernel would use. It adds P2P checks and API HTTPS and TLS
diagnostics. The old dedicated FRP connection check is absent from this
routine. Both the periodic worker and log export deserve separate
consideration on a LAN-only installation. Reading the LAN flag for the
report does not stop the network checks in `print_log`.

| Check | How to interpret the result |
| --- | --- |
| Resolver timing | A detached worker calls `getaddrinfo`. The caller waits 2 seconds for system DNS checks and 3 seconds for TCP and UDP lookups. The worker can outlive that wait. Separate per-server queries use `libresolv.so.2`. |
| DNS policy | The selected region determines the expected pair. CN uses `223.5.5.5` and `119.29.29.29`. Other regions use `1.1.1.1` and `8.8.8.8`. Both strings must appear in the joined resolver list. Extra entries and order are ignored. |
| UDP | The check can report success when it receives no rejection. That does not confirm a reply from the peer. |
| Service checks | The report checks MQTT TLS and API HTTPS, with separate OpenSSL verification and explicit skip paths. These checks alone establish no change in normal MQTT delivery. |
| Time | The API response's HTTP Date is compared with the local clock. An absolute difference greater than 300 seconds gives `DRIFT`. Failed requests or parsing can yield `SKIP`. No clock adjustment occurs here. |
| Overall | A failed gateway, internet, DNS, MQTT TLS or API HTTPS result, or clock drift, produces `FAIL`. Internet and DNS must be OK for `OK`, with gateway and service checks OK or skipped. Other cases give `PARTIAL`. DNS policy mismatch alone does not force failure. |

The [DHCP hook](FIRMWARE-2.1.3.md#dns-and-installer-behavior) shipped in
the USB package applies the GLOBAL policy. The region-dependent check
in `xindi` diagnoses the resulting settings. The hook writes them.

## Coverage and limits

The 2.1.1 OTA and USB copies of `xindi` differ despite having the same
file size. The USB versions already share the regional behaviour in
`main` and `get_delay` that differs from the OTA sample. Using the
[USB package hashes](../../analysis/firmware/2.1.3/comparison.json)
avoids counting that change twice.

| Ghidra coverage | 2.1.1 | 2.1.3 |
| --- | ---: | ---: |
| Nonempty function symbols in `.text` | 32,383 | 33,103 |
| Distinct entry addresses | 26,248 | 26,847 |
| First pass succeeded | 26,244 | 26,843 |
| Additional successes with auto-analysis disabled | 4 | 4 |

Ghidra initially reported overlapping inputs for four Boost socket
helpers per build. The second pass recovered all eight. Ghidra also
warned about exception ranges and inferred types. For the changed paths
we checked branch conditions, call destinations and constants against
ARM64 instructions. Decompiled C remains an approximation.

The tool groups aliases at each address, uses the first sorted symbol
and disambiguates repeated names in address order. It pairs 26,134
entries. Another 713 appear only in 2.1.3 and 114 only in 2.1.1.
Those counts include compiler helpers, templates and linker stubs.
The [CSV](../../analysis/firmware/2.1.3/xindi-routines.csv) lists 54
reviewed entries, including all 11 resized pairs.

Of 26,123 equal-size pairs, 14,186 match byte for byte. The direct
`BL` call-site offsets and resolved targets match across the equal-size
pairs. Four pairs differ in a scan of adjacent `ADRP` and `ADD`
references to printable ASCII strings in `.rodata`. These checks miss
indirect calls, other addressing modes and non-ASCII data. They serve
to locate changes and cannot prove behavioural equivalence.

## Reproduction

1. Follow the [USB extraction steps](FIRMWARE-2.1.3.md#inputs-and-reproduction).
   Place each `root/xindi/build/xindi` under `artifacts/xindi/2.1.1/`
   or `artifacts/xindi/2.1.3/` as `xindi`. Use Python 3.10 or later
   with `pyelftools==0.33` and LLVM's `llvm-cxxfilt` on the path.
   This run used LLVM 23.1.6.
2. Generate the address lists with the [comparison tool](../../tools/Compare-QidiXindi.py).
   The tool checks the executable hashes before processing them.

```console
python tools/Compare-QidiXindi.py artifacts/xindi --prepare
```

3. Use Ghidra 12.1.2 with the [pinned image](../../analysis/firmware/2.1.1/provenance.json).
   Run this command for each version in a separate temporary project.
   Map its directory to `/input`, a writable export directory to
   `/output` and [the exporter directory](../../tools/ghidra) to
   `/scripts`. Keep the exports with their corresponding version.

```sh
/ghidra/support/analyzeHeadless /tmp qidi_xindi -import /input/xindi \
  -analysisTimeoutPerFile 420 -max-cpu 4 -scriptPath /scripts \
  -postScript ExportXindi.java /input/addresses.txt /output/decompiled.c -deleteProject
```

4. Run `python tools/Compare-QidiXindi.py artifacts/xindi --retry`.
   Repeat the headless command with `-noanalysis` in place of
   `-analysisTimeoutPerFile 420`, using `retry-addresses.txt` and
   `retry.c` as the two script arguments. Put both C files beside
   each executable.
5. Run `python tools/Compare-QidiXindi.py artifacts/xindi --out artifacts/xindi/review`.
   Compare the CSV and JSON with the [published evidence](../../analysis/firmware/2.1.3/xindi-diff.json).
   Line numbers are one-based in the export named in each CSV row. Add
   `0x100000` to ELF addresses for these Ghidra projects. Use the ELF
   addresses if a different tool version changes the lines.

The [repository notice](../../NOTICE) covers derived analysis. Raw
exports and binaries stay under ignored `artifacts/`.
