---
title: "Fix the Chrome extension connection"
description: "Reconnect the extension, resolve version mismatch, and clear bridge and profile contention."
weight: 194
---


When a run says the extension is not connected, check its status. On Windows,
run `blowhorn chrome --help` first. If your installed build does not list
`extension-status`, [update the Windows preview](/docs/how-to/set-up/install-on-windows-preview/#update-and-remove).
Until then, use `chrome://extensions` to check whether Blowhorn is installed
and turned on in the Google Chrome profile you use.

If `extension-status` is listed, it opens no tab and contacts no platform:

```bash
blowhorn chrome extension-status
```

The report describes the native host manifest, install route and connection.
An answered hello confirms the extension is loaded in Google Chrome and
talking to Blowhorn. A registration or manifest alone does not confirm that.

## Extension not installed

The native host and the Chrome extension are separate. If Blowhorn is missing
from `chrome://extensions` in the Google Chrome profile you use, add it from
[the Chrome Web Store](/docs/how-to/set-up/install-the-chrome-extension/#from-the-chrome-web-store)
in that profile. If it is already listed but turned off, turn it on instead.

## Not connected

### Windows preview

If your build lists `extension-status`, run `blowhorn chrome extension-status
--json`. Check both `registered_manifest_path` and `manifest_state`. An empty
registration (`registered_manifest_path` is `null`) means Chrome has no
per-user registration to find the host, even when the manifest file on disk
is current.

If registration is absent or the manifest is missing or stale, run
`blowhorn chrome extension-install` from the same Windows account you use to
open Chrome, then check status again. The command registers the native host;
it does not add the extension to a profile. Do not switch to an administrator
account or use `--profile` or `--ensure` for Windows registration. If Chrome
reports the extension is on and status still shows no connection, close and
reopen Chrome from your Windows desktop, then check again.

### macOS

A run repairs a missing or stale native host on demand. If the Chrome profile
has no install route, the run registers the extension for that profile and
checks the connection again. Ahead of a run, check one mapped profile with
`blowhorn chrome extension-install --profile <name> --ensure`.

If the socket is still missing after the check and Chrome is running, reopen
Chrome in that profile or accept the install offer. When Chrome is closed,
[the run opens it on that profile](/docs/reference/chrome/#opening-chrome-when-it-is-closed).
While another run holds the bridge, wait for it to finish and check again.

## Version mismatch after an update

A Blowhorn upgrade does not reinstall the extension. When the extension is
older than the app accepts, its side panel says "This extension doesn't
work with your Blowhorn app yet." instead of "You're all set". To update it:

1. Click the Blowhorn icon in Chrome's toolbar to open the Blowhorn side panel.
2. Click **Upgrade**. The extension asks Chrome for the update and
   restarts itself once Chrome has downloaded it; the side panel closes when it
   does. If a run is at work, the update waits until that run finishes.
3. If the panel says Chrome checked a moment ago, wait a few minutes and
   click **Check for update** again.
4. If your build lists `extension-status`, run it again to check the connection.

If the panel says Chrome has no newer version, the Chrome Web Store has
not published one yet, or the extension was loaded unpacked. For a store
install, take the
[store update](/docs/how-to/set-up/install-the-chrome-extension/#from-the-chrome-web-store)
once it is published (never load it unpacked over a store install). For
an unpacked copy on macOS, run
`blowhorn chrome extension-install --profile <name> --ensure` and
relaunch Chrome. The ensure leaves a store install alone, since Chrome's
updater owns it, and never forces a store update.

When the profile is ready the panel also has **Check for update**, so you can take an update
before the app requires it.

After an update, the Service screen's Extension rows say the same thing: a
profile whose extension is behind the app reads "update available", and one
below the version Blowhorn needs reads "update needed". A behind extension
still runs.

## "Update the Blowhorn app" when the app is current

Chrome starts the extension's native host once and keeps it until the
extension lets go. After you install or move the Blowhorn app, Chrome can
still be talking to the host the previous app started, and that host
cannot read the newer app's setup, so the panel asks you to update the
app. The extension handles this itself: when the host reads as outdated
and no run is at work, it lets go of that host and Chrome starts the one
the installed app names. The panel says it is checking for a moment and
then shows your real state. If a run is at work, the switch waits until
the run finishes.

If the panel still says to update the app:

1. Open the Blowhorn app and check its version against the latest
   release. If it is older, update it.
2. If it is current, close the panel, wait a minute, and open it again:
   the extension tries a fresh host again then, and waits longer
   between each later try.
3. If it still says so, quit and reopen Chrome.

## Bridge busy

```text
another blowhorn run holds the Chrome extension bridge (pid 1234)
```

One mapped profile runs in one process at a time. Another run is acting as
that profile: wait for it, or stop it -- the message names its pid. Your activities stay queued, and a scheduled
job tries again on its next run. A run that has hung stops sending its
heartbeat, and after 30 seconds without one the bridge is released on
its own, so a wedged run cannot hold the bridge indefinitely.

## Profile in use

When a run says the profile is in use by another Blowhorn process, the same
rule holds under any driver: wait for that run, or stop it. The profile is
skipped and its activities stay queued.

## Related

- [The Chrome extension, at a glance](/docs/reference/use-the-chrome-extension/) - the side panel and its layout.
- [Choose how Blowhorn reaches Chrome](/docs/how-to/settings/launch-mode/) - run under another mode instead
- [Troubleshooting](/docs/how-to/troubleshoot/troubleshooting/) - start from a symptom instead
- [Keep posting when the app is closed](/docs/how-to/schedule/background-service/) - stop a pass cleanly before retrying
