# Clinic Agent — desktop shell (Tauri 2)

The dashboard SPA (`apps/dashboard`) as a real desktop app, **Windows
first**, with an offline store and a sync engine. The frontend is the
dashboard's production build — the UI is not forked, copied, or restyled:
`tauri.conf.json` points `frontendDist` at `../../dashboard/dist`
(relative to `src-tauri`) and the build script builds the dashboard first.

- App name: **Clinic Agent / وكيل العيادة** (generic — the clinic's own
  name is shown inside the dashboard from the session, as on the web).
- Stack: Tauri 2 + Rust. SQLite via `rusqlite` (bundled) — no
  `tauri-plugin-sql`, no extra runtime. HTTP via blocking `reqwest`
  (rustls, no OpenSSL needed). No tokio in the app itself.

## Layout

```
apps/desktop/
  build-desktop.sh          # build dashboard dist, then `cargo tauri build`
  src-tauri/
    Cargo.toml              # package `clinic-agent-desktop`
    tauri.conf.json         # frontendDist ../dashboard/dist (NSIS config kept, unused by CI)
    build.rs
    icons/                  # generated app icons (teal check)
    src/
      main.rs               # Tauri builder, opens clinic.db in app-data dir
      lib.rs                # store + sync + commands (also the test surface)
      store.rs              # SQLite schema + CRUD + outbox + conflicts
      sync.rs               # sync engine (Transport trait, RealTransport)
      commands.rs           # the Tauri commands the dashboard calls
    tests/
      sync_engine.rs        # end-to-end: queue -> reconnect -> server state
```

## Offline store (`store.rs`)

SQLite file `clinic.db` in the OS app-data dir
(`%APPDATA%\com.clinicagent.desktop\clinic.db` on Windows). Tables mirror
the server shapes in `services/backend/API-CONTRACT.md`:

| table | content |
|---|---|
| `clinics` | the clinic row (services + doctors embedded, as the API returns them) |
| `appointments` | full appointment rows, indexed by clinic + `starts_at` |
| `patients` | registry rows, indexed by clinic + phone |
| `services`, `doctors` | catalog rows from the clinic payload |
| `conversations`, `messages` | inbox threads + history |
| `meta` | sync state (`last_sync_at`, `wm:<resource>` watermarks, `clinic_id`, cached `cached_session` / `cached_agent_config` / `cached_reports`) |
| `outbox` | local writes waiting for a connection, in insertion order |
| `conflicts` | server-wins cases the user must be told about |

Rows keep the full server JSON in `payload` plus the columns the offline
reads filter on. `pending = 1` means "changed locally, not yet pushed".
No credential is ever stored: the Bearer <redacted> is passed per sync call
from the dashboard (localStorage) and lives only in memory.

## Sync engine (`sync.rs`)

One order, always: **push the outbox first (oldest first), then pull**.

- **Push.** Each outbox row carries an `idempotency_key` (generated when
  the local write was made). Creates/re-schedules send it, and the server
  answers a retry with the already-created row (contract), so a crash
  between "server created it" and "outbox marked done" can never
  double-book. Plain PATCHes are idempotent by nature. A network error
  stops the push — the rest stays pending, in order, for the next run.
  A 409 (slot taken / duplicate) is a conflict, not a retry: the row is
  parked as failed and a conflict is recorded. Other 4xx (422, 403, 404)
  are parked as failed with the reason — retrying them cannot help.
  A create that succeeds comes back with the **server's id**, so the
  local client-UUID row is replaced and any later pending outbox rows
  referencing the old id are remapped to the server id.
- **Pull.** First tries `GET /api/sync/delta?since=<last_sync_at>`
  (changed rows + deleted ids). When the server answers 404/405 the
  endpoint does not exist yet, and the engine falls back to full-list
  pulls of the endpoints that exist today: clinic (services/doctors),
  appointments (30 days back + 90 ahead), conversations (+ messages for
  threads changed since the watermark, and the 10 most recent on first
  sync), patients, agent config, reports (cached blobs, best effort).
  Rows are upserted only when the server copy is newer than the local
  one; the watermark (`wm:<resource>` + `last_sync_at`) advances only
  after a clean pull.
- **Conflict rule — server wins, user told.** If the server changed a row
  we also changed offline (`pending = 1` and server `updated_at` newer),
  the server row overwrites the local one, the pending outbox rows for
  that resource are superseded, and a `conflicts` row is recorded
  (Arabic summary). The status pill shows the conflict count and the
  user acknowledges it; nothing is ever silently overwritten.
