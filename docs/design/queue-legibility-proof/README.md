# Queue legibility proof

This evidence is deliberately generated outside the verification sandbox. With
the cockpit running on port 4747 and an iOS Simulator booted, run:

```sh
python3 tools/verify_queue_legibility_ui.py
```

Desktop 1440×900, mobile 390×844, and iOS captures plus `observations.json`
land here. The runner exits nonzero until captures and ordering, keyboard,
overflow, console, and iOS observations are complete. Sandbox tests exercise
only its deterministic fixtures and validator; they launch no GUI tooling.
