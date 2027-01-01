# Windows launcher compatibility (RPR1)

**Every routine stable release must work with the original v0.1.5 EXE.**
Users can skip releases, keep their shortcuts and start the updated app offline.
For example, a v0.1.5 launcher must be able to open v0.1.9, and that app must
be able to install v1.0.0 for the **same launcher**. A major version bump does
not change this rule. See [user instructions](user-guide.md#updates-and-rollback).

The downloaded EXE contains a fixed C# launcher and its original app. An in-app
update replaces neither. It selects a verified runtime for this Windows user
on this PC. Running a newer standalone EXE alone does not install an update for
the other launchers. EXEs before v0.1.5 always open their own app.

## What must stay compatible

There are two consumers to support: the **old app** must be able to discover
and stage today's package, and the **old launcher** must understand what today's
app writes for the next launch. Updating both sides in one PR cannot fix an
EXE already on a user's desktop.

### Release and package

- Keep `https://api.github.com/repos/HoganV/RAS-Runner/releases/latest` and stable
  `vMAJOR.MINOR.PATCH` tags (three numeric components, at most five digits
  each). Drafts and prereleases are never updates. Compare against the running
  **app** version, not the launcher's. Publish complete builds, not deltas.
- Publish `RasParallelRunner.exe` and exactly one `RasParallelRunner-update-win-x64.zip`
  on the same release. The ZIP must be the payload embedded in that EXE. The
  v0.1.5 app expects `state: uploaded`, a `browser_download_url` of
  `https://github.com/HoganV/RAS-Runner/releases/download/v<version>/RasParallelRunner-update-win-x64.zip`,
  byte size and `digest: sha256:<64 lowercase hex digits>` in the asset metadata.
  A hash in release notes alone is insufficient. Keep the API response ≤1 MiB.
- Keep a .NET Framework-readable ZIP (Deflate or Store) with `RasParallelRunner.exe`
  and `ready.json` at its root. No wrapper directory, links, directory entries,
  case collisions or unsafe Windows paths. Limits including the manifest:
  **512 MiB ZIP, 1 GiB unpacked, 20,000 entries, 4 MiB `ready.json`**.
- `ready.json` is UTF-8 JSON: integer `schema: 1`, `version` matching the tag
  without `v`, and `files` mapping every other file's relative, forward-slash
  path to its lowercase SHA-256. Hash the exact manifest bytes for cache identity.
  The launcher verifies the ZIP and all files before use.

### Local handoff and recovery

GitHub release metadata over HTTPS is the trust source. DPAPI protects the
local selection; it is not a publisher signature. Keep downloads user-initiated.
HTTP denials, certificate errors and failed validation must stop the transfer.

Use `%LOCALAPPDATA%\RasParallelRunner\runtime` as the shared, per-user root:

| Item | Required behavior |
| --- | --- |
| `.prepare.lock` | Serialize launch preparation, update publication and cleanup. |
| `update-<sha256>.zip` | Verify against GitHub metadata even for **Choose ZIP…**. Keep the selected ZIP for offline repair. |
| `.update` | Atomically publish **last**. Windows DPAPI, current user, no extra entropy, ≤16 KiB. Plaintext is exactly ASCII `RPR1 <version> <sha256>` with single spaces, no `v`, no newline. The hash is of the ZIP. |
| `<version>-<first 16 hex digits of SHA-256(ready.json)>` | Verify before reusing; repair from the ZIP. Hold `ready.json` open while the child runs. Cleanup must preserve live builds, the selected ZIP and receipt. |

Only an explicit [uninstall](user-guide.md#uninstalling-runner) removes the
selected ZIP and receipt. The packaged app supplies the standalone script
outside `runtime` so existing launchers can deliver it via an update. The
script takes `.prepare.lock` and checks each build's `ready.json` lease before
removing any files.

Never select the highest directory on disk. Use only a verified receipt for
a stable version newer than the bundled app. Failed or cancelled installation
must preserve the previous selection. Fall back to the embedded app and signal
`RPR_UPDATE_FAILED=1` if preparation fails, Windows cannot start the child, or
the interactive child exits with an error before showing its first window.
`--bundled` bypasses the update for one launch without clearing it.

Interactive launches set `RPR_LAUNCHER_VERSION` to the EXE's bundled version.
Keep forwarding arguments and the working directory. Reserve child exit code
**75** for an explicit **Restart now** while idle. The launcher reselects the
runtime without replaying project arguments. `--version` and `--self-test`
must remain unattended and offline.

## Before releasing

1. Run the [Windows packaged checks](windows-validation.md#launcher-compatibility).
   Require **Windows Frozen EXE Smoke**. For stable versions after v0.1.5,
   `packaging/verify_launcher.py` compiles the original launcher from the
   **v0.1.5 tag** and runs the candidate ZIP using today's protected receipt.
   Never advance the baseline just to make a failure pass.
2. For changes to update delivery or startup, also exercise the
   [manual checks](windows-validation.md#manual-launcher-checks) with a retained
   v0.1.5 EXE. Confirm **About** reports the target app version, then test
   another update, offline relaunch and `--bundled` using that same EXE.
3. Verify that the published release exposes the expected assets, size and
   digest. Repair a bad release with a higher patch version; never replace
   published assets or move the baseline tag.

## If a change really needs a new launcher

Prefer adding a second, versioned package alongside a working RPR1 ZIP. Never
put an incompatible payload under the RPR1 asset name or overwrite RPR1 state
with a new format. If compatibility must end, make that a deliberate release
decision: use a different asset name, omit the old ZIP, preserve the existing
installation and document the one-time EXE replacement in the release notes,
changelog and user guide. Test that v0.1.5 offers the release page instead of
installing the incompatible update. Keep the RPR1 tests for supported packages.
