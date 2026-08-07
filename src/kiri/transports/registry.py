from kiri.transports import (  # noqa: F401  -- registers them
    discorddm,
    photondm,
    terminal,
)
from kiri.transports.base import TRANSPORTS
from kiri.transports.router import Router


def names(value):
    return [part.strip() for part in value.split(",") if part.strip()]


def build(value):
    parts = names(value)
    for part in parts:
        if part not in TRANSPORTS:
            raise SystemExit(f"unknown transport '{part}' (use: {', '.join(sorted(TRANSPORTS))})")
    if len(parts) == 1:
        return TRANSPORTS[parts[0]]()
    if len(parts) != 2 or "discord" not in parts:
        raise SystemExit("a transport pair is discord plus one of: photon, terminal")
    point = next(part for part in parts if part != "discord")
    return Router(TRANSPORTS["discord"](), TRANSPORTS[point]())
