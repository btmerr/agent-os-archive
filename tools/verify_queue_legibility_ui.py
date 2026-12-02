#!/usr/bin/env python3
"""External queue-legibility proof; pure helpers are sandbox-testable."""
import argparse, json, shutil, subprocess, sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
OUTPUT=ROOT/"docs/design/queue-legibility-proof"
VIEWPORTS={"desktop":[1440,900],"mobile":[390,844]}
CHECKS=("unique_positions","dispatch_order","keyboard_refs","no_horizontal_overflow","console_clean","ios_refs")
def fixtures():
    return {"immediate":[{"mission_id":"01QUEUE0001","goal":"Immediate fixture","blocker":None,"position":None}],"mixed":[{"mission_id":"01QUEUE0010","goal":"Lease fixture","blocker":"writable_path_lease","position":1},{"mission_id":"01QUEUE0020","goal":"Capacity fixture","blocker":"engine_capacity","position":2},{"mission_id":"01QUEUE0030","goal":"Repository fixture","blocker":"repository_queue","position":3},{"mission_id":"01QUEUE0040","goal":"Repo cap fixture","blocker":"repo_capacity","position":4}]}
def validate_observations(data):
    errors=[]; captures=data.get("captures") or {}; checks=data.get("checks") or {}
    for name in ("desktop","mobile","ios"):
        item=captures.get(name) or {}; path=item.get("screenshot")
        if item.get("status")!="passed": errors.append(f"{name}: status is not passed")
        if not path or not Path(path).exists(): errors.append(f"{name}: screenshot absent")
    errors += [f"check failed: {name}" for name in CHECKS if checks.get(name) is not True]
    positions=[x["position"] for x in fixtures()["mixed"]]
    if positions!=sorted(set(positions)): errors.append("fixture positions are not unique ordered values")
    return errors
def run_external(base_url,output):
    output.mkdir(parents=True,exist_ok=True); chrome=next((shutil.which(n) for n in ("google-chrome","chromium","chromium-browser") if shutil.which(n)),None)
    data={"schema_version":1,"fixtures":fixtures(),"viewports":VIEWPORTS,"captures":{},"checks":{k:False for k in CHECKS}}
    for name,(width,height) in VIEWPORTS.items():
        shot=output/f"{name}-{width}x{height}.png"
        try:
            if not chrome: raise RuntimeError("Chrome/Chromium not found")
            subprocess.run([chrome,"--headless","--disable-gpu",f"--window-size={width},{height}",f"--screenshot={shot}",f"{base_url}/#mission-01QUEUE0020"],check=True,cwd=ROOT)
            data["captures"][name]={"status":"passed","screenshot":str(shot)}
        except Exception as exc: data["captures"][name]={"status":"failed","error":str(exc)}
    shot=output/"ios-390x844.png"
    try:
        subprocess.run(["xcrun","simctl","io","booted","screenshot",str(shot)],check=True,cwd=ROOT)
        data["captures"]["ios"]={"status":"passed","screenshot":str(shot)}
    except Exception as exc: data["captures"]["ios"]={"status":"failed","error":str(exc)}
    return data
def main(argv=None):
    p=argparse.ArgumentParser(); p.add_argument("--base-url",default="http://127.0.0.1:4747"); p.add_argument("--output",type=Path,default=OUTPUT); p.add_argument("--validate",type=Path); a=p.parse_args(argv)
    data=json.loads(a.validate.read_text()) if a.validate else run_external(a.base_url,a.output)
    if not a.validate: (a.output/"observations.json").write_text(json.dumps(data,indent=2)+"\n")
    errors=validate_observations(data)
    for error in errors: print(error,file=sys.stderr)
    return int(bool(errors))
if __name__=="__main__": raise SystemExit(main())
