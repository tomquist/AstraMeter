---
description: Keeps the Python CT002 stack and its ESPHome C++ mirror in step: what must change on both sides, which divergences are deliberate, what the ESP32 constrains, and which tests prove parity. Use when changing CT002 or balancer behavior, adding a status field or a dashboard control, or editing the ESPHome component.
---

# CT002 parity

`esphome/components/ct002/` is a mechanical C++ mirror of the Python CT002
stack. Shared behavior lands on **both** sides in the same change;
`CONTRIBUTING.md` maps file to file.

## What is mirrored

- **Status document** — `status/serialize.py` ↔ `status_json.{h,cpp}`, plus the
  `status_snapshot` methods on `CT002` and `LoadBalancer`. Same field names and
  units. The firmware sends a deliberately reduced document: every field is
  optional, the page renders only what arrives and never substitutes 0 or "—",
  and what it omits is what the page does not render (`balancer.config`, and
  the `integrations` entries with no card). A field the page *does* render
  belongs on both sides.
- **Write path** — `ct002/controls.py` ↔ `controls.{h,cpp}`. The bounds MUST
  match, or a value one stack accepts is silently reverted by the other's next
  retained MQTT replay. That one table also feeds the MQTT command handlers and
  the Home Assistant discovery payloads, so a bound exists once per stack rather
  than once per surface. Both stacks require `Content-Type: application/json` on
  writes and compare the parsed media type, never a substring — see the
  `JSON_CONTENT_TYPE` comment in `web_guard.py` for what a substring test
  lets through. Python enforces it in `WebServer._add`, so every `POST` route
  is covered by construction; the firmware calls `controls::is_json_content_type`,
  which lives in `controls.{h,cpp}` rather than `dashboard.cpp` so a host gtest
  can drive it. Keep both there. Firmware controls are opt-in (`controls:`,
  default off) because that page has no login.

  Three divergences are deliberate — don't "restore" them. The firmware rejects
  a device write with no `value` (except the `force_rotation` button, which
  carries none), requires a JSON number where Python accepts anything `float()`
  swallows, and ignores `device_id`, having one device to write to.

  A dashboard write is mirrored onto its retained MQTT command topic so the
  broker's replay on the next reconnect agrees with it — but **only settings**.
  A button (`controls.py`'s `DEVICE_BUTTONS` ↔ `controls.cpp`'s, read through
  `is_device_button` on both) has no retained state to protect, and publishing
  a press retained fires the action a second time off our own command
  subscription and again on every reconnect. A fourth divergence follows: only
  Python also ignores a *retained* press the broker replays and clears it off
  the topic, because the firmware's `MQTTClient::subscribe` callback is handed
  `(topic, payload)` with no retain flag. It needs no such cleanup anyway,
  having never published a press.

  The device settings (`DEVICE_SETTINGS`: `active_control`,
  `peakshaving_threshold`) share one retained topic, so neither stack ever
  publishes one alone: every write — dashboard, or a single-field command from
  Home Assistant — republishes all *persisted* settings at their current value
  (`publish_device_setting` ↔ `mirror_device_setting`). A setting is persisted
  once something writes it, so one only ever configured in a file is never
  pinned on the broker. A command that already carries every persisted
  setting at its current value is left alone, which is what stops our own
  republish from looping.
- **Configuration** — permanently waived. An ESPHome device's config is compiled
  into its firmware, so there is nothing for a dashboard to write; the page hides
  its Configuration tab when the backend reports no `config_mode`.

## What only the firmware has

