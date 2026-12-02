"""Shared plist activation rollback for the optional Mac refresh installers."""

import os
import sys


def activate(temporary, path, prior, bootstrap):
    """Replace a plist after bootout, restoring prior registration on failure."""
    replaced = False
    try:
        os.replace(temporary, path)
        replaced = True
        result = bootstrap(path)
        if result.returncode != 0:
            raise SystemExit(f"launchctl bootstrap failed: {result.stderr.strip()}")
    except (Exception, SystemExit):
        try:
            if prior is not None:
                if replaced:
                    path.write_bytes(prior)
                restored = bootstrap(path)
                if restored.returncode != 0:
                    raise OSError(restored.stderr.strip())
            elif replaced:
                path.unlink(missing_ok=True)
        except Exception as restore_error:
            print(f"installer rollback failed: {restore_error}", file=sys.stderr)
        raise
