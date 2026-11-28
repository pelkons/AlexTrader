"""Which broker and data feed the system uses. One place to switch Sim → IBKR paper → IBKR live.

The choice lives in var/broker.json (not in git), e.g. {"broker": "ibkr-paper"}. No file means the simulator.
IBKR connection: 127.0.0.1:4002 (the gateway container), API client id 1, overridable in the same file.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .broker.sim import SimBroker
from .db import DEFAULT_DB
from .marketdata import MarketData, YahooData

BROKERS = ("sim", "ibkr-paper")


def config_path() -> Path:
    return DEFAULT_DB.parent / "broker.json"


def config() -> dict:
    p = config_path()
    cfg = {"broker": "sim", "host": "127.0.0.1", "port": 4002, "client_id": 1}
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    if cfg["broker"] not in BROKERS:
        raise ValueError(f"unknown broker {cfg['broker']!r} in {p}")
    return cfg


def ibkr_env_path() -> Path:
    return DEFAULT_DB.parent / "ibkr.env"


def _read_env(p: Path) -> dict[str, str]:
    vals = {}
    if p.exists():
        for line in p.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and not k.startswith("#"):
                v = v.strip()
                vals[k.strip()] = v[1:-1] if len(v) >= 2 and v[0] == v[-1] == "'" else v
    return vals


def ibkr_credentials() -> dict:
    """What the gateway will log in with. The password itself never leaves this function."""
    p = ibkr_env_path()
    vals = _read_env(p)
    return {"user": vals.get("TWS_USERID", ""), "password_set": bool(vals.get("TWS_PASSWORD")),
            "updated": p.stat().st_mtime if p.exists() else None}


def save_ibkr_credentials(user: str, password: str | None) -> None:
    """Write the gateway login (mode 600). An empty password keeps the saved one."""
    user = user.strip()
    if not user or any(c in user for c in "\r\n= "):
        raise ValueError("логин пустой или содержит недопустимые символы")
    if password is not None and any(c in password for c in "\r\n'"):
        raise ValueError("пароль не должен содержать апостроф (') или перевод строки — смените его в IBKR")
    p = ibkr_env_path()
    pw = password if password else _read_env(p).get("TWS_PASSWORD", "")
    tmp = p.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.chmod(0o600)
    tmp.write_text(f"# IBKR paper login for the IB Gateway container. Written by the site; never commit.\n"
                   f"TWS_USERID={user}\nTWS_PASSWORD='{pw}'\n")  # single quotes: docker compose takes it literally
    tmp.replace(p)


def set_broker(name: str) -> None:
    if name not in BROKERS:
        raise ValueError(f"unknown broker {name!r}")
    cfg = json.loads(config_path().read_text()) if config_path().exists() else {}
    cfg["broker"] = name
    config_path().write_text(json.dumps(cfg, indent=1) + "\n")


def market_data() -> MarketData:
    return YahooData()


def ibkr_gateway(cfg: dict | None = None):
    """A direct connection, for checks. The broker itself connects lazily under the gateway lock."""
    from .broker.ibkr import IbGateway, check_paper

    cfg = cfg or config()
    gw = IbGateway(cfg["host"], cfg["port"], cfg["client_id"])
    check_paper(gw, cfg)
    return gw


def broker(conn: sqlite3.Connection, data: MarketData):
    cfg = config()
    if cfg["broker"] == "sim":
        return SimBroker(conn, data)
    from .broker.ibkr import GatewayLock, IBKRBroker

    return IBKRBroker(conn, data, connect=lambda: ibkr_gateway(cfg),
                      lock=GatewayLock(DEFAULT_DB.parent / "ibkr.lock"), name=cfg["broker"],
                      health=DEFAULT_DB.parent / "ibkr.ok", restart=restart_gateway)


def restart_gateway() -> None:
    """Restart the IB Gateway container in the background; IBC logs in again by itself."""
    import subprocess

    subprocess.Popen(["docker", "restart", "trader-ibgateway"], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def tick_heartbeat() -> Path:
    """Touched after every completed `trader tick`; the site warns when it gets old."""
    return DEFAULT_DB.parent / "tick.ok"