- **Bluetooth** — `ble_protocol.{h,cpp}` (the meters' BLE command protocol) and
  `ble_server.{h,cpp}` (the GATT service around it, the `bluetooth:` sub-block).
  The Python stack has no BLE peripheral, so there is nothing to mirror; don't
  add a Python stub. The protocol layer is std-only and held by
  `host_ble_protocol_test.cpp`; `ble_server.cpp` compiles only in the ESP32
  matrix, so compile an ESP32 config after touching it. The data it reports
  (grid power, linked batteries, CT MAC) comes from `CT002Component`'s
  existing accessors, so a change to those reaches it without a mirror. Its two
  writes into the shared component are ESPHome-only too, since only Bluetooth
  sets them: `set_phase_reversal` (the app's per-phase current-direction
  reversal, applied in `ct002.cpp`'s sensor-callback cache) and
  `set_app_mac_fallback` (the Bluetooth ID, which `app_mac()` hands
  `mqtt_insights`' App topics and the `cloud_reporting` id while `ct_mac` is
  unset; UDP still mirrors). `cloud_reporting` follows a later change of that
  id with a new handshake, where Python fixes it at startup.
- **Grid voltage and frequency inputs are ESPHome-only.** `voltage_sensor_l1`–`l3`
  and `frequency_sensor` on `ct002:` cache readings in `CT002Component`
  (`grid_voltage()` / `grid_frequency()`, fresh within `max_sensor_age`) for
  the Bluetooth diagnostics and the CT002 cloud report's `va`/`vb`/`vc`. A
  Python powermeter delivers power only, so Python's cloud report keeps
  sending `0` there; nothing to mirror until it can read voltage.

## What the firmware constrains

The dashboard is one page served by both stacks (see the `build-dashboard` skill), and
the ESP32 half sets its limits:

- It lives in flash, inside the gzipped budget `npm run check:dashboard`
  enforces.
- The HTTP handler runs on the httpd task, **not** the main loop, so it must
  never walk live state: `dashboard.cpp` builds its document in `loop()` and
  hands writes to it, both across a mutex.
- The ESP-IDF HTTP shim parses only form-encoded POST bodies into params; the
  page's JSON body arrives one of two ways. Since ESPHome 2026.7 the shim reads
  it off the socket itself and hands it over through `handleBody()` before
  `handleRequest()`, so reading the socket again finds nothing (#787). Earlier
  releases leave it unread, and `handle_control_` reads it off the raw
  `httpd_req_t`. Keep both paths, and the one JSON wire format across both
  backends rather than a second encoding for the firmware. What `handleBody()`
  buffers belongs to the request that delivered it: `handleRequest()` takes it
  before any refusal can return, and only when complete.

## Running the suite

```bash
uv run pytest tests/components/ct002/
```

ESPHome has no web server for the `host` platform, so `dashboard.cpp` builds
**only** for ESP32. Compiling is not enough: #787 compiled everywhere and failed
every control at runtime when ESPHome changed how its server hands over a POST
body. `test_dashboard_qemu.py` boots the firmware in Espressif's ESP32 QEMU and
drives the real HTTP layer (the `ct002-esp32-qemu` CI job, on the latest ESPHome
and the last one before that change). Run it yourself after touching
`dashboard.cpp` — don't leave it to CI:

```bash
esphome compile tests/components/ct002/test.dashboard-qemu.esp32-idf.yaml
ESP32_QEMU=/path/to/qemu/bin/qemu-system-xtensa uv run pytest -m esp32_qemu
```

QEMU comes from the release the CI job pins (`QEMU_URL`); its binary needs
`libslirp0`, `libsdl2-2.0-0`, `libpixman-1-0` and `libgcrypt20`, the same
packages the job installs. Boot to the first test is a few
seconds.

Everything else about the firmware is covered by `host_status_json_test.cpp` and
`host_controls_test.cpp` (wire format and write-path bounds),
`host_write_slot_test.cpp` (the httpd-task ↔ main-loop handover, with real
threads — which is why that handover lives in `write_slot.h`, free of ESPHome
deps, since the race is otherwise untestable) and `test_dashboard_e2e.py` (live
state and writes, against the compiled host binary over the `status` / `control`
test-control channel in `test_hooks.cpp`).

## Sandbox setup

All of these are obtainable — don't report a suite as skipped without trying:

- **ESPHome CLI** — `uv tool install esphome` (~2 min). Without it
  `test_shared_e2e.py` skips ~40 tests, and those are the ones that actually
  prove parity.
- **googletest** behind a TLS-intercepting proxy — `test_host_protocol.py`
  fails to build because the tarball fetch gets a 403. `git clone` does not:

  ```bash
  git clone --depth 1 -b v1.14.0 https://github.com/google/googletest.git /tmp/googletest
  cmake -S tests/components/ct002 -B /tmp/ct002_build -DCMAKE_BUILD_TYPE=Release \
        -DFETCHCONTENT_SOURCE_DIR_GOOGLETEST=/tmp/googletest
  cmake --build /tmp/ct002_build -j && (cd /tmp/ct002_build && for t in host_*_test; do ./$t; done)
  ```
- **PlatformIO** (ESPHome before 2026.7 builds with it) overrides
  `REQUESTS_CA_BUNDLE` with `certifi.where()`, so the proxy CA has to go into
  *that* bundle — PlatformIO's own penv and the Python running `esphome` both:
  `cat /root/.ccr/ca-bundle.crt >> "$(python -c 'import certifi; print(certifi.where())')"`
  for each. Append unconditionally: the proxy bundle starts with public roots,
  so a "first line already present?" check wrongly skips it. A config then
  compiles in ~2.5 min. ESPHome 2026.7+ builds with ESP-IDF directly and needs
  none of this.