- **Offline is a report, not an error.** A failed session call returns
  `SyncReport { online: false, ... }` — the dashboard keeps working from
  the local store.

## What works offline, and what honestly does not

Works offline (served from the local store, writes queued):

- Calendar + appointments for the day, booking requests, patient list,
  inbox threads + message history, services/doctors, clinic + agent
  settings (read), reports (last synced snapshot).
- Manual bookings, appointment status changes, reschedules, patient
  notes, staff replies, bot pause/resume, clinic + agent settings edits
  — all applied locally at once and pushed in order on reconnect.

Does NOT work offline, by design:

- **The AI agent.** It needs the internet (LLM). Offline, the agent
  settings page shows a plain notice — "غير متصل بالإنترنت — الوكيل
  الذكي يجيب عند عودة الاتصال" — and the simulator is disabled with the
  same message. No canned reply is ever sent in place of the model.
- **Sign-in / registration / password reset.** Auth needs the server.
  (A device that signed in once keeps working offline from the local
  store; the token is not stored by the desktop shell.)
- **Sending WhatsApp messages.** Staff replies are queued locally and
  delivered by the server after sync; nothing leaves the device offline.
- **Server-side deletions** are not picked up by the full-list fallback
  pull (no `since` filter on the list endpoints) — they arrive only once
  the delta endpoint exists (see below).

## Dashboard integration (minimal, gated)

Exactly one new file in the dashboard plus small additive edits, all
gated behind a Tauri-detection flag — web users see zero change:

- `apps/dashboard/src/lib/desktop.jsx` (new) — the bridge: `isDesktop()`,
  `invoke()`, `useDesktopOnline()` hook, `DesktopStatusPill` (online /
  offline, pending count, last sync, conflicts with acknowledge, "sync
  now" button), `DesktopOfflineNotice` (agent + simulator copy, Arabic
  MSA), and `tryDesktopFallback()` — the offline read/write fallback
  used by `api.js`.
- `apps/dashboard/src/lib/api.js` — in `apiFetch`'s network-error path
  only: when running in Tauri, a failed fetch is retried against the
  local store (GETs) or queued in the outbox (supported mutations).
  Anything the local store cannot answer rethrows the original error.
  Also adds `listPatients` (the backend has `GET /api/patients`; the
  dashboard had no export for it).
- `apps/dashboard/src/components/app/AppShell.jsx` — renders
  `<DesktopStatusPill />` at the bottom of the sidebar (renders `null`
  on the web).
- `apps/dashboard/src/routes/_authed/simulator.jsx` — disabled offline
  in the desktop app, with a clear notice; the send path never fires.
- `apps/dashboard/src/routes/_authed/settings/agent.jsx` — shows the
  offline agent notice at the top when offline in the desktop app.

No dashboard page was restyled or refactored; no `package.json` change
(the bridge uses `window.__TAURI__` directly, no new dependency).

## Build & test

```bash
# Windows (target): install Rust + Node, then
./build-desktop.sh            # dashboard build + plain binary (--no-bundle)
# Linux (this VM): same script builds the Linux binary instead.
cargo test                    # store unit tests + sync engine tests
cargo test --test sync_engine # end-to-end sync tests on a temp DB
```

Linux build needs the Tauri system deps:
`libgtk-3-dev libwebkit2gtk-4.1-dev libayatana-appindicator3-dev
librsvg2-dev patchelf libsoup-3.0-dev` (installed on this VM with apt).

## Packaging

