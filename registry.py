
"""Device registry built from DataNiz metadata.

For every device we determine:
  * kind   (fridge / dishwasher / other)  <- keywords matched against the metadata text
  * name                                   <- metadata
  * house  (local vs peer)                 <- see `infer_house`
  * owner_db                               <- which database holds the device's FULL history

House ownership rules, in order:
  1. `owners` in config.json overrides everything for a listed device.
  2. Account email: every DataNiz topic starts with the owner's account email
     (e.g. "nnasifahmed05@gmail.com/fridge1"). If it matches `local_account` in
     config.json the device is local; any other account means the peer house.
     This does not depend on `sharing_start`, so a wrong sharing time cannot move
     a device to the wrong house.
  3. Fallback (no topic/account information): a device with records in the local DB
     that predate `sharing_start` is local (a replica cannot contain pre-sharing
     data); otherwise it belongs to the peer house.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass
class Device:
    uid: str
    name: str
    kind: str
    house: str          # "A" / "B"
    owner_db: str       # "local" or "peer"
    meta: dict = field(default_factory=dict, repr=False)


class Registry:
    def __init__(self, devices):
        self.devices = {d.uid: d for d in devices}

    def of_kind(self, kind):
        return [d for d in self.devices.values() if d.kind == kind]

    def of_kinds(self, kinds):
        return [d for d in self.devices.values() if d.kind in kinds]

    def table(self, devices=None) -> str:
        devices = list(devices if devices is not None else self.devices.values())
        rows = ["  uid           | name                 | kind       | house | history stored in",
                "  --------------+----------------------+------------+-------+------------------"]
        for d in sorted(devices, key=lambda d: (d.house, d.kind, d.name)):
            uid = d.uid if len(d.uid) <= 12 else d.uid[:11] + "…"
            where = "local DB" if d.owner_db == "local" else "peer DB (local = replica)"
            rows.append(f"  {uid:<13} | {d.name[:20]:<20} | {d.kind:<10} | {d.house:<5} | {where}")
        return "\n".join(rows)


# ---------------------------------------------------------------------------------
def _flatten(obj, prefix=""):
    """Yield (dotted_key, scalar) pairs from nested dicts / lists / JSON strings."""
    if isinstance(obj, str) and obj.lstrip().startswith(("{", "[")):
        try:
            obj = json.loads(obj)
        except ValueError:
            pass
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _flatten(v, f"{prefix}{k}.")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _flatten(v, f"{prefix}{i}.")
    else:
        yield prefix.rstrip("."), obj


def _find(flat: dict, column: str):
    column = column.lower()
    for k, v in flat.items():
        k = k.lower()
        if k == column or k.endswith("." + column):
            return str(v)
    return None


def _name(flat: dict, uid: str) -> str:
    for k, v in flat.items():
        if k.lower().split(".")[-1] in ("name", "devicename", "assetname", "displayname") and v:
            return str(v)
    return uid


def _kind(flat: dict, kind_keywords: dict) -> str:
    text = " ".join(str(v).lower() for v in flat.values() if isinstance(v, str))
    for kind, words in kind_keywords.items():
        if any(w.lower() in text for w in words):
            return kind
    return "other"


def build_registry(cfg: dict, local, peer) -> Registry:
    sharing = cfg["sharing_start_utc"]
    houses = {"local": cfg["local_house"], "peer": cfg["peer_house"]}
    uid_col = cfg["db"]["metadata_uid_col"]

    # 1) metadata from both databases (local wins on conflicts)
    meta: dict[str, dict] = {}
    for src in (local, peer):
        try:
            rows = src.metadata()
        except Exception as exc:  # noqa: BLE001 - metadata table may be absent on one side
            log.warning("Could not read metadata from %s: %s", src.name, exc)
            continue
        for row in rows:
            flat = dict(_flatten(row))
            uid = _find(flat, uid_col)
            if uid and uid not in meta:
                meta[uid] = flat

    # 2) house ownership
    local_first = local.first_seen()
    overrides = cfg.get("owners", {})
    local_account = (cfg.get("local_account") or "").strip().lower()

    # account emails per device, read from the topic of each reading (both databases)
    accounts: dict[str, set] = {}
    if local_account:
        for src in (local, peer):
            try:
                for uid, accs in src.accounts().items():
                    accounts.setdefault(uid, set()).update(accs)
            except Exception as exc:  # noqa: BLE001 - fall back to the sharing-time rule
                log.warning("Could not read topic accounts from %s: %s", src.name, exc)
    else:
        log.warning("local_account not set in config.json: using the sharing-time rule only")

    def infer_house(uid: str) -> str:
        if uid in overrides:
            return "local" if overrides[uid] == cfg["local_house"] else "peer"
        accs = accounts.get(uid)
        if accs:
            return "local" if local_account in accs else "peer"
        first = local_first.get(uid)
        if first is not None and first < sharing:
            return "local"
        return "peer"

    devices = []
    for uid in sorted(set(meta) | set(local_first)):
        flat = meta.get(uid, {})
        owner = infer_house(uid)
        devices.append(Device(
            uid=uid,
            name=_name(flat, uid),
            kind=_kind(flat, cfg["device_kinds"]),
            house=houses[owner],
            owner_db=owner,
            meta=flat,
        ))
    return Registry(devices)
