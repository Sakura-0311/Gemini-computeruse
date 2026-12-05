# Phase 2A private Chrome fixture

Use a disposable Chrome user data directory and leave the production launcher
running. The harness needs the repository virtual environment and `pywin32`.
From the project root, start the harness in a local terminal:

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe tab_fixture_smoke.py
```

The harness prints an ephemeral MCP port, a separate loopback fixture URL and
an instance directory. The web fixture port serves only the synthetic page.
All Chrome-to-V2 messages travel through the Named Pipe.

In another local terminal, run
`native_host\Install-TabFixtureHost.ps1 -Directory <INSTANCE_DIRECTORY>`.
This compiles the host into the temporary directory and registers the specific
test host under HKCU. The disposable browser profile already loads the
repository's `extension` directory automatically; the test extension ID is
`mlpbfolfbhdcgikodafakfpgbcghgmgf`.

`instance.json` is written with a current-user-only DACL and contains the pipe,
secret and `server_epoch`. The Host reads it on every launch, verifies the
server epoch and retries across an MCP restart, so a sleeping Service Worker
reconnects without any manual pairing. The descriptor is removed on shutdown
and rotated (new pipe, secret and epoch) on the next start. In `scope_only`
mode the extension also polls this connection for silent bind commands; use the
popup only for status, disconnect/reconnect or manual pairing in
`interactive` mode.

1. Enter `offer` in the harness. In the fixture tab, click the extension icon
   and enter the one-time code. Close the popup.
2. Run `snapshot`, then `click e1`. Bring the fixture tab back to the foreground
   during the two-second delay. `hits` prints the number of clicks and the last
   target reported by the page. Take a new snapshot after changing layout.
3. Run `revoke` to revoke the lease or `stop` to exercise the private MCP
   emergency stop. Refreshing or navigating the page requires a new pairing.
4. Run `native_host\Uninstall-TabFixtureHost.ps1 -Directory <INSTANCE_DIRECTORY>`
   before `quit`. Close the dedicated Chrome instance and remove its disposable
   user data directory. The harness cleans its own temporary directory.

The harness performs no background focus changes and uses a loopback test page.
Session loss or a geometry mismatch requires reobservation.

## Optional HTTPS tab profile

For the ordinary MCP instance, select `gemini_v1_real_tab` and set
`real_tab_allowed_origins` locally before starting MCP. Point the install
script at the running instance's `.state\tab-native` directory. Its
`instance.json` is owned by that running service and is removed on shutdown.
The same extension supports the HTTPS profile. Only one instance should own
the HKCU registration at a time. Uninstall the old registration before pointing
the script at a different instance.

## Microsoft Edge fixture

Run `python tab_fixture_smoke.py --browser edge` with the same `PYTHONPATH`.
The harness launches an independent `msedge.exe` profile with `--disable-sync`
and Edge account-consistency features disabled, then loads the unpacked
extension via `--load-extension`, so no manual profile setup is required.
Register the host with
`native_host\Install-TabFixtureHost.ps1 -Directory <INSTANCE_DIRECTORY> -Browser edge`.
Run the uninstall script with the same directory and `-Browser edge` before
quitting the harness. Both scripts also accept `-Browser both`. With no browser
argument the scripts only act on the Chrome registration. Windows checks the
Edge registration first and can fall back to Chrome.

Edge can show multiple content surfaces with its sidebar, split screen or docked
DevTools. V2 requires one visible document and a consistent physical viewport.
When it reports `viewport_unverified`, close the extra pane and take a fresh snapshot.

The four tab tools require a stateful MCP session. For native file or certificate
dialogs, finish the operation locally and request a new snapshot with
`resume=true`. Same-origin reload keeps the tab lease and discards old references.