Windows is the first target (Hamed's users are on Windows); macOS
second. Tauri cannot cross-compile: a Windows `.exe` must be built
on Windows, a `.dmg` on macOS. The normal route is CI
(`.github/workflows/desktop-build.yml`): every push to `main` that
touches `apps/desktop/`, `apps/dashboard/` or the workflow itself
builds the plain unsigned Windows `.exe` and the unsigned macOS
`.dmg`, runs `cargo test`, and uploads them as workflow artifacts.

Distribution decision (Hamed, 2026-12-06): the app ships as a plain
unsigned Windows `.exe` — no installer, no signing certificates.
SmartScreen warns on first run ("Run anyway"); that is accepted.
The macOS `.dmg` stays unsigned and not notarized, so Gatekeeper
blocks it by default — known limitation.

### Building each artifact

```bash
# Windows, on a Windows machine (or via the CI workflow):
./build-desktop.sh            # dashboard build + plain .exe (no bundle)
# -> src-tauri/target/release/clinic-agent-desktop.exe

# macOS, on a Mac (or via the CI workflow):
./build-desktop.sh            # dashboard build + .dmg
# -> src-tauri/target/release/bundle/dmg/Clinic Agent_0.1.0_aarch64.dmg
#    (aarch64 on current macos-latest runners; x64 on Intel Macs)

# Linux, on this VM (verification only — no Linux release planned):
npx --yes @tauri-apps/cli@^2 build --bundles deb
# -> src-tauri/target/release/bundle/deb/clinic-agent-desktop_0.1.0_amd64.deb
```

`cargo tauri build` without `--bundles` builds every bundle target
for the host OS. The CI pins `--no-bundle` for Windows (plain .exe)
and `--bundles dmg` for macOS explicitly so a missing optional tool
(WiX, see below) can never break the build.

The bundle config lives in `src-tauri/tauri.conf.json`:

- `bundle.windows.nsis` — NSIS installer, per-user install
  (`installMode: "currentUser"`, no admin prompt, no language
  selector), installer icon `icons/icon.ico`.
- `bundle.macOS` — `minimumSystemVersion: "10.15"` (Tauri 2 needs
  macOS 10.15+), `.dmg` window layout (app icon + Applications
  folder shortcut).
- `bundle.createUpdaterArtifacts: false` — deliberately OFF for now.
  The updater config below carries a placeholder public key (the
  plugin requires the field), and with artifacts on, the Tauri CLI
  refuses to finish a build without the matching private key
  (`TAURI_SIGNING_PRIVATE_KEY`), failing at the signing step even
  though the installer itself was produced — verified on this VM
  2026-12-05. Flip it to `true` when the real keypair exists (see
  Auto-update below); then each build also produces the signed
  updater archives (`.nsis.zip`, `.app.tar.gz` + `.sig` files).

### Icons

| file | used by |
|---|---|
| `icons/icon.png` (512×512) | source for everything; the teal-check master |
| `icons/icon.ico` (16–256px) | Windows installer + taskbar |
| `icons/icon.icns` | macOS `.app` / `.dmg` |
| `icons/32x32.png`, `128x128.png`, `128x128@2x.png` | Linux + HiDPI |

`icon.icns` is generated from `icon.png` — regenerate it after any
icon change with `python3 scripts/generate-icns.py` (needs Pillow).
Note: the 1024×1024 entry inside the `.icns` is upscaled from the
512px source, so it is softer than a native 1024px master. If a
1024×1024 master icon is ever made, drop it in as `icons/icon.png`
and re-run the script.

### Code signing & notarization — deliberately NOT set up

Distribution decision (Hamed, 2026-12-06): **drop the paid signing
certificates entirely** — no Windows code-signing cert, no Apple
Developer ID, no notarization. The app ships as a plain unsigned
Windows `.exe`. That is usable but has real consequences: Windows
SmartScreen warns on first run of the unsigned `.exe`, and macOS
Gatekeeper blocks an unsigned, un-notarized `.dmg` by default (user
must right-click → Open, or it is refused outright on newer macOS).
Nothing here is faked: no certificates or keys exist in this repo,
and none were invented. The sections below describe what signing
*would* take, kept only so the decision can be revisited later.

What signing would need, per platform:

- **Windows:** a code-signing certificate (OV or EV; EV avoids most
  SmartScreen warnings). Then set `bundle.windows.certificateThumbprint`
  to the certificate thumbprint in `tauri.conf.json` (and
  `timestampUrl`, already defaulting to DigiCert) and install the
  certificate on the CI runner / signing machine. The thumbprint
  belongs in the config; the private key never does.
- **macOS:** an Apple Developer account ($99/yr) with a **Developer ID
  Application** certificate. Then set
  `bundle.macOS.signingIdentity` to the identity (e.g.
  `Developer ID Application: Hamed Adel (TEAMID)`) and notarize the
  `.dmg` after building (`xcrun notarytool submit … --wait`, then
  `xcrun stapler staple`). The Tauri docs / `tauri-action` support
  both steps via `APPLE_SIGNING_IDENTITY`, `APPLE_ID`,
  `APPLE_PASSWORD` (app-specific password) or `APPLE_API_KEY`
  secrets — none of which exist yet.

### MSI via WiX — NOT enabled (documented, not done)

Tauri can also produce a Windows `.msi` (`bundle.windows.wix`), which
some IT-managed clinics prefer (silent install, Group Policy). It is
deliberately off: WiX Toolset (candle/light, .NET-based, Windows-only)
has to be installed on the build machine, and the MSI upgrade code
must be chosen once and kept forever (`npx @tauri-apps/cli inspect
wix-upgrade-code` prints the code Tauri would derive). To enable it
later: install WiX on the Windows runner, add a `wix` block under
`bundle.windows`, pin the upgrade code, and build with
`cargo tauri build --bundles msi` (or add an `msi` CI job). NSIS
stays the Windows path until then.

### Auto-update — scaffolding only, NOT working yet

`tauri-plugin-updater` (v2) + `tauri-plugin-process` are wired in:
the crates are in `Cargo.toml`, the updater is registered in
`src/main.rs`, `updater:default` / `process:default` are in
`src-tauri/capabilities/default.json`, and `tauri.conf.json` has a
`plugins.updater` block. But **no update check ever runs**: nothing
in the dashboard calls `check()` yet, the endpoint is a placeholder
(`https://updates.clinicagent.example/update.json`, a reserved
`.example` domain that never resolves), and the `pubkey` is the
literal string `REPLACE-ME-WITH-TAURI-UPDATE-SIGNING-PUBKEY`. The
placeholder pubkey is only parsed when an update is actually
checked, so it cannot break startup — verified against the plugin
source (2.14.1). The app starts and runs exactly as before.

What Hamed needs before updates work:

1. **A signing keypair** — generate once, on a trusted machine, never
   in CI: `npx @tauri-apps/cli@^2 signer generate -w ~/.tauri/clinic-agent.key`
   (keep the `.key` file and its password secret; back them up — a
   lost key means existing installs can never update again). Put the
   printed public key into `tauri.conf.json`
   `plugins.updater.pubkey`, and the private key into CI as the
   `TAURI_SIGNING_PRIVATE_KEY` secret (plus `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`
   if a password was set) so release builds sign the artifacts.
2. **An update server** — any static file host (GitHub Pages, Vercel,
   S3, …) serving two things: the installer artifacts from CI
   (`.nsis.zip` / `.app.tar.gz` + their `.sig` files) and one JSON
   file per platform at the endpoint URL, in Tauri's format:
   ```json
   {
     "version": "0.2.0",
     "notes": "…",
     "pub_date": "2026-12-10T00:00:00Z",
     "platforms": {
       "windows-x86_64": {
         "signature": "<contents of the .nsis.zip.sig file>",
         "url": "https://updates.example.com/Clinic Agent_0.2.0_x64-setup.nsis.zip"
       },
       "darwin-aarch64": {
         "signature": "<contents of the .app.tar.gz.sig file>",
         "url": "https://updates.example.com/Clinic Agent_0.2.0_aarch64.app.tar.gz"
       }
     }
   }
   ```
   The updater verifies every download against the signature with
   the public key — an update with a bad signature is refused, and
   that check cannot be turned off.
3. **Frontend wiring** — a "check for updates" call in the dashboard
   (`@tauri-apps/plugin-updater` `check()` + `downloadAndInstall()`
   + `relaunch()` from `@tauri-apps/plugin-process`), e.g. on the
   Settings page or at startup. Not written yet.

Until then: users update by downloading a new `.exe` from CI
artifacts and running it (the local `clinic.db` is untouched by
replacing the binary).

Decision (Hamed, 2026-12-06): no update-signing keypair was
generated — the keypair itself is free and local, but there is no
update-server host to publish to yet, so signing updates has
nothing to sign for. Revisit when a host exists.

## Missing server endpoints (gaps — needed, not invented)

The engine assumes the delta-sync API described in the brief; the
backend worker owns these. Until they exist, the full-list fallback
above is what runs:

1. **`GET /api/sync/delta?since=`** — changed rows + deleted ids per
   resource since the watermark. Without it: no server-side deletions
   propagate, and every pull re-downloads the appointment window.
2. **Per-resource `?since=` filters** on the list endpoints
   (`/api/appointments`, `/api/conversations`, `/api/patients`) — same
   reason; the fallback currently pulls the full window instead.
3. **`PATCH /api/patients/{id}`** — implemented on the `desktop-gaps`
   branch (backend `update_patient`): offline note edits now push
   instead of parking as failed. ~~Patient notes edited offline are
   stored locally and enqueued, but the push fails (404) until this
   exists. The failure is parked with its reason, not retried forever.~~
4. **Idempotency keys on `PATCH /api/appointments/{id}` and
   `POST /api/conversations/{id}/messages`** — the contract documents
   them only for create + reschedule. The engine sends the key anyway;
   unknown keys are ignored server-side today. Accepting (and storing)
   them would make staff-reply replays provably safe instead of relying
   on PATCH/message natural idempotency.
