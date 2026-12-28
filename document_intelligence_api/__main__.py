"""python -m document_intelligence_api   (DOCINTEL_HOST, DOCINTEL_PORT; default 127.0.0.1:8001)"""
import os

import uvicorn

from document_intelligence_api.app import app

uvicorn.run(app, host=os.getenv("DOCINTEL_HOST") or "127.0.0.1", port=int(os.getenv("DOCINTEL_PORT") or 8001))
