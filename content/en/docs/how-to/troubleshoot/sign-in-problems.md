---
title: "Fix a sign-in that stopped working"
description: "Recover expired LinkedIn, X and Reddit sessions, and hand CAPTCHAs back to yourself."
weight: 192
---


Sessions expire. When one does, sign in again by hand in the mapped Google Chrome
profile, or run `blowhorn profile auth` for that platform. Scheduled passes
never wait for a person: an unattended job whose session is gone fails by
name instead of hanging.

## Blowhorn account

This is separate from signing in to LinkedIn, X or Reddit. When the app or
`blowhorn auth login` opens the sign-in page, finish in the browser and choose
**Allow**. If the page asks you to update Blowhorn, update it and start sign-in
again. If you see **Authorization complete**, return to the app or terminal;
the browser tab can stay open.

If the browser stays on a Blowhorn error page, the app or terminal is still
waiting for a sign-in response. Cancel the wait and try again. If you just
created the account, verify your email first; do not create another account.
The command stops waiting after ten minutes. If you cannot reach the sign-in
page at all, check your internet connection before trying again. If the same
error comes back, [contact support](https://blowhorn.ai/support/) with the
message shown on the page, not the sign-in link or any verification code.

## LinkedIn

When LinkedIn challenges the session or signs it out, the run stops and names
the step. Sign in again in the mapped Chrome profile's window, complete any
challenge LinkedIn shows, then run again. If the challenge keeps returning,
pause the schedule until it clears so no pass spends itself against it.

If a sign-in does not take, a command that works on LinkedIn stops there:
nothing is read or clicked, the run says it could not confirm a LinkedIn
session, and it exits non-zero. `analytics` reads no page and records nothing.

## X

Check the session first without posting anything:

```bash
blowhorn profile auth --platform x --profile ada
```

Under the default extension launch mode, `profile auth` types nothing. It
confirms a session that is already signed in; otherwise it opens X's sign-in
page and waits for you to sign in by hand. With `--chrome-launch cdp` it tries
the stored credentials.

A run that finds X signed out signs in with the stored credentials itself.
Under the extension's
[classic mode](/docs/reference/chrome/#extension-mode-classic-or-background),
or with an older extension, it stops before typing, because typing does not
reach X's sign-in form: sign in by hand in the tab, or run with
`--chrome-launch cdp`.

Blowhorn types only into the sign-in dialog's own field, and only into a field
a person could actually click. It never navigates the page away, never submits
the username twice, and leaves the form where it is when the walk stops so you
can finish it yourself.

When the page says the account is limited or disabled, the run stops rather
than waiting or retrying. Wait until X permits another sign-in before trying
again.

## Reddit

When Reddit reports the session expired, sign in again in the mapped Chrome
profile and run again. A failed step leaves a screenshot and a scrubbed copy
of the page under `data/accounts/<user id>/cache/diagnostics/<profile>/`
(`data/machine/cache/diagnostics/<profile>/` when signed out) in the engine's folder
(`~/Library/Application Support/Blowhorn/home` for the app, or your checkout), and
names the step and the reason. Field values are never in that copy.

## CAPTCHA and second factors

Any CAPTCHA or second factor hands the browser back to you: the run stops,
completes nothing on your behalf, and leaves the page where it is. Complete
the challenge once by hand, then run again. For a login that always needs you
present, run with `--headed` so the window stays visible.

If challenges keep coming back in one Chrome profile, open the free check at
[Blowhorn Tells](https://tells.blowhorn.ai/) in that profile. It shows what
sites can see about the browser, such as a VPN or proxy, an automation flag, or
a WebRTC address that doesn't match your connection. Pause the schedule while
you sort it out.

## Related

- [Post to X when it will not confirm](/docs/how-to/troubleshoot/x-posting/) - the X composer and its confirmation
- [Troubleshooting](/docs/how-to/troubleshoot/troubleshooting/) - start from a symptom instead
- [Blowhorn Tells](https://tells.blowhorn.ai/) - a free check of what sites can see about your browser
- [Pause and resume posting](/docs/how-to/schedule/pause/) - hold the schedule while a challenge clears
- [Choose how Blowhorn reaches Chrome](/docs/how-to/settings/launch-mode/) - which mode a sign-in runs under
- [You're in control](/docs/explanation/youre-in-control/) - why CAPTCHAs and 2FA are left to you
