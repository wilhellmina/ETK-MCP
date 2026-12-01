"""Locations of the ETK install and the generated data (override with env vars)."""

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ETK_ROOT = Path(os.environ.get("ETK_ROOT", PROJECT_ROOT / "BMWgroup" / "ETKLokal"))
DATA_DIR = Path(os.environ.get("ETK_DATA_DIR", PROJECT_ROOT / "data"))
DB_PATH = DATA_DIR / "etk.sqlite"
IMAGE_DIR = DATA_DIR / "images"
CACHE_DIR = DATA_DIR / "cache"
