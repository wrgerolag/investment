import os
from pathlib import Path
print("config.yaml:", Path("config.yaml").exists(), "example:", Path("config.example.yaml").exists(), ".env:", Path(".env").exists())
try:
    from app.config import load_settings
    s = load_settings()
    print("db:", s.database.safe_dsn())
    from app.db import test_connection
    print(test_connection(settings=s))
except Exception as e:
    print("ERR", type(e).__name__, e)
