# Remote runner browser proof

The repository verification gate runs `python3 tools/verify_remote_runner_browser.py
--observe`. It inspects the production web assets and emits JSON observations for
the deterministic `local`, `remote-running`, `remote-queued`, and
`unreachable-host` fixtures at 1440×900 and 390×844 without opening a browser.

After delivery, the supervising operator serves the deployed cockpit, applies
the corresponding fixture data, runs the script with `--browser`, and stores the
eight screenshots in this directory. Screenshots are intentionally not produced
or committed by the executor sandbox. Physical-phone acceptance remains a
separate operator proof.
