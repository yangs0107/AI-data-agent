"""Local document and media masking workbench."""

import hashlib
import os
from pathlib import Path


VERSION = "2.3"


def installation_id():
    root = os.path.normcase(str(Path(__file__).resolve().parents[1]))
    return hashlib.sha256(root.encode("utf-8")).hexdigest()[:16]
