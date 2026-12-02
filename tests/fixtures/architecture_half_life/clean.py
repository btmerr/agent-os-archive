"""Clean snapshot — no forbidden view-layer imports."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import sqlite3

from .ids import canonical_json, content_digest

SCHEMA_VERSION = 2
