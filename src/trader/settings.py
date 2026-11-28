"""Owner settings for one installation (not limits: those live in the database and are edited on the site).

Values come from the environment; `var/settings.env` (not in git, `KEY=value` lines) fills in whatever the
environment does not set, so the CLI, the timer and the site all see the same settings.
See `deploy/settings.env.example`.
"""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
FILE = Path(os.environ.get("TRADER_SETTINGS", ROOT / "var" / "settings.env"))


def _load(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if sep and key and not key.startswith("#"):
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            os.environ.setdefault(key, value)


_load(FILE)

# Time zone in which the site and the analyst's brief show times. The exchange always works in New York time.
TZ_NAME = os.environ.get("TRADER_TZ", "America/New_York")
TZ = ZoneInfo(TZ_NAME)
# How that zone is named in texts ("Время — Берлин"); defaults to the city of the zone.
TZ_LABEL = os.environ.get("TRADER_TZ_LABEL") or TZ_NAME.rsplit("/", 1)[-1].replace("_", " ")
