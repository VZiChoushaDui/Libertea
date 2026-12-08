"""Publish HAProxy admission policy from Mongo without touching live requests.

HAProxy reads the snapshot from disk. A missed refresh must not disconnect or
degrade users who were already allowed: the last complete snapshot stays in
place, and HAProxy keeps using it.
"""
import fcntl
import math
import os
import sys
import tempfile
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path


USER_FIELDS = dict.fromkeys((
    "connect_url", "max_ips", "user_active_until", "daily_traffic", "monthly_traffic",
    "__cache_traffic_today", "__cache_traffic_this_month",
), 1)


def default_ip_limit(db):
    try:
        setting = db.settings.find_one({"_id": "default_max_ips"}, {"value": 1})
    except Exception:
        return 5
    if setting is None:
        return 5
    try:
        limit = int(setting["value"])
    except (TypeError, ValueError, KeyError):
        return 5
    return limit if limit > 0 else 5


def _number(value, default):
    if value is None or value == "":
        return default
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("non-finite account setting")
    return value


def _cap(raw, default_limit):
    if raw is None or raw == "":
        return default_limit
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        cap = int(float(raw))
    if cap <= 0:
        return default_limit
    return cap


def user_policy(user, default_limit):
    """Return (ip cap, expiry epoch). Expiry 0 means the account does not expire.

    Unreadable quota or expiry data does not lock the account out. A cap of 0
    is returned only when a readable quota has actually been used up.
    """
    try:
        cap = _cap(user.get("max_ips"), default_limit)
    except (TypeError, ValueError, OverflowError):
        cap = default_limit

    for allowance, used in (("daily_traffic", "__cache_traffic_today"),
                            ("monthly_traffic", "__cache_traffic_this_month")):
        try:
            maximum = _number(user.get(allowance), -1)
            if maximum >= 0 and _number(user.get(used), 0) >= maximum:
                cap = 0
        except (TypeError, ValueError, OverflowError):
            continue

    raw_expiry = user.get("user_active_until") or ""
    expiry = 0
    if raw_expiry:
        try:
            # Stored and compared as a naive server-local time, same as the panel.
            expiry = int(datetime.strptime(raw_expiry, "%Y-%m-%d %H:%M").timestamp())
            if expiry <= 0:
                expiry = 0
        except (TypeError, ValueError, OverflowError, OSError):
            expiry = 0
    return max(0, cap), expiry


def read_policy(db):
    default = default_ip_limit(db)
    by_connection, by_panel = {}, {}
    invalid = 0
    for user in db.users.find({}, USER_FIELDS):
        try:
            value = user_policy(user, default)
        except Exception:
            value = (default, 0)
            invalid += 1
        key = user.get("connect_url")
        if isinstance(key, str) and key:
            if key in by_connection:
                invalid += 1
            else:
                by_connection[key] = value
        else:
            invalid += 1
        panel_id = user.get("_id")
        if panel_id is not None:
            by_panel[panel_id] = value
    if invalid:
        print(f"Connection policy: {invalid} account records need attention; "
              "valid accounts were kept", flush=True)
    return default, by_connection, by_panel


def publish(db, path):
    path = Path(path)
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with (path.parent / ".connection-policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = int(time.time())
        default, policies, _ = read_policy(db)
        _write_snapshot(path, policies, started, default)
    print(f"Connection policy: published {len(policies)} accounts", flush=True)


def _write_snapshot(path, policies, started, default_cap):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", newline="\n",
                                         dir=path.parent, prefix=".policy-", delete=False) as handle:
            tmp = handle.name
            handle.write(f"v1 {started} {uuid.uuid4().hex} {len(policies)} {default_cap}\n")
            for key, (cap, expiry) in sorted(policies.items()):
                handle.write(f"{key.encode('utf-8').hex()} {cap} {expiry}\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), 0o644)
        os.replace(tmp, path)
        tmp = None
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if tmp is not None:
            os.unlink(tmp)


if __name__ == "__main__":
    from pymongo import MongoClient
    from mongo_settings import MONGODB_DB_NAME, MONGODB_HOST, MONGODB_USER

    destination = sys.argv[1] if len(sys.argv) > 1 else "data/haproxy-lists/connection-policy.v1"
    try:
        with MongoClient(MONGODB_HOST, username=MONGODB_USER,
                         password=os.environ["PANEL_MONGODB_PASSWORD"],
                         authSource="admin", serverSelectionTimeoutMS=4000,
                         connectTimeoutMS=3000, socketTimeoutMS=9000) as client:
            publish(client[MONGODB_DB_NAME], destination)
    except Exception:
        traceback.print_exc()
        sys.exit(1)
