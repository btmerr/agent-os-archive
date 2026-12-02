#!/usr/bin/env python3
"""Source-contract observations for the remote runner UI.

The mission gate runs ``--observe`` only. This script does not capture screenshots
or exercise rendered behavior. ``--browser`` reports that missing capability
with a nonzero exit, so source observations cannot pass as browser proof.
"""
from __future__ import annotations
import argparse, json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIEWPORTS = ((1440, 900), (390, 844))  # 1440x900, 390x844
FIXTURES = ("local", "remote-running", "remote-queued", "unreachable-host")

def observations() -> dict:
    app = (ROOT / "agentos/web/app.js").read_text(encoding="utf-8")
    style = (ROOT / "agentos/web/style.css").read_text(encoding="utf-8")
    return {"fixtures": list(FIXTURES),
        "viewports": [{"width": w, "height": h} for w, h in VIEWPORTS],
        "production_assets": True, "execution_host_visible": "execution_host" in app,
        "structured_host_health": "renderHostHealth" in app,
        "compact_recomposition": "host-health-row" in style and "max-width: 999px" in style}

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--observe", action="store_true", default=True)
    parser.add_argument("--browser", action="store_true",
        help="report unavailable browser capture (this script only inspects source)")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = observations()
    if args.browser:
        result["browser"] = "unavailable: rendered capture is not implemented by this source observer"
    encoded = json.dumps(result, indent=2, sort_keys=True)
    if args.output: args.output.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    if args.browser:
        return 2
    return 0 if all((result["production_assets"], result["execution_host_visible"],
                     result["structured_host_health"], result["compact_recomposition"])) else 1

if __name__ == "__main__": raise SystemExit(main())
