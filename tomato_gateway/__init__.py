"""Tomato AI Gateway."""

from pathlib import Path

from dotenv import load_dotenv

_project_root = Path(__file__).resolve().parent.parent
# Neon writes pooled and direct connection strings to .env.local. Load that
# before .env so local overrides work while process environment stays highest priority.
load_dotenv(_project_root / ".env.local", override=False)
load_dotenv(_project_root / ".env", override=False)
