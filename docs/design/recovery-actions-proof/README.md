# Recovery action browser proof

This is an external acceptance proof, not an approval-time verification command.
Run the cockpit against fixture data, then execute:

`python3 tools/verify_recovery_actions_browser.py --base-url http://localhost:4747`

The runner captures FAILED retry-run, pipeline and delivery recovery, no-action
recovery, CANCELLED supersession, settled log tails, inline failure receipts,
and typed preflight override at 1440×900 and 390×844. Inspect every screenshot;
Brian's deployed-phone acceptance remains a separate final gate.
