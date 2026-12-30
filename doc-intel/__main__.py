"""python doc-intel   (from the repo root; DOCINTEL_HOST, DOCINTEL_PORT; default 127.0.0.1:8001)

Running the folder puts it first on sys.path, so its modules import each other by name.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402

from app import app  # noqa: E402

uvicorn.run(app, host=os.getenv("DOCINTEL_HOST") or "127.0.0.1", port=int(os.getenv("DOCINTEL_PORT") or 8001))
