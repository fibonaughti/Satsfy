#!/usr/bin/env python3
"""Satsfy: a local-first stem catalog and Lightning buyer API.

Catalog audio, record royalty splits, ask Core Lightning for a normal BOLT11
invoice, and release a short-lived download after the node reports it paid.
Royalty credits stay in a local ledger. Satsfy does not send payouts, custody
keys, or inscribe Ordinals. See README.md before connecting a real node.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import hmac
import http.server
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from urllib.parse import unquote, urlparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

APP_NAME = "satsfy"
DEFAULT_DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_NAME
DEFAULT_DB = DEFAULT_DATA / "satsfy.sqlite3"
TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class SatsfyError(Exception):
    """An expected error suitable for a concise CLI message."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS stems (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        price_sats INTEGER NOT NULL CHECK(price_sats > 0),
        published INTEGER NOT NULL DEFAULT 0 CHECK(published IN (0,1)),
        license TEXT NOT NULL DEFAULT 'Personal use only; contact artist for licensing.',
        owner TEXT NOT NULL,
        parent_id INTEGER REFERENCES stems(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS streams (
        id INTEGER PRIMARY KEY,
        access_hash TEXT NOT NULL UNIQUE,
        stem_id INTEGER NOT NULL REFERENCES stems(id) ON DELETE RESTRICT,
        chunk_seconds INTEGER NOT NULL CHECK(chunk_seconds > 0),
        price_sats INTEGER NOT NULL CHECK(price_sats > 0),
        chunk_count INTEGER NOT NULL CHECK(chunk_count > 0),
        status TEXT NOT NULL CHECK(status IN ('active','finished','cancelled')),
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS splits (
        stem_id INTEGER NOT NULL REFERENCES stems(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL,
        recipient TEXT NOT NULL,
        basis_points INTEGER NOT NULL CHECK(basis_points >= 0),
        destination TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(stem_id, ordinal)
      );
      CREATE TABLE IF NOT EXISTS invoices (
        id INTEGER PRIMARY KEY,
        stem_id INTEGER NOT NULL REFERENCES stems(id) ON DELETE RESTRICT,
        label TEXT NOT NULL UNIQUE,
        payment_hash TEXT NOT NULL UNIQUE,
        bolt11 TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat > 0),
        stream_id INTEGER REFERENCES streams(id) ON DELETE RESTRICT,
        chunk_index INTEGER,
        status TEXT NOT NULL CHECK(status IN ('unpaid','paid','expired')),
        created_at TEXT NOT NULL,
        paid_at TEXT
      );
      CREATE TABLE IF NOT EXISTS royalty_credits (
        id INTEGER PRIMARY KEY,
        invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
        recipient TEXT NOT NULL,
        destination TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat >= 0),
        created_at TEXT NOT NULL,
        UNIQUE(invoice_id, recipient, destination)
      );
      CREATE TABLE IF NOT EXISTS invoice_splits (
        invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL,
        recipient TEXT NOT NULL,
        basis_points INTEGER NOT NULL CHECK(basis_points >= 0),
        destination TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(invoice_id, ordinal)
      );
      CREATE TABLE IF NOT EXISTS stream_chunks (
        stream_id INTEGER NOT NULL REFERENCES streams(id) ON DELETE CASCADE,
        chunk_index INTEGER NOT NULL,
        invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id) ON DELETE RESTRICT,
        PRIMARY KEY(stream_id,chunk_index)
      );
      CREATE TABLE IF NOT EXISTS stream_chunk_downloads (
        token_hash TEXT PRIMARY KEY,
        stream_id INTEGER NOT NULL,
        chunk_index INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(stream_id,chunk_index) REFERENCES stream_chunks(stream_id,chunk_index) ON DELETE CASCADE
      );
      CREATE TABLE IF NOT EXISTS provenance (
        stem_id INTEGER PRIMARY KEY REFERENCES stems(id) ON DELETE CASCADE,
        txid TEXT NOT NULL UNIQUE,
        noted_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS downloads (
        token_hash TEXT PRIMARY KEY,
        invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
        expires_at INTEGER NOT NULL,
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        access_hash TEXT UNIQUE,
        status TEXT NOT NULL CHECK(status IN ('active','ended')),
        created_at TEXT NOT NULL,
        ended_at TEXT
      );
      CREATE TABLE IF NOT EXISTS session_requests (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        requester TEXT NOT NULL,
        request TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('queued','completed','rejected')),
        created_at TEXT NOT NULL,
        handled_at TEXT
      );
    """)
    # Upgrade databases created by earlier Satsfy builds.
    columns = {row[1] for row in db.execute("PRAGMA table_info(stems)")}
    if "published" not in columns:
        db.execute("ALTER TABLE stems ADD COLUMN published INTEGER NOT NULL DEFAULT 0")
    if "license" not in columns:
        db.execute("ALTER TABLE stems ADD COLUMN license TEXT NOT NULL DEFAULT 'Personal use only; contact artist for licensing.'")
    invoice_columns = {row[1] for row in db.execute("PRAGMA table_info(invoices)")}
    if "stream_id" not in invoice_columns:
        db.execute("ALTER TABLE invoices ADD COLUMN stream_id INTEGER")
    if "chunk_index" not in invoice_columns:
        db.execute("ALTER TABLE invoices ADD COLUMN chunk_index INTEGER")
    session_columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
    if "access_hash" not in session_columns:
        db.execute("ALTER TABLE sessions ADD COLUMN access_hash TEXT")
    return db


@contextmanager
def database(db_path: Path) -> Iterator[sqlite3.Connection]:
    db = connect(db_path)
    try:
        yield db
    finally:
        db.close()


def digest_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def get_stem(db: sqlite3.Connection, stem_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM stems WHERE id=?", (stem_id,)).fetchone()
    if not row:
        raise SatsfyError(f"No stem with id {stem_id}.")
    return row


def parse_splits(spec: str) -> list[tuple[str, int, str]]:
    """Parse Recipient=percent[@destination],… with percentages to 2 decimals."""
    out: list[tuple[str, int, str]] = []
    for item in spec.split(","):
        item = item.strip()
        if not item or "=" not in item:
            raise SatsfyError("Splits use Recipient=percent[@destination], e.g. Artist=70,Producer=30@nodeid.")
        name, value = item.split("=", 1)
        name = name.strip()
        if "@" in value:
            percent_text, destination = value.split("@", 1)
            destination = destination.strip()
        else:
            percent_text, destination = value, ""
        if not name or len(name) > 100 or not re.fullmatch(r"\d{1,3}(?:\.\d{1,2})?", percent_text.strip()):
            raise SatsfyError(f"Invalid split entry: {item}")
        bp = round(float(percent_text) * 100)
        if bp < 0 or bp > 10000:
            raise SatsfyError("Each split must be between 0 and 100 percent.")
        if any(x[0].casefold() == name.casefold() for x in out):
            raise SatsfyError(f"Duplicate recipient: {name}")
        out.append((name, bp, destination))
    if not out or sum(x[1] for x in out) != 10000:
        raise SatsfyError("Royalty splits must total exactly 100.00%.")
    return out


def save_splits(db: sqlite3.Connection, stem_id: int, entries: list[tuple[str, int, str]]) -> None:
    with db:
        db.execute("DELETE FROM splits WHERE stem_id=?", (stem_id,))
        db.executemany("INSERT INTO splits(stem_id,ordinal,recipient,basis_points,destination) VALUES(?,?,?,?,?)",
                       [(stem_id, i, name, bp, dest) for i, (name, bp, dest) in enumerate(entries)])


def format_amount(msat: int) -> str:
    if msat % 1000 == 0:
        return f"{msat // 1000} sats"
    return f"{msat / 1000:.3f} sats"


def create_stem(db: sqlite3.Connection, path: Path, name: str, price: int,
                owner: str, split_spec: str | None, parent_id: int | None = None,
                license_text: str = "Personal use only; contact artist for licensing.", published: bool = False) -> int:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise SatsfyError(f"Audio file does not exist: {path}")
    if price <= 0:
        raise SatsfyError("Price must be a positive number of sats.")
    if not name.strip():
        raise SatsfyError("Stem name cannot be empty.")
    if parent_id is not None:
        get_stem(db, parent_id)
    entries = parse_splits(split_spec or f"{owner}=100")
    cur = db.execute("INSERT INTO stems(name,path,sha256,price_sats,published,license,owner,parent_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (name.strip(), str(path), digest_file(path), price, int(published), license_text, owner.strip(), parent_id, now()))
    stem_id = int(cur.lastrowid)
    save_splits(db, stem_id, entries)
    return stem_id


def command_add(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    path = Path(args.path)
    name = args.name or path.stem.replace("_", " ").replace("-", " ")
    stem_id = create_stem(db, path, name, args.price, args.owner, args.splits, license_text=args.license, published=args.publish)
    print(f"Added stem #{stem_id}: {name}")
    print(f"SHA-256: {get_stem(db, stem_id)['sha256']}")


def command_derive(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    parent = get_stem(db, args.from_id)
    path = Path(args.path)
    name = args.name or path.stem.replace("_", " ").replace("-", " ")
    stem_id = create_stem(db, path, name, args.price, args.owner, args.splits, args.from_id, args.license, args.publish)
    print(f"Added derivative #{stem_id}: {name} (source stem #{parent['id']}: {parent['name']})")


def command_list(_args: argparse.Namespace, db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT id,name,price_sats,sha256,parent_id,published FROM stems ORDER BY id").fetchall()
    if not rows:
        print("Your library is empty. Add a stem with: satsfy add <audio-file> --price 100")
        return
    print(f"{'ID':>4}  {'PRICE':>12}  {'MARKET':<8}  {'NAME':<32}  {'SHA-256':<16}  SOURCE")
    for r in rows:
        source = f"#{r['parent_id']}" if r['parent_id'] else "—"
        market = "public" if r["published"] else "private"
        print(f"{r['id']:>4}  {r['price_sats']:>9} sats  {market:<8}  {r['name'][:32]:<32}  {r['sha256'][:16]}  {source}")


def command_show(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    print(f"Stem #{stem['id']}: {stem['name']}")
    print(f"  File: {stem['path']}")
    print(f"  Price: {stem['price_sats']} sats (invoice amount; no invoice created yet)")
    print(f"  Marketplace: {'published' if stem['published'] else 'private'}")
    print(f"  License: {stem['license']}")
    print(f"  SHA-256: {stem['sha256']}")
    print(f"  Created: {stem['created_at']}")
    if stem['parent_id']:
        parent = get_stem(db, stem['parent_id'])
        print(f"  Derived from: #{parent['id']} {parent['name']}")
    print("  Royalty shares:")
    for s in db.execute("SELECT recipient,basis_points,destination FROM splits WHERE stem_id=? ORDER BY ordinal", (args.id,)):
        dest = f" → {s['destination']}" if s['destination'] else " (no payout destination set)"
        print(f"    {s['recipient']}: {s['basis_points']/100:.2f}%{dest}")
    prov = db.execute("SELECT txid,noted_at FROM provenance WHERE stem_id=?", (args.id,)).fetchone()
    print(f"  Inscription note: {prov['txid'] if prov else 'none (not independently verified)'}")


def command_set_splits(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    get_stem(db, args.id)
    entries = parse_splits(args.shares)
    save_splits(db, args.id, entries)
    print(f"Saved {len(entries)} royalty shares for stem #{args.id}; total 100.00%.")


def command_publish(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    with db:
        db.execute("UPDATE stems SET published=? WHERE id=?", (int(args.state == "publish"), args.id))
    state = "published to the local marketplace" if args.state == "publish" else "removed from the local marketplace"
    print(f"Stem #{args.id} ({stem['name']}) {state}.")


def cln_call(cli: str, rpc_file: str, method: str, params: list[str], network: str | None) -> dict[str, Any]:
    if not rpc_file:
        raise SatsfyError("Set LIGHTNING_RPC or pass --rpc-file to connect Core Lightning.")
    if not shutil.which(cli) and not Path(cli).is_file():
        raise SatsfyError(f"Cannot find Core Lightning CLI '{cli}'. Install Core Lightning or pass --lightning-cli.")
    cmd = [cli, "--rpc-file", str(Path(rpc_file).expanduser()), "--json", "--keywords"]
    if network:
        cmd += [f"--{network}"]
    cmd += [method, *params]
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SatsfyError(f"Core Lightning RPC failed: {e}") from e
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SatsfyError(f"Core Lightning {method} failed: {detail[:500]}")
    try:
        obj = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise SatsfyError(f"Core Lightning returned invalid JSON: {result.stdout[:300]}") from e
    if not isinstance(obj, dict):
        raise SatsfyError("Core Lightning returned an unexpected response.")
    return obj


def command_invoice(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if args.expiry < 60:
        raise SatsfyError("Invoice expiry must be at least 60 seconds.")
    stem = get_stem(db, args.id)
    require_valid_splits(db, stem['id'])
    label = f"satsfy_{stem['id']}_{uuid.uuid4().hex[:16]}"
    description = f"Satsfy stem #{stem['id']}: {stem['name']}"[:120]
    invoice = cln_call(args.lightning_cli, args.rpc_file, "invoice",
                       [f"amount_msat={stem['price_sats']}sat", f"label={label}", f"description={description}", f"expiry={args.expiry}"], args.network)
    try:
        bolt11 = invoice["bolt11"]
        payment_hash = str(invoice["payment_hash"]).lower()
    except KeyError as e:
        raise SatsfyError("Core Lightning invoice response did not include bolt11 and payment_hash.") from e
    if not isinstance(bolt11, str) or not re.fullmatch(r"[0-9a-f]{64}", payment_hash):
        raise SatsfyError("Core Lightning invoice response did not include bolt11 and payment_hash.")
    with db:
        cur = db.execute("INSERT INTO invoices(stem_id,label,payment_hash,bolt11,amount_msat,status,created_at) VALUES(?,?,?,?,?,'unpaid',?)",
                         (stem['id'], label, payment_hash, bolt11, stem['price_sats'] * 1000, now()))
        snapshot_invoice_splits(db, int(cur.lastrowid), stem['id'])
    print(f"Invoice created for {stem['price_sats']} sats (stem #{stem['id']}).")
    print(f"Payment hash: {payment_hash}")
    print(f"BOLT11: {bolt11}")
    print("This is a normal single-payment invoice, not a hold invoice or per-chunk stream.")


def split_msats(total: int, shares: list[sqlite3.Row]) -> list[int]:
    # Integer largest-remainder allocation avoids floating-point rounding drift.
    raw = [divmod(total * row['basis_points'], 10000) for row in shares]
    base = [whole for whole, _remainder in raw]
    left = total - sum(base)
    order = sorted(range(len(raw)), key=lambda i: (raw[i][1], -i), reverse=True)
    for i in order[:left]:
        base[i] += 1
    return base


def secrets_token() -> str:
    return secrets.token_urlsafe(32)


def command_sync(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    pending = db.execute("SELECT * FROM invoices WHERE status='unpaid' ORDER BY id").fetchall()
    if not pending:
        print("No unpaid invoices to check.")
        return
    changed = 0
    for local in pending:
        response = cln_call(args.lightning_cli, args.rpc_file, "listinvoices", [f"label={local['label']}"], args.network)
        matches = response.get("invoices", [])
        if not matches:
            print(f"Invoice {local['label']}: not found on configured node; left unchanged.")
            continue
        remote = matches[0]
        status = remote.get("status")
        if status not in ("unpaid", "paid", "expired"):
            print(f"Invoice {local['label']}: unknown node status {status!r}; left unchanged.")
            continue
        if status == "paid":
            paid, received = record_paid_invoice(db, local, remote)
            print(f"Invoice {local['label']}: paid {format_amount(received)}; royalty credits recorded.")
            print("  Credits are ledger entries only; no onward payments were sent.")
            changed += int(paid)
        else:
            with db:
                db.execute("UPDATE invoices SET status=? WHERE id=?", (status, local['id']))
            print(f"Invoice {local['label']}: {status}.")
            changed += 1
    print(f"Updated {changed} invoice(s).")


def parse_msat(value: Any) -> int:
    """Accept an integer millisatoshi count or a Core Lightning amount string."""
    if isinstance(value, bool) or value is None:
        raise SatsfyError(f"Invalid millisatoshi amount: {value!r}.")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, str):
        text = value.strip().lower()
        multiplier = 1
        if text.endswith("msat"):
            text = text[:-4].strip()
        elif text.endswith("sat"):
            text = text[:-3].strip()
            multiplier = 1000
        if not re.fullmatch(r"\d+", text):
            raise SatsfyError(f"Invalid millisatoshi amount: {value!r}.")
        amount = int(text) * multiplier
    else:
        raise SatsfyError(f"Invalid millisatoshi amount: {value!r}.")
    if amount < 0:
        raise SatsfyError("Received amount cannot be negative.")
    return amount


def record_paid_invoice(db: sqlite3.Connection, local: sqlite3.Row, remote: dict[str, Any]) -> tuple[bool, int]:
    """Record a node-confirmed receipt once and credit its configured shares."""
    try:
        received = parse_msat(remote.get("amount_received_msat"))
    except SatsfyError as e:
        raise SatsfyError(f"Node returned an invalid received amount for {local['label']}.") from e
    if local["status"] == "paid":
        return False, received
    shares = db.execute("SELECT * FROM invoice_splits WHERE invoice_id=? ORDER BY ordinal", (local['id'],)).fetchall()
    if not shares:  # Existing invoice created before split snapshots were introduced.
        shares = db.execute("SELECT * FROM splits WHERE stem_id=? ORDER BY ordinal", (local['stem_id'],)).fetchall()
    if not shares or sum(x['basis_points'] for x in shares) != 10000:
        raise SatsfyError(f"Stem #{local['stem_id']} has invalid royalty split data; payment status not recorded.")
    credits = split_msats(received, shares)
    raw_paid = remote.get("paid_at", time.time())
    try:
        paid_at = datetime.fromtimestamp(int(raw_paid), timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        paid_at = now()
    with db:
        updated = db.execute("UPDATE invoices SET status='paid',paid_at=? WHERE id=? AND status='unpaid'", (paid_at, local['id'])).rowcount
        if updated:
            for share, amount in zip(shares, credits):
                db.execute("INSERT INTO royalty_credits(invoice_id,recipient,destination,amount_msat,created_at) VALUES(?,?,?,?,?)",
                           (local['id'], share['recipient'], share['destination'], amount, paid_at))
    return bool(updated), received


def snapshot_invoice_splits(db: sqlite3.Connection, invoice_id: int, stem_id: int) -> None:
    shares = db.execute("SELECT ordinal,recipient,basis_points,destination FROM splits WHERE stem_id=? ORDER BY ordinal", (stem_id,)).fetchall()
    if not shares or sum(row['basis_points'] for row in shares) != 10000:
        raise SatsfyError(f"Stem #{stem_id} has invalid royalty shares; invoice was not saved.")
    db.executemany("INSERT INTO invoice_splits(invoice_id,ordinal,recipient,basis_points,destination) VALUES(?,?,?,?,?)",
                   [(invoice_id, row['ordinal'], row['recipient'], row['basis_points'], row['destination']) for row in shares])


def require_valid_splits(db: sqlite3.Connection, stem_id: int) -> None:
    shares = db.execute("SELECT basis_points FROM splits WHERE stem_id=?", (stem_id,)).fetchall()
    if not shares or sum(row['basis_points'] for row in shares) != 10000:
        raise SatsfyError(f"Stem #{stem_id} has invalid royalty shares; invoice was not created.")


def get_remote_invoice(args: argparse.Namespace, local: sqlite3.Row) -> dict[str, Any] | None:
    response = cln_call(args.lightning_cli, args.rpc_file, "listinvoices", [f"label={local['label']}"], args.network)
    matches = response.get("invoices", [])
    if not matches:
        return None
    remote = matches[0]
    if remote.get("payment_hash") != local["payment_hash"]:
        raise SatsfyError("Core Lightning returned an invoice with an unexpected payment hash.")
    return remote


def audio_duration(path: str) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise SatsfyError("Pay-per-chunk streaming needs ffprobe. Install ffmpeg (which includes ffprobe).")
    try:
        result = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
                                check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SatsfyError(f"Could not inspect audio duration: {e}") from e
    try:
        duration = float(result.stdout.strip())
    except ValueError as e:
        raise SatsfyError(f"Could not read audio duration: {result.stderr.strip()[:300]}") from e
    if result.returncode or not math.isfinite(duration) or duration <= 0:
        raise SatsfyError("Audio file has no valid duration.")
    return duration


def create_stream_invoice(db: sqlite3.Connection, args: argparse.Namespace,
                          stream: sqlite3.Row, chunk_index: int) -> dict[str, str]:
    stem = get_stem(db, stream['stem_id'])
    require_valid_splits(db, stem['id'])
    label = f"satsfy_stream_{stream['id']}_{chunk_index}_{uuid.uuid4().hex[:12]}"
    desc = f"Satsfy stream #{stream['id']} chunk {chunk_index + 1}"
    result = cln_call(args.lightning_cli, args.rpc_file, "invoice",
                      [f"amount_msat={stream['price_sats']}sat", f"label={label}", f"description={desc}", f"expiry={args.invoice_expiry}"], args.network)
    bolt11, payment_hash = result.get("bolt11"), result.get("payment_hash")
    if not isinstance(bolt11, str) or not isinstance(payment_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", payment_hash):
        raise SatsfyError("Core Lightning returned an invalid invoice response.")
    with db:
        cur = db.execute("INSERT INTO invoices(stem_id,label,payment_hash,bolt11,amount_msat,stream_id,chunk_index,status,created_at) VALUES(?,?,?,?,?,?,?,'unpaid',?)",
                         (stem['id'], label, payment_hash.lower(), bolt11, stream['price_sats'] * 1000, stream['id'], chunk_index, now()))
        invoice_id = int(cur.lastrowid)
        snapshot_invoice_splits(db, invoice_id, stem['id'])
        db.execute("INSERT INTO stream_chunks(stream_id,chunk_index,invoice_id) VALUES(?,?,?) ON CONFLICT(stream_id,chunk_index) DO UPDATE SET invoice_id=excluded.invoice_id",
                   (stream['id'], chunk_index, invoice_id))
    return {"bolt11": bolt11, "payment_hash": payment_hash.lower(), "status_url": "/api/streams/status"}


def authorize_stream(db: sqlite3.Connection, authorization: str) -> tuple[sqlite3.Row, str]:
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token or len(token) > 160:
        raise SatsfyError("Provide the stream token in the Authorization: Bearer header.")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    stream = db.execute("SELECT * FROM streams WHERE access_hash=?", (token_hash,)).fetchone()
    if not stream:
        raise SatsfyError("Unknown stream token.")
    return stream, token


def command_serve(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    httpd = make_server(args)
    host, port = httpd.server_address[:2]
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: server is bound to a non-loopback interface. Put it behind HTTPS and a firewall before public use.", file=sys.stderr)
    print(f"Satsfy marketplace listening at http://{host}:{port}")
    print("GET /api/stems · POST /api/stems/{id}/invoice · GET /api/invoices/{payment_hash}")
    print("Paid downloads are bearer links. Keep this server private or put it behind HTTPS/TLS.")
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping Satsfy marketplace.")
    finally:
        httpd.server_close()


def make_server(args: argparse.Namespace):
    import threading
    from collections import defaultdict
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import quote

    if args.port < 0 or args.port > 65535:
        raise SatsfyError("Port must be from 0 to 65535. Use 0 to ask the OS for a free port.")
    if args.poll_expiry < 60:
        raise SatsfyError("Download-link lifetime must be at least 60 seconds.")
    if args.invoice_expiry < 60:
        raise SatsfyError("Invoice expiry must be at least 60 seconds.")
    if not 1 <= args.stream_chunk_seconds <= 60:
        raise SatsfyError("Stream chunk length must be 1–60 seconds.")
    if args.stream_chunk_price < 1:
        raise SatsfyError("Stream chunk price must be at least 1 sat.")
    if args.rate_limit < 1:
        raise SatsfyError("Invoice request rate limit must be at least 1 per minute.")
    db_path = Path(args.db).expanduser().resolve()
    requests_by_ip: dict[str, list[float]] = defaultdict(list)
    request_lock = threading.Lock()

    def chunk_payload(stream: sqlite3.Row, chunk_index: int, invoice: dict[str, str]) -> dict[str, Any]:
        return {"chunk_index": chunk_index, "chunk_seconds": stream["chunk_seconds"],
                "chunk_price_sats": stream["price_sats"], **invoice}

    class Handler(BaseHTTPRequestHandler):
        server_version = "Satsfy/1.0"

        def log_message(self, fmt: str, *items: Any) -> None:
            if args.access_log:
                super().log_message(fmt, *items)

        def reply_json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def reply_error(self, detail: BaseException) -> None:
            print(f"satsfy: request failed: {type(detail).__name__}: {detail}", file=sys.stderr)
            self.reply_json(500, {"error": "Internal server error."})

        def limited(self) -> bool:
            key = self.client_address[0]
            current = time.time()
            with request_lock:
                recent = [t for t in requests_by_ip[key] if current - t < 60]
                if len(recent) >= args.rate_limit:
                    requests_by_ip[key] = recent
                    return True
                recent.append(current)
                requests_by_ip[key] = recent
                return False

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            try:
                if path in {"/", "/styles.css", "/frontend.js", "/README.md"}:
                    static_files = {"/": ("index.html", "text/html; charset=utf-8"),
                                    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                                    "/frontend.js": ("frontend.js", "text/javascript; charset=utf-8"),
                                    "/README.md": ("README.md", "text/plain; charset=utf-8")}
                    filename, content_type = static_files[path]
                    data = (Path(__file__).parent / filename).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path == "/api/stems":
                    with database(db_path) as db2:
                        stems = db2.execute("SELECT id,name,price_sats,sha256,license,owner FROM stems WHERE published=1 ORDER BY id").fetchall()
                    self.reply_json(200, {"stems": [dict(r) for r in stems]})
                    return
                match = re.fullmatch(r"/api/stems/(\d+)", path)
                if match:
                    with database(db_path) as db2:
                        stem = db2.execute("SELECT id,name,price_sats,sha256,license,owner FROM stems WHERE id=? AND published=1", (int(match.group(1)),)).fetchone()
                    if not stem:
                        self.reply_json(404, {"error": "Stem not found."}); return
                    self.reply_json(200, dict(stem)); return
                if path == "/api/streams/status":
                    with database(db_path) as db2:
                        stream, _token = authorize_stream(db2, self.headers.get("Authorization", ""))
                        if stream['status'] != 'active':
                            self.reply_json(200, {"status": stream['status']}); return
                        current = db2.execute("SELECT c.chunk_index,i.* FROM stream_chunks c JOIN invoices i ON i.id=c.invoice_id WHERE c.stream_id=? ORDER BY c.chunk_index DESC LIMIT 1", (stream['id'],)).fetchone()
                        if not current:
                            self.reply_json(500, {"error": "Stream has no current invoice."}); return
                        remote = get_remote_invoice(args, current)
                        if not remote:
                            self.reply_json(404, {"error": "Stream invoice is missing from the configured Lightning node."}); return
                        status = remote.get("status")
                        if status == "paid":
                            _first_record, received = record_paid_invoice(db2, current, remote)
                            token = secrets_token()
                            expires = int(time.time()) + args.poll_expiry
                            with db2:
                                db2.execute("DELETE FROM stream_chunk_downloads WHERE expires_at < ?", (int(time.time()),))
                                db2.execute("INSERT INTO stream_chunk_downloads(token_hash,stream_id,chunk_index,expires_at,created_at) VALUES(?,?,?,?,?)",
                                            (hashlib.sha256(token.encode()).hexdigest(), stream['id'], current['chunk_index'], expires, now()))
                            self.reply_json(200, {"status": "paid", "chunk_index": current['chunk_index'], "received_msat": received,
                                                  "chunk_url": f"/api/stream-chunks/{token}", "chunk_expires_at": expires,
                                                  "can_continue": current['chunk_index'] + 1 < stream['chunk_count']})
                        elif status in ("unpaid", "expired"):
                            if status == "expired":
                                with db2:
                                    db2.execute("UPDATE invoices SET status='expired' WHERE id=? AND status='unpaid'", (current['id'],))
                            self.reply_json(200, {"status": status, "chunk_index": current['chunk_index'], "bolt11": current['bolt11']})
                        else:
                            self.reply_json(502, {"error": "Lightning node returned an unknown invoice status."})
                    return
                match = re.fullmatch(r"/api/invoices/([0-9a-fA-F]{64})", path)
                if match:
                    with database(db_path) as db2:
                        local = db2.execute("SELECT * FROM invoices WHERE payment_hash=?", (match.group(1).lower(),)).fetchone()
                        if not local:
                            self.reply_json(404, {"error": "Invoice not found."}); return
                        remote = get_remote_invoice(args, local)
                        if not remote:
                            self.reply_json(404, {"error": "Invoice is missing from the configured Lightning node."}); return
                        status = remote.get("status")
                        if status == "paid":
                            _first_record, received = record_paid_invoice(db2, local, remote)
                            token = secrets_token()
                            expires = int(time.time()) + args.poll_expiry
                            with db2:
                                db2.execute("DELETE FROM downloads WHERE expires_at < ?", (int(time.time()),))
                                db2.execute("INSERT INTO downloads(token_hash,invoice_id,expires_at,created_at) VALUES(?,?,?,?)",
                                            (hashlib.sha256(token.encode()).hexdigest(), local['id'], expires, now()))
                            self.reply_json(200, {"status": "paid", "received_msat": received,
                                                  "download_url": f"/download/{token}", "download_expires_at": expires})
                        elif status in ("unpaid", "expired"):
                            if status == "expired":
                                with db2:
                                    db2.execute("UPDATE invoices SET status='expired' WHERE id=? AND status='unpaid'", (local['id'],))
                            self.reply_json(200, {"status": status})
                        else:
                            self.reply_json(502, {"error": "Lightning node returned an unknown invoice status."})
                    return
                match = re.fullmatch(r"/api/stream-chunks/([A-Za-z0-9_-]{32,64})", path)
                if match:
                    token_hash = hashlib.sha256(match.group(1).encode()).hexdigest()
                    with database(db_path) as db2:
                        grant = db2.execute(
                            "SELECT d.chunk_index,d.expires_at,st.chunk_seconds,s.path,s.sha256 "
                            "FROM stream_chunk_downloads d "
                            "JOIN streams st ON st.id=d.stream_id "
                            "JOIN stems s ON s.id=st.stem_id "
                            "WHERE d.token_hash=?",
                            (token_hash,),
                        ).fetchone()
                    if not grant or grant['expires_at'] < int(time.time()):
                        self.reply_json(403, {"error": "Chunk access link is invalid or expired."}); return
                    source = Path(grant['path'])
                    if not source.is_file():
                        self.reply_json(410, {"error": "The source file is no longer available."}); return
                    if not hmac.compare_digest(digest_file(source), grant['sha256']):
                        self.reply_json(409, {"error": "The source file has changed since it was cataloged."}); return
                    ffmpeg = shutil.which("ffmpeg")
                    if not ffmpeg:
                        self.reply_json(503, {"error": "Chunk streaming requires ffmpeg on the server."}); return
                    try:
                        start = grant['chunk_index'] * grant['chunk_seconds']
                        result = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", str(start), "-i", str(source),
                                                 "-t", str(grant['chunk_seconds']), "-vn", "-codec:a", "libmp3lame", "-b:a", "64k", "-f", "mp3", "pipe:1"],
                                                check=False, capture_output=True, timeout=120)
                    except (OSError, subprocess.TimeoutExpired) as e:
                        self.reply_json(503, {"error": f"Could not render stream chunk: {str(e)[:200]}"}); return
                    if result.returncode or not result.stdout:
                        self.reply_json(500, {"error": f"Could not render stream chunk: {result.stderr.decode(errors='replace')[:200]}"}); return
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.send_header("Content-Length", str(len(result.stdout)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers(); self.wfile.write(result.stdout); return
                match = re.fullmatch(r"/download/([A-Za-z0-9_-]{32,64})", path)
                if match:
                    token_hash = hashlib.sha256(match.group(1).encode()).hexdigest()
                    with database(db_path) as db2:
                        grant = db2.execute("SELECT d.expires_at,i.status,s.path,s.name,s.sha256 FROM downloads d JOIN invoices i ON i.id=d.invoice_id JOIN stems s ON s.id=i.stem_id WHERE d.token_hash=?", (token_hash,)).fetchone()
                    if not grant or grant['expires_at'] < int(time.time()) or grant['status'] != 'paid':
                        self.reply_json(403, {"error": "Download link is invalid or expired. Check your paid invoice status for a fresh link."}); return
                    source = Path(grant['path'])
                    if not source.is_file():
                        self.reply_json(410, {"error": "The source file is no longer available."}); return
                    if not hmac.compare_digest(digest_file(source), grant['sha256']):
                        self.reply_json(409, {"error": "The source file has changed since it was cataloged. Re-add the file before selling it."}); return
                    name = quote(source.name)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(source.stat().st_size))
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    with source.open("rb") as f:
                        shutil.copyfileobj(f, self.wfile, length=1024 * 1024)
                    return
                self.reply_json(404, {"error": "Not found."})
            except SatsfyError as e:
                self.reply_json(503, {"error": str(e)})
            except (OSError, sqlite3.Error) as e:
                self.reply_error(e)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            post_path = unquote(parsed.path)
            session_match = re.fullmatch(r"/api/sessions/(\d+)/requests", post_path)
            if session_match:
                if self.limited():
                    self.reply_json(429, {"error": "Request rate limit reached. Try again later."}); return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 1 or length > 2048:
                        self.reply_json(413, {"error": "Request body must be between 1 and 2048 bytes."}); return
                    try:
                        body = json.loads(self.rfile.read(length))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        self.reply_json(400, {"error": "Request body must be valid JSON."}); return
                    if not isinstance(body, dict) or not isinstance(body.get("request"), str):
                        self.reply_json(400, {"error": "JSON body needs a string 'request' field."}); return
                    request_text = body['request'].strip()
                    requester = body.get("requester", "Anonymous")
                    if not isinstance(requester, str):
                        self.reply_json(400, {"error": "Requester must be a string."}); return
                    if not request_text or len(request_text) > 500 or len(requester) > 80:
                        self.reply_json(400, {"error": "Request must be 1–500 chars and requester 80 chars or fewer."}); return
                    scheme, _, token = self.headers.get("Authorization", "").partition(" ")
                    token_hash = hashlib.sha256(token.encode()).hexdigest() if scheme.casefold() == "bearer" and token else ""
                    with database(db_path) as db2:
                        session = db2.execute("SELECT id FROM sessions WHERE id=? AND access_hash=? AND status='active'",
                                              (int(session_match.group(1)), token_hash)).fetchone()
                        if not session:
                            self.reply_json(403, {"error": "Invalid token or session is no longer active."}); return
                        with db2:
                            cur = db2.execute("INSERT INTO session_requests(session_id,requester,request,status,created_at) VALUES(?,?,?,'queued',?)",
                                              (session['id'], requester.strip() or "Anonymous", request_text, now()))
                        self.reply_json(201, {"request_id": cur.lastrowid, "status": "queued"})
                    return
                except (OSError, sqlite3.Error, ValueError) as e:
                    self.reply_error(e); return
            match = re.fullmatch(r"/api/stems/(\d+)/stream", post_path)
            if match:
                if self.limited():
                    self.reply_json(429, {"error": "Invoice creation rate limit reached. Try again later."}); return
                try:
                    with database(db_path) as db2:
                        stem = db2.execute("SELECT * FROM stems WHERE id=? AND published=1", (int(match.group(1)),)).fetchone()
                        if not stem:
                            self.reply_json(404, {"error": "Stem not found."}); return
                        require_valid_splits(db2, stem['id'])
                        chunk_count = math.ceil(audio_duration(stem['path']) / args.stream_chunk_seconds)
                        token = secrets_token()
                        with db2:
                            cur = db2.execute("INSERT INTO streams(access_hash,stem_id,chunk_seconds,price_sats,chunk_count,status,created_at) VALUES(?,?,?,?,?,'active',?)",
                                              (hashlib.sha256(token.encode()).hexdigest(), stem['id'], args.stream_chunk_seconds, args.stream_chunk_price, chunk_count, now()))
                        stream = db2.execute("SELECT * FROM streams WHERE id=?", (cur.lastrowid,)).fetchone()
                        invoice = create_stream_invoice(db2, args, stream, 0)
                        self.reply_json(201, {"stream_token": token, "chunk_count": chunk_count, **chunk_payload(stream, 0, invoice)})
                    return
                except SatsfyError as e:
                    self.reply_json(503, {"error": str(e)}); return
                except (OSError, sqlite3.Error) as e:
                    self.reply_error(e); return
            if post_path == "/api/streams/next":
                if self.limited():
                    self.reply_json(429, {"error": "Invoice creation rate limit reached. Try again later."}); return
                try:
                    with database(db_path) as db2:
                        stream, _token = authorize_stream(db2, self.headers.get("Authorization", ""))
                        if stream['status'] != 'active':
                            self.reply_json(409, {"status": stream['status']}); return
                        current = db2.execute("SELECT c.chunk_index,i.* FROM stream_chunks c JOIN invoices i ON i.id=c.invoice_id WHERE c.stream_id=? ORDER BY c.chunk_index DESC LIMIT 1", (stream['id'],)).fetchone()
                        if not current:
                            self.reply_json(500, {"error": "Stream has no current invoice."}); return
                        if current['status'] == 'unpaid':
                            remote = get_remote_invoice(args, current)
                            if not remote:
                                self.reply_json(404, {"error": "Stream invoice is missing from the configured Lightning node."}); return
                            status = remote.get("status")
                            if status == 'paid':
                                record_paid_invoice(db2, current, remote)
                                current = db2.execute("SELECT c.chunk_index,i.* FROM stream_chunks c JOIN invoices i ON i.id=c.invoice_id WHERE c.stream_id=? ORDER BY c.chunk_index DESC LIMIT 1", (stream['id'],)).fetchone()
                            elif status == 'expired':
                                with db2:
                                    db2.execute("UPDATE invoices SET status='expired' WHERE id=?", (current['id'],))
                                current = db2.execute("SELECT c.chunk_index,i.* FROM stream_chunks c JOIN invoices i ON i.id=c.invoice_id WHERE c.stream_id=? ORDER BY c.chunk_index DESC LIMIT 1", (stream['id'],)).fetchone()
                            else:
                                self.reply_json(409, {"error": "Pay the current chunk invoice before requesting the next chunk."}); return
                        if current['status'] == 'expired':
                            invoice = create_stream_invoice(db2, args, stream, current['chunk_index'])
                            self.reply_json(201, chunk_payload(stream, current['chunk_index'], invoice)); return
                        next_index = current['chunk_index'] + 1
                        if next_index >= stream['chunk_count']:
                            with db2:
                                db2.execute("UPDATE streams SET status='finished' WHERE id=?", (stream['id'],))
                            self.reply_json(200, {"status": "finished"}); return
                        invoice = create_stream_invoice(db2, args, stream, next_index)
                        self.reply_json(201, chunk_payload(stream, next_index, invoice))
                    return
                except SatsfyError as e:
                    self.reply_json(503, {"error": str(e)}); return
                except (OSError, sqlite3.Error) as e:
                    self.reply_error(e); return
            match = re.fullmatch(r"/api/stems/(\d+)/invoice", post_path)
            if not match:
                self.reply_json(404, {"error": "Not found."}); return
            if self.limited():
                self.reply_json(429, {"error": "Invoice creation rate limit reached. Try again later."}); return
            try:
                with database(db_path) as db2:
                    stem = db2.execute("SELECT * FROM stems WHERE id=? AND published=1", (int(match.group(1)),)).fetchone()
                    if not stem:
                        self.reply_json(404, {"error": "Stem not found."}); return
                    require_valid_splits(db2, stem['id'])
                    label = f"satsfy_{stem['id']}_{uuid.uuid4().hex[:16]}"
                    description = f"Satsfy stem #{stem['id']}: {stem['name']}"[:120]
                    result = cln_call(args.lightning_cli, args.rpc_file, "invoice",
                                      [f"amount_msat={stem['price_sats']}sat", f"label={label}", f"description={description}", f"expiry={args.invoice_expiry}"], args.network)
                    bolt11, payment_hash = result.get("bolt11"), result.get("payment_hash")
                    if not isinstance(bolt11, str) or not isinstance(payment_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", payment_hash):
                        raise SatsfyError("Core Lightning returned an invalid invoice response.")
                    with db2:
                        cur = db2.execute("INSERT INTO invoices(stem_id,label,payment_hash,bolt11,amount_msat,status,created_at) VALUES(?,?,?,?,?,'unpaid',?)",
                                          (stem['id'], label, payment_hash.lower(), bolt11, stem['price_sats'] * 1000, now()))
                        snapshot_invoice_splits(db2, int(cur.lastrowid), stem['id'])
                    self.reply_json(201, {"stem_id": stem['id'], "amount_sats": stem['price_sats'], "bolt11": bolt11,
                                          "payment_hash": payment_hash.lower(), "status_url": f"/api/invoices/{payment_hash.lower()}"})
            except SatsfyError as e:
                self.reply_json(503, {"error": str(e)})
            except (OSError, sqlite3.Error, KeyError) as e:
                self.reply_error(e)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    return httpd


def command_invoices(_args: argparse.Namespace, db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT i.id,i.label,i.amount_msat,i.status,i.created_at,s.name FROM invoices i JOIN stems s ON s.id=i.stem_id ORDER BY i.id DESC").fetchall()
    if not rows:
        print("No Lightning invoices recorded.")
        return
    print(f"{'ID':>4}  {'STATUS':<8}  {'AMOUNT':>13}  STEM")
    for r in rows:
        print(f"{r['id']:>4}  {r['status']:<8}  {format_amount(r['amount_msat']):>13}  {r['name']}")


def command_credits(_args: argparse.Namespace, db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT recipient,destination,SUM(amount_msat) amount FROM royalty_credits GROUP BY recipient,destination ORDER BY recipient").fetchall()
    if not rows:
        print("No confirmed payments or royalty credits yet.")
        return
    print("Confirmed royalty credits (unpaid balances are informational; nothing is forwarded):")
    for r in rows:
        dest = r['destination'] or "destination not configured"
        print(f"  {r['recipient']:<24} {format_amount(r['amount']):>14}  {dest}")


def command_preview(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SatsfyError("Preview rendering needs ffmpeg. Install ffmpeg or use 'play' to open the full source file in a local player.")
    output = Path(args.output).expanduser().resolve() if args.output else Path.cwd() / f"satsfy-stem-{args.id}-preview.mp3"
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", str(args.start), "-i", stem['path'], "-t", str(args.seconds), "-vn", "-codec:a", "libmp3lame", "-b:a", "96k", "-y", str(output)]
    result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=300)
    if result.returncode:
        raise SatsfyError(f"ffmpeg could not create preview: {(result.stderr or '').strip()[:400]}")
    print(f"Preview written to {output}")


def command_play(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    player = args.player or next((shutil.which(x) for x in ("ffplay", "mpv", "afplay") if shutil.which(x)), None)
    if not player:
        print(stem['path'])
        raise SatsfyError("No audio player found. Install ffplay or mpv; the source path is printed above.")
    cmd = [player, "-nodisp", "-autoexit", stem['path']] if Path(player).name == "ffplay" else [player, stem['path']]
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        raise SatsfyError(f"Audio player exited with status {e.returncode}.") from e


def command_provenance_note(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    if not TXID_RE.fullmatch(args.txid):
        raise SatsfyError("Transaction id must be exactly 64 hexadecimal characters.")
    with db:
        db.execute("INSERT INTO provenance(stem_id,txid,noted_at) VALUES(?,?,?) ON CONFLICT(stem_id) DO UPDATE SET txid=excluded.txid,noted_at=excluded.noted_at",
                   (args.id, args.txid.lower(), now()))
    print(f"Recorded transaction reference for stem #{args.id} ({stem['name']}).")
    print("The reference is not independently verified as an Ordinals inscription.")


def command_nostr_draft(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    content = f"New music: {stem['name']} — {stem['price_sats']} sats. #BitcoinMusic #Satsfy"
    tags = [["t", "music"], ["t", "bitcoin"], ["t", "Satsfy"]]
    for spec in args.zap_recipient:
        parts = spec.split(",")
        if len(parts) != 3:
            raise SatsfyError("Zap recipients use PUBKEY_HEX,RELAY_URL,WEIGHT.")
        pubkey, relay, weight = (x.strip() for x in parts)
        if not re.fullmatch(r"[0-9a-fA-F]{64}", pubkey) or not relay.startswith("wss://") or not weight.isdigit() or int(weight) <= 0:
            raise SatsfyError(f"Invalid zap recipient: {spec}")
        tags.append(["zap", pubkey.lower(), relay, str(int(weight))])
    event = {"kind": 1, "created_at": int(time.time()), "tags": tags, "content": content,
             "pubkey": None, "id": None, "sig": None, "signed": False}
    out = Path(args.output).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(event, indent=2) + "\n", encoding="utf-8")
    print(f"Unsigned Nostr event draft written to {out}. It was not signed or published.")


def command_nostr_publish(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    nak = shutil.which(args.nak)
    if not nak:
        raise SatsfyError(f"Cannot find Nostr Army Knife ('{args.nak}'). Install NAK and retry.")
    if not os.environ.get("NOSTR_SECRET_KEY"):
        raise SatsfyError("Set NOSTR_SECRET_KEY in your shell using your NAK-supported signer/key before publishing.")
    if not args.relay:
        raise SatsfyError("Add at least one --relay wss://... destination.")
    cmd = [nak, "event", "-k", "1", "-c", f"New music: {stem['name']} — {stem['price_sats']} sats. #BitcoinMusic #Satsfy"]
    tags = [["t", "music"], ["t", "bitcoin"], ["t", "Satsfy"]]
    for spec in args.zap_recipient:
        parts = spec.split(",")
        if len(parts) != 3:
            raise SatsfyError("Zap recipients use PUBKEY_HEX,RELAY_URL,WEIGHT.")
        pubkey, relay, weight = (x.strip() for x in parts)
        if not re.fullmatch(r"[0-9a-fA-F]{64}", pubkey) or not relay.startswith("wss://") or not weight.isdigit() or int(weight) <= 0:
            raise SatsfyError(f"Invalid zap recipient: {spec}")
        tags.append(["zap", pubkey.lower(), relay, str(int(weight))])
    for tag in tags:
        cmd.extend(["--tag", tag[0] + "=" + ";".join(tag[1:])])
    for relay in args.relay:
        if not relay.startswith("wss://"):
            raise SatsfyError(f"Relay must use wss://: {relay}")
        cmd.append(relay)
    try:
        result = subprocess.run(cmd, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SatsfyError(f"NAK could not publish the event: {e}") from e
    if result.returncode:
        raise SatsfyError(f"NAK publish failed with exit status {result.returncode}.")
    print("Release event signed by NAK and submitted to the requested relays.")


def command_session_start(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if not args.name.strip():
        raise SatsfyError("Session name cannot be empty.")
    token = secrets_token()
    with db:
        cur = db.execute("INSERT INTO sessions(name,access_hash,status,created_at) VALUES(?,?,'active',?)",
                         (args.name.strip(), hashlib.sha256(token.encode()).hexdigest(), now()))
    print(f"Started local production session #{cur.lastrowid}: {args.name.strip()}")
    print(f"Listener request token (share privately over HTTPS): {token}")
    print("The listener API queues requests; it does not accept or verify Lightning payments.")


def command_session_list(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    query = "SELECT id,name,status,created_at FROM sessions"
    values: tuple[Any, ...] = ()
    if args.active:
        query += " WHERE status='active'"
    query += " ORDER BY id DESC"
    rows = db.execute(query, values).fetchall()
    if not rows:
        print("No production sessions yet."); return
    for row in rows:
        print(f"#{row['id']} [{row['status']}] {row['name']} · started {row['created_at']}")
        for req in db.execute("SELECT id,requester,request,status FROM session_requests WHERE session_id=? ORDER BY id", (row['id'],)):
            print(f"  #{req['id']} [{req['status']}] {req['requester']}: {req['request']}")


def command_session_request(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    session = db.execute("SELECT * FROM sessions WHERE id=? AND status='active'", (args.session_id,)).fetchone()
    if not session:
        raise SatsfyError(f"No active production session with id {args.session_id}.")
    request = " ".join(args.request).strip()
    if not request or len(request) > 500:
        raise SatsfyError("Request must be 1–500 characters.")
    if len(args.requester) > 80:
        raise SatsfyError("Requester name must be 80 characters or fewer.")
    with db:
        cur = db.execute("INSERT INTO session_requests(session_id,requester,request,status,created_at) VALUES(?,?,?,'queued',?)",
                         (args.session_id, args.requester.strip() or "Anonymous", request, now()))
    print(f"Queued request #{cur.lastrowid} for session #{args.session_id}.")


def command_session_handle(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if args.action == "end":
        with db:
            updated = db.execute("UPDATE sessions SET status='ended',ended_at=? WHERE id=? AND status='active'", (now(), args.session_id)).rowcount
        if not updated:
            raise SatsfyError(f"No active session with id {args.session_id}.")
        print(f"Ended production session #{args.session_id}."); return
    request = db.execute("SELECT * FROM session_requests WHERE id=? AND session_id=? AND status='queued'", (args.request_id, args.session_id)).fetchone()
    if not request:
        raise SatsfyError("Queued request not found for that session.")
    status = "completed" if args.action == "complete" else "rejected"
    with db:
        db.execute("UPDATE session_requests SET status=?,handled_at=? WHERE id=?", (status, now(), args.request_id))
    print(f"Marked request #{args.request_id} {status}.")


def command_generate(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    parent = get_stem(db, args.id)
    try:
        import torchaudio
        from audiocraft.data.audio import audio_write
        from audiocraft.models import MusicGen
    except ImportError as e:
        raise SatsfyError("AI generation needs AudioCraft and PyTorch. See the optional MusicGen setup in README.md.") from e
    if args.seconds < 1 or args.seconds > 30:
        raise SatsfyError("MusicGen generation length must be 1–30 seconds.")
    output = Path(args.output).expanduser().resolve().with_suffix(".wav") if args.output else Path.cwd() / "satsfy-variations" / f"stem-{args.id}-{uuid.uuid4().hex[:8]}.wav"
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        model = MusicGen.get_pretrained(args.model)
        model.set_generation_params(duration=args.seconds)
        if args.model.endswith("melody") or args.model.endswith("melody-large") or "musicgen-melody" in args.model:
            melody, sample_rate = torchaudio.load(parent['path'])
            melody = melody.unsqueeze(0)
            generated = model.generate_with_chroma([args.prompt], melody, sample_rate)
        else:
            generated = model.generate([args.prompt])
        audio_write(str(output.with_suffix("")), generated[0].detach().cpu(), model.sample_rate,
                    strategy="loudness", loudness_compressor=True)
    except Exception as e:
        raise SatsfyError(f"MusicGen failed: {e}") from e
    if not output.is_file():
        raise SatsfyError("MusicGen completed without creating the expected WAV file.")
    parent_splits = db.execute("SELECT recipient,basis_points,destination FROM splits WHERE stem_id=? ORDER BY ordinal", (args.id,)).fetchall()
    split_spec = ",".join(f"{row['recipient']}={row['basis_points']/100:.2f}" + (f"@{row['destination']}" if row['destination'] else "") for row in parent_splits)
    child_id = create_stem(db, output, args.name or f"{parent['name']} variation", args.price,
                           parent['owner'], split_spec, args.id,
                           "Derivative created with local MusicGen; source stem attribution retained.", args.publish)
    print(f"Created MusicGen derivative #{child_id} from stem #{args.id}: {output}")


def command_ledger(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT i.id,s.name,i.status,i.amount_msat,i.paid_at FROM invoices i JOIN stems s ON s.id=i.stem_id WHERE i.status='paid' ORDER BY i.id DESC").fetchall()
    if not rows:
        print("No confirmed Lightning receipts in the local ledger.")
        return
    for row in rows:
        print(f"Invoice #{row['id']} · {row['name']} · {format_amount(row['amount_msat'])} requested · paid {row['paid_at']}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="satsfy", description="Local-first music stem catalog and Lightning invoice ledger")
    p.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"SQLite database (default: {DEFAULT_DB})")
    p.add_argument("--lightning-cli", default=os.environ.get("LIGHTNING_CLI", "lightning-cli"), help="Core Lightning CLI executable")
    p.add_argument("--rpc-file", default=os.environ.get("LIGHTNING_RPC", ""), help="Core Lightning RPC socket path (or set LIGHTNING_RPC)")
    p.add_argument("--network", choices=("bitcoin", "testnet", "testnet4", "signet", "regtest"), default=os.environ.get("LIGHTNING_NETWORK"), help="Optional Core Lightning network selector")
    sub = p.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="Add an audio stem to your local catalog")
    add.add_argument("path"); add.add_argument("--name"); add.add_argument("--price", type=int, required=True)
    add.add_argument("--owner", default="Artist"); add.add_argument("--splits", help="e.g. Artist=70,Producer=20,Engineer=10")
    add.add_argument("--license", default="Personal use only; contact artist for licensing."); add.add_argument("--publish", action="store_true", help="Make this stem visible through the marketplace API")
    add.set_defaults(func=command_add)
    derive = sub.add_parser("derive", help="Add a derivative file linked to its source stem")
    derive.add_argument("from_id", type=int); derive.add_argument("path"); derive.add_argument("--name"); derive.add_argument("--price", type=int, required=True)
    derive.add_argument("--owner", default="Artist"); derive.add_argument("--splits"); derive.add_argument("--license", default="Personal use only; contact artist for licensing."); derive.add_argument("--publish", action="store_true")
    derive.set_defaults(func=command_derive)
    ls = sub.add_parser("list", help="List catalog entries"); ls.set_defaults(func=command_list)
    show = sub.add_parser("show", help="Show a stem, splits, hash, and lineage"); show.add_argument("id", type=int); show.set_defaults(func=command_show)
    splits = sub.add_parser("set-splits", help="Replace a stem's royalty splits; percentages must total 100")
    splits.add_argument("id", type=int); splits.add_argument("shares"); splits.set_defaults(func=command_set_splits)
    publish = sub.add_parser("publish", help="Publish a stem in the local marketplace API")
    publish.add_argument("id", type=int); publish.set_defaults(func=command_publish, state="publish")
    unpublish = sub.add_parser("unpublish", help="Remove a stem from the local marketplace API")
    unpublish.add_argument("id", type=int); unpublish.set_defaults(func=command_publish, state="unpublish")
    invoice = sub.add_parser("invoice", help="Create a normal BOLT11 invoice for one full stem access payment")
    invoice.add_argument("id", type=int); invoice.add_argument("--expiry", type=int, default=3600); invoice.set_defaults(func=command_invoice)
    sync = sub.add_parser("sync", help="Check locally created invoices with Core Lightning and record paid royalty credits")
    sync.set_defaults(func=command_sync)
    invs = sub.add_parser("invoices", help="List invoices recorded in this workspace"); invs.set_defaults(func=command_invoices)
    credits = sub.add_parser("credits", help="Show royalty credits recorded from confirmed invoices"); credits.set_defaults(func=command_credits)
    ledger = sub.add_parser("ledger", help="List locally recorded confirmed receipts"); ledger.set_defaults(func=command_ledger)
    preview = sub.add_parser("preview", help="Render a short MP3 excerpt using ffmpeg")
    preview.add_argument("id", type=int); preview.add_argument("--start", type=float, default=0); preview.add_argument("--seconds", type=float, default=20); preview.add_argument("--output")
    preview.set_defaults(func=command_preview)
    play = sub.add_parser("play", help="Play a local stem using ffplay, mpv, or afplay")
    play.add_argument("id", type=int); play.add_argument("--player"); play.set_defaults(func=command_play)
    prov = sub.add_parser("inscription-note", help="Record a user-supplied inscription transaction reference")
    prov.add_argument("id", type=int); prov.add_argument("txid"); prov.set_defaults(func=command_provenance_note)
    nostr = sub.add_parser("nostr-draft", help="Create an unsigned local Nostr release-event draft")
    nostr.add_argument("id", type=int); nostr.add_argument("--output", default="satsfy-nostr-draft.json")
    nostr.add_argument("--zap-recipient", action="append", default=[], metavar="PUBKEY,RELAY,WEIGHT", help="Add a NIP-57 zap split tag; repeat for each recipient")
    nostr.set_defaults(func=command_nostr_draft)
    nostr_publish = sub.add_parser("nostr-publish", help="Sign and publish a release note using NAK and NOSTR_SECRET_KEY")
    nostr_publish.add_argument("id", type=int); nostr_publish.add_argument("--nak", default="nak")
    nostr_publish.add_argument("--relay", action="append", default=[], help="Nostr relay URL (wss://); repeat for each relay")
    nostr_publish.add_argument("--zap-recipient", action="append", default=[], metavar="PUBKEY,RELAY,WEIGHT")
    nostr_publish.set_defaults(func=command_nostr_publish)
    generate = sub.add_parser("generate", help="Generate a local MusicGen variation linked to a source stem")
    generate.add_argument("id", type=int); generate.add_argument("--prompt", required=True); generate.add_argument("--seconds", type=int, default=8)
    generate.add_argument("--model", default="facebook/musicgen-small"); generate.add_argument("--output"); generate.add_argument("--name")
    generate.add_argument("--price", type=int, default=100); generate.add_argument("--publish", action="store_true")
    generate.set_defaults(func=command_generate)
    session = sub.add_parser("session", help="Manage a local live-production request queue")
    sessions = session.add_subparsers(dest="session_command", required=True)
    session_start = sessions.add_parser("start", help="Start a local producer session")
    session_start.add_argument("name"); session_start.set_defaults(func=command_session_start)
    session_list = sessions.add_parser("list", help="List sessions and their requests")
    session_list.add_argument("--active", action="store_true"); session_list.set_defaults(func=command_session_list)
    session_request = sessions.add_parser("request", help="Queue a listener request for an active session")
    session_request.add_argument("session_id", type=int); session_request.add_argument("request", nargs="+")
    session_request.add_argument("--requester", default="Anonymous"); session_request.set_defaults(func=command_session_request)
    for action in ("complete", "reject"):
        session_action = sessions.add_parser(action, help=f"Mark a queued request {action}d")
        session_action.add_argument("session_id", type=int); session_action.add_argument("request_id", type=int)
        session_action.set_defaults(func=command_session_handle, action=action)
    session_end = sessions.add_parser("end", help="End an active production session")
    session_end.add_argument("session_id", type=int); session_end.set_defaults(func=command_session_handle, action="end")
    serve = sub.add_parser("serve", help="Run a small buyer-facing catalog and paid-download API")
    serve.add_argument("--host", default="127.0.0.1"); serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--invoice-expiry", type=int, default=3600); serve.add_argument("--poll-expiry", type=int, default=3600)
    serve.add_argument("--stream-chunk-seconds", type=int, default=10); serve.add_argument("--stream-chunk-price", type=int, default=10)
    serve.add_argument("--rate-limit", type=int, default=12, help="Maximum invoice requests per client IP per minute")
    serve.add_argument("--access-log", action="store_true"); serve.set_defaults(func=command_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command in ("invoice", "sync") and not args.rpc_file:
            raise SatsfyError("Set LIGHTNING_RPC to your Core Lightning RPC socket, or pass --rpc-file.")
        with database(args.db) as db:
            args.func(args, db)
        return 0
    except (SatsfyError, sqlite3.Error, OSError, ValueError) as e:
        print(f"satsfy: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
