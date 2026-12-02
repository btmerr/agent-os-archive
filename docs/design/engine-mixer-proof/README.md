# Engine mixer browser proof

This directory receives deterministic browser-proof artifacts for the cockpit
engine mixer. Chrome cannot run during sandboxed executor verification because
the sandbox denies the local process, socket, and browser facilities headless
Chrome requires. The executor therefore verifies the runner contract with unit
tests and does not launch Chrome.

From the repository root, an operator outside the sandbox runs exactly:

```sh
python3 tools/verify_engine_mixer_browser.py
```

The command requires Google Chrome installed at
`/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`. It serves only
deterministic local fixtures and exercises both new-idea and queued-idea engine
mixers at the actual CSS viewports 1440x900 and 390x844. The populated and
invalid execution/review cases cover request bodies, correction feedback,
refresh retention, focus preservation, horizontal overflow, browser console
errors, and the mobile 44px touch-target minimum.

A successful run writes these artifacts here:

- `desktop-populated.png`
- `desktop-invalid.png`
- `mobile-populated.png`
- `mobile-invalid.png`
- `observations.json`, including elapsed time and attempt count for every
  capture

The runner prints every capture's elapsed time, attempt count, and artifact
path. Each Chrome subprocess has a 180-second timeout. A timed-out capture is
retried exactly once with a fresh browser profile; a second timeout or failure
exits nonzero and identifies the capture and attempt failure details. Assertion
failures likewise exit nonzero instead of producing a passing report.

After merge, the supervising operator performs the deployed desktop and mobile
visual check under the repository's `ui-surface-parity` discipline. That
post-merge external acceptance check is not an executor verification command.
