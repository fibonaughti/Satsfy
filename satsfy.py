#!/usr/bin/env python3
"""Satsfy: a local-first stem catalog and Lightning buyer API.

Catalog audio, record royalty splits, ask Core Lightning for a normal BOLT11
invoice, and release a short-lived download after the node reports it paid.
A node can keep an operator fee, relay a peer sale, keysend a collaborator
pubkey when asked, check a NIP-57 zap receipt, and record an ord inscription.
See README.md before connecting a real node.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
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
import urllib.error
import urllib.request
import uuid
from urllib.parse import unquote, urlparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

APP_NAME = "satsfy"
DEFAULT_DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_NAME
DEFAULT_DB = DEFAULT_DATA / "satsfy.sqlite3"
TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_NOSTR_CACHE: dict[str, Any] = {"key": None, "at": 0.0, "body": None}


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
        operator_fee_msat INTEGER NOT NULL DEFAULT 0 CHECK(operator_fee_msat >= 0),
        operator_name TEXT NOT NULL DEFAULT '',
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
        inscription_id TEXT NOT NULL DEFAULT '',
        noted_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS payouts (
        id INTEGER PRIMARY KEY,
        credit_id INTEGER NOT NULL UNIQUE REFERENCES royalty_credits(id) ON DELETE RESTRICT,
        destination TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat > 0),
        label TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK(status IN ('pending','paid','failed')),
        detail TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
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
      CREATE TABLE IF NOT EXISTS peers (
        id INTEGER PRIMARY KEY,
        base_url TEXT NOT NULL UNIQUE,
        added_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS relay_invoices (
        id INTEGER PRIMARY KEY,
        label TEXT NOT NULL UNIQUE,
        payment_hash TEXT NOT NULL UNIQUE,
        bolt11 TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat > 0),
        fee_msat INTEGER NOT NULL CHECK(fee_msat >= 0),
        operator_name TEXT NOT NULL,
        origin_url TEXT NOT NULL,
        origin_stem_id INTEGER NOT NULL,
        origin_bolt11 TEXT NOT NULL,
        origin_payment_hash TEXT NOT NULL,
        origin_amount_msat INTEGER NOT NULL CHECK(origin_amount_msat > 0),
        origin_status_url TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('unpaid','paid','expired')),
        forward_status TEXT NOT NULL CHECK(forward_status IN ('pending','paid','failed')),
        forward_detail TEXT NOT NULL DEFAULT '',
        recovery_status TEXT NOT NULL DEFAULT 'none' CHECK(recovery_status IN ('none','held','refunded')),
        refund_bolt11 TEXT NOT NULL DEFAULT '',
        refund_detail TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        paid_at TEXT
      );
      CREATE TABLE IF NOT EXISTS node_fees (
        id INTEGER PRIMARY KEY,
        relay_invoice_id INTEGER NOT NULL UNIQUE REFERENCES relay_invoices(id) ON DELETE CASCADE,
        recipient TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat >= 0),
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS relay_downloads (
        token_hash TEXT PRIMARY KEY,
        relay_invoice_id INTEGER NOT NULL REFERENCES relay_invoices(id) ON DELETE CASCADE,
        expires_at INTEGER NOT NULL,
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS passes (
        id INTEGER PRIMARY KEY,
        label TEXT NOT NULL UNIQUE,
        payment_hash TEXT NOT NULL UNIQUE,
        bolt11 TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat > 0),
        days INTEGER NOT NULL CHECK(days > 0),
        status TEXT NOT NULL CHECK(status IN ('unpaid','paid','expired')),
        expires_at INTEGER,
        created_at TEXT NOT NULL,
        paid_at TEXT
      );
      CREATE TABLE IF NOT EXISTS pass_grants (
        token_hash TEXT PRIMARY KEY,
        pass_id INTEGER NOT NULL REFERENCES passes(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS pass_credits (
        id INTEGER PRIMARY KEY,
        pass_id INTEGER NOT NULL REFERENCES passes(id) ON DELETE CASCADE,
        stem_id INTEGER NOT NULL,
        recipient TEXT NOT NULL,
        destination TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat >= 0),
        created_at TEXT NOT NULL,
        UNIQUE(pass_id, stem_id, recipient, destination)
      );
      CREATE TABLE IF NOT EXISTS pass_payouts (
        id INTEGER PRIMARY KEY,
        pass_credit_id INTEGER NOT NULL UNIQUE REFERENCES pass_credits(id) ON DELETE RESTRICT,
        destination TEXT NOT NULL,
        amount_msat INTEGER NOT NULL CHECK(amount_msat > 0),
        label TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK(status IN ('pending','paid','failed')),
        detail TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS claims (
        stem_id INTEGER PRIMARY KEY REFERENCES stems(id) ON DELETE CASCADE,
        sha256 TEXT NOT NULL,
        pubkey TEXT NOT NULL,
        event_json TEXT NOT NULL,
        created_at TEXT NOT NULL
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
    if "operator_fee_msat" not in invoice_columns:
        db.execute("ALTER TABLE invoices ADD COLUMN operator_fee_msat INTEGER NOT NULL DEFAULT 0")
    if "operator_name" not in invoice_columns:
        db.execute("ALTER TABLE invoices ADD COLUMN operator_name TEXT NOT NULL DEFAULT ''")
    if "maker" not in columns:
        db.execute("ALTER TABLE stems ADD COLUMN maker TEXT NOT NULL DEFAULT 'undeclared'")
    if "maker_detail" not in columns:
        db.execute("ALTER TABLE stems ADD COLUMN maker_detail TEXT NOT NULL DEFAULT ''")
    session_columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
    if "access_hash" not in session_columns:
        db.execute("ALTER TABLE sessions ADD COLUMN access_hash TEXT")
    provenance_columns = {row[1] for row in db.execute("PRAGMA table_info(provenance)")}
    if "inscription_id" not in provenance_columns:
        db.execute("ALTER TABLE provenance ADD COLUMN inscription_id TEXT NOT NULL DEFAULT ''")
    relay_columns = {row[1] for row in db.execute("PRAGMA table_info(relay_invoices)")}
    if "recovery_status" not in relay_columns:
        db.execute("ALTER TABLE relay_invoices ADD COLUMN recovery_status TEXT NOT NULL DEFAULT 'none'")
    if "refund_bolt11" not in relay_columns:
        db.execute("ALTER TABLE relay_invoices ADD COLUMN refund_bolt11 TEXT NOT NULL DEFAULT ''")
    if "refund_detail" not in relay_columns:
        db.execute("ALTER TABLE relay_invoices ADD COLUMN refund_detail TEXT NOT NULL DEFAULT ''")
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


_MAKERS = {"human", "ai", "hybrid", "undeclared"}
_GENERATOR_PATTERNS = (
    (re.compile(r"(?<![a-z])suno(?![a-z])"), "Suno"),
    (re.compile(r"(?<![a-z])udio(?![a-z])"), "Udio"),
    (re.compile(r"musicgen"), "MusicGen"),
    (re.compile(r"audiocraft"), "AudioCraft"),
    (re.compile(r"stable audio"), "Stable Audio"),
    (re.compile(r"riffusion"), "Riffusion"),
    (re.compile(r"(?<![a-z])aiva(?![a-z])"), "AIVA"),
    (re.compile(r"(?<![a-z])boomy(?![a-z])"), "Boomy"),
    (re.compile(r"soundraw"), "Soundraw"),
    (re.compile(r"(?<![a-z])mubert(?![a-z])"), "Mubert"),
)


def file_printable(path: Path) -> str:
    """Return short ASCII runs from the ends of a file. This is not a hash."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        head = handle.read(262_144)
        tail = b""
        if size > 262_144:
            handle.seek(max(0, size - 65_536))
            tail = handle.read(65_536)
    blobs = re.findall(rb"[\x20-\x7e]{4,}", head + b"\n" + tail)
    return b" ".join(blobs[:4000])[:200_000].decode("ascii", "ignore").lower()


def generator_marks(path: Path) -> list[str]:
    """Name generators whose text appears in the file. No match is not proof a person made it."""
    if not path.is_file():
        return []
    text = file_printable(path)
    found: list[str] = []
    for pattern, name in _GENERATOR_PATTERNS:
        if pattern.search(text) and name not in found:
            found.append(name)
    return found


def resolve_maker(declared: str | None, marks: list[str]) -> tuple[str, str]:
    if declared is not None and declared not in {"human", "ai", "hybrid"}:
        raise SatsfyError("Maker must be human, ai, or hybrid.")
    evidence = f"File text names {', '.join(marks)}." if marks else ""
    if declared == "human":
        return "human", f"Artist says a person made this stem. {evidence}".strip()
    if declared == "hybrid":
        return "hybrid", f"Artist says this stem mixes a person and AI. {evidence}".strip()
    if declared == "ai":
        return "ai", evidence or "Artist says this stem was made with AI."
    if marks:
        return "ai", evidence
    return "undeclared", ""


def create_stem(db: sqlite3.Connection, path: Path, name: str, price: int,
                owner: str, split_spec: str | None, parent_id: int | None = None,
                license_text: str = "Personal use only; contact artist for licensing.", published: bool = False,
                maker: str = "undeclared", maker_detail: str = "") -> int:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise SatsfyError(f"Audio file does not exist: {path}")
    if price <= 0:
        raise SatsfyError("Price must be a positive number of sats.")
    if not name.strip():
        raise SatsfyError("Stem name cannot be empty.")
    if maker not in _MAKERS:
        raise SatsfyError("Maker must be human, ai, hybrid, or undeclared.")
    if parent_id is not None:
        get_stem(db, parent_id)
    entries = parse_splits(split_spec or f"{owner}=100")
    cur = db.execute(
        "INSERT INTO stems(name,path,sha256,price_sats,published,license,owner,parent_id,created_at,maker,maker_detail) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (name.strip(), str(path), digest_file(path), price, int(published), license_text, owner.strip(), parent_id, now(), maker, maker_detail[:240]),
    )
    stem_id = int(cur.lastrowid)
    save_splits(db, stem_id, entries)
    return stem_id


def command_add(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    path = Path(args.path)
    name = args.name or path.stem.replace("_", " ").replace("-", " ")
    maker, detail = resolve_maker(getattr(args, "maker", None), generator_marks(path))
    stem_id = create_stem(db, path, name, args.price, args.owner, args.splits, license_text=args.license, published=args.publish, maker=maker, maker_detail=detail)
    print(f"Added stem #{stem_id}: {name}")
    print(f"SHA-256: {get_stem(db, stem_id)['sha256']}")
    print(f"Maker: {maker}. {detail}".rstrip())


def command_derive(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    parent = get_stem(db, args.from_id)
    path = Path(args.path)
    name = args.name or path.stem.replace("_", " ").replace("-", " ")
    maker, detail = resolve_maker(getattr(args, "maker", None), generator_marks(path))
    stem_id = create_stem(db, path, name, args.price, args.owner, args.splits, args.from_id, args.license, args.publish, maker, detail)
    print(f"Added derivative #{stem_id}: {name} (source stem #{parent['id']}: {parent['name']})")
    print(f"Maker: {maker}. {detail}".rstrip())


def command_list(_args: argparse.Namespace, db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT id,name,price_sats,sha256,parent_id,published,maker FROM stems ORDER BY id").fetchall()
    if not rows:
        print("Your library is empty. Add a stem with: satsfy add <audio-file> --price 100")
        return
    print(f"{'ID':>4}  {'PRICE':>12}  {'MARKET':<8}  {'MAKER':<11}  {'NAME':<32}  {'SHA-256':<16}  SOURCE")
    for r in rows:
        source = f"#{r['parent_id']}" if r['parent_id'] else "—"
        market = "public" if r["published"] else "private"
        print(f"{r['id']:>4}  {r['price_sats']:>9} sats  {market:<8}  {(r['maker'] or 'undeclared'):<11}  {r['name'][:32]:<32}  {r['sha256'][:16]}  {source}")


def command_show(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    print(f"Stem #{stem['id']}: {stem['name']}")
    print(f"  File: {stem['path']}")
    print(f"  Price: {stem['price_sats']} sats (invoice amount; no invoice created yet)")
    print(f"  Marketplace: {'published' if stem['published'] else 'private'}")
    print(f"  License: {stem['license']}")
    print(f"  Maker: {stem['maker'] if 'maker' in stem.keys() else 'undeclared'}")
    if stem["maker_detail"] if "maker_detail" in stem.keys() else "":
        print(f"  Maker note: {stem['maker_detail']}")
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


def cln_call(cli: str, rpc_file: str, method: str, params: list[str], network: str | None, timeout: int = 30) -> dict[str, Any]:
    if not rpc_file:
        raise SatsfyError("Set LIGHTNING_RPC or pass --rpc-file to connect Core Lightning.")
    if not shutil.which(cli) and not Path(cli).is_file():
        raise SatsfyError(f"Cannot find Core Lightning CLI '{cli}'. Install Core Lightning or pass --lightning-cli.")
    cmd = [cli, "--rpc-file", str(Path(rpc_file).expanduser()), "--json", "--keywords"]
    if network:
        cmd += [f"--{network}"]
    cmd += [method, *params]
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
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


BOLT11_AMOUNT = re.compile(r"^ln[a-z]+(\d+)([munp])?1", re.IGNORECASE)
MAX_RELAY_BYTES = 64 * 1024 * 1024
MAX_PEER_JSON = 1_048_576
BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def bolt11_amount_msat(bolt11: str) -> int:
    """Read the amount from a BOLT11 human-readable part. Refuse amountless invoices."""
    if not isinstance(bolt11, str) or len(bolt11) > 2048 or not bolt11.lower().startswith("ln"):
        raise SatsfyError("Refusing to pay a value that is not a BOLT11 invoice.")
    match = BOLT11_AMOUNT.match(bolt11.strip())
    if not match:
        raise SatsfyError("Refusing to pay a BOLT11 invoice with no amount.")
    number = int(match.group(1))
    unit = match.group(2).lower() if match.group(2) else None
    if unit == "p":
        if number % 10:
            raise SatsfyError("Invoice amount is not a whole number of millisatoshis.")
        amount = number // 10
    elif unit is None:
        amount = number * 100_000_000_000
    else:
        amount = number * {"m": 100_000_000, "u": 100_000, "n": 100}[unit]
    if amount <= 0:
        raise SatsfyError("Refusing to pay a zero-amount invoice.")
    return amount


def bech32_polymod(values: list[int]) -> int:
    generator = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    checksum = 1
    for value in values:
        top = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for index in range(5):
            if (top >> index) & 1:
                checksum ^= generator[index]
    return checksum


def bech32_hrp_expand(hrp: str) -> list[int]:
    return [ord(char) >> 5 for char in hrp] + [0] + [ord(char) & 31 for char in hrp]


def bech32_encode(hrp: str, data: list[int]) -> str:
    polymod = bech32_polymod(bech32_hrp_expand(hrp) + data + [0, 0, 0, 0, 0, 0]) ^ 1
    checksum = [(polymod >> 5 * (5 - index)) & 31 for index in range(6)]
    return hrp + "1" + "".join(BECH32_CHARSET[item] for item in data + checksum)


def bech32_decode(text: str) -> tuple[str, list[int]]:
    if text.lower() != text and text.upper() != text:
        raise SatsfyError("BOLT11 must use one letter case.")
    invoice = text.strip().lower()
    separator = invoice.rfind("1")
    if separator < 1 or separator + 7 > len(invoice):
        raise SatsfyError("BOLT11 is missing its data part.")
    hrp, data_part = invoice[:separator], invoice[separator + 1:]
    try:
        values = [BECH32_CHARSET.index(char) for char in data_part]
    except ValueError as exc:
        raise SatsfyError("BOLT11 contains a character outside bech32.") from exc
    if bech32_polymod(bech32_hrp_expand(hrp) + values) != 1:
        raise SatsfyError("BOLT11 checksum failed.")
    return hrp, values[:-6]


def convert_bits(data: list[int], from_bits: int, to_bits: int, pad: bool) -> list[int] | None:
    acc = 0
    bits = 0
    result: list[int] = []
    max_value = (1 << to_bits) - 1
    max_acc = (1 << (from_bits + to_bits - 1)) - 1
    for value in data:
        if value < 0 or value >> from_bits:
            return None
        acc = ((acc << from_bits) | value) & max_acc
        bits += from_bits
        while bits >= to_bits:
            bits -= to_bits
            result.append((acc >> bits) & max_value)
    if pad:
        if bits:
            result.append((acc << (to_bits - bits)) & max_value)
    elif bits >= from_bits or ((acc << (to_bits - bits)) & max_value):
        return None
    return result


def bolt11_description_hash(bolt11: str) -> bytes | None:
    """Return BOLT11 tag 23, the 32-byte description hash, when the invoice carries one."""
    _hrp, data = bech32_decode(bolt11)
    if len(data) < 7 + 104:
        raise SatsfyError("BOLT11 data is too short.")
    index = 7
    found: bytes | None = None
    signature_at = len(data) - 104
    while index < signature_at:
        if index + 3 > signature_at:
            raise SatsfyError("BOLT11 tag is truncated.")
        tag = data[index]
        length = (data[index + 1] << 5) | data[index + 2]
        index += 3
        if index + length > signature_at:
            raise SatsfyError("BOLT11 tag overruns the invoice.")
        field = data[index:index + length]
        index += length
        if tag != 23:
            continue
        raw = convert_bits(field, 5, 8, False)
        if raw is None or len(raw) != 32:
            raise SatsfyError("BOLT11 description hash is not 32 bytes.")
        found = bytes(raw)
    if index != signature_at:
        raise SatsfyError("BOLT11 tags do not end at the signature.")
    return found


def bolt11_with_description_hash(hrp: str, digest: bytes) -> str:
    """Build a bech32 BOLT11 whose human-readable amount is in `hrp` and whose tag 23 is `digest`."""
    if len(digest) != 32:
        raise SatsfyError("Description hash must be 32 bytes.")
    groups = convert_bits(list(digest), 8, 5, True)
    if groups is None or len(groups) != 52:
        raise SatsfyError("Could not encode the description hash.")
    data = [0] * 7 + [23, 1, 20] + groups + [0] * 104
    return bech32_encode(hrp.lower(), data)


def subscription_offer(args: argparse.Namespace) -> dict[str, Any]:
    price = getattr(args, "subscription_sats", 0)
    days = getattr(args, "subscription_days", 30)
    if isinstance(price, bool) or not isinstance(price, int) or price < 0 or price > 1_000_000:
        raise SatsfyError("Subscription price must be from 0 to 1,000,000 sats.")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365:
        raise SatsfyError("Subscription length must be from 1 to 365 days.")
    if price == 0:
        return {"offered": False, "price_sats": 0, "days": 0}
    return {"offered": True, "price_sats": price, "days": days}


def operator_fee_sats(args: argparse.Namespace) -> int:
    fee = getattr(args, "operator_fee", 0)
    if isinstance(fee, bool) or not isinstance(fee, int) or fee < 0 or fee > 1_000_000:
        raise SatsfyError("Operator fee must be from 0 to 1,000,000 sats.")
    return fee


def operator_name(args: argparse.Namespace) -> str:
    name = str(getattr(args, "operator_name", "Node") or "Node").strip()
    if not name or len(name) > 80:
        raise SatsfyError("Operator name must be 1–80 characters.")
    return name


def public_stem(row: sqlite3.Row, fee: int) -> dict[str, Any]:
    data = dict(row)
    data["operator_fee_sats"] = fee
    data["total_sats"] = int(data["price_sats"]) + fee
    data.setdefault("claim_pubkey", "")
    return data


def published_stem_views(db: sqlite3.Connection, fee: int) -> list[dict[str, Any]]:
    rows = db.execute("SELECT id,name,price_sats,sha256,license,owner,maker,maker_detail FROM stems WHERE published=1 ORDER BY id").fetchall()
    claims = {int(item["stem_id"]): item for item in db.execute("SELECT stem_id,sha256,pubkey FROM claims")}
    views = []
    for row in rows:
        view = public_stem(row, fee)
        claim = claims.get(int(row["id"]))
        if claim and hmac.compare_digest(str(claim["sha256"]), str(row["sha256"])):
            view["claim_pubkey"] = str(claim["pubkey"]).lower()
        views.append(view)
    return views


def public_url(args: argparse.Namespace) -> str:
    """Buyer address after HTTPS is in front of this node. It does not change the bind address."""
    raw = str(getattr(args, "public_url", "") or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    local = host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme == "http" and not local:
        raise SatsfyError("A public URL uses HTTPS. HTTP is only for localhost.")
    if parsed.scheme not in {"https", "http"} or not host:
        raise SatsfyError("Public URL must be an http:// or https:// address.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise SatsfyError("Public URL must not include a username, query, or fragment.")
    return raw.rstrip("/")


def _msat_field(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    return parse_msat(value)


def channel_receivable_msat(args: argparse.Namespace) -> int | None:
    """Sats this node can still receive, when Core Lightning lists channels. None means unknown."""
    try:
        body = cln_call(args.lightning_cli, args.rpc_file, "listpeerchannels", [], args.network, timeout=15)
    except SatsfyError:
        return None
    channels = body.get("channels")
    if not isinstance(channels, list) or not channels:
        return None
    return sum(_msat_field(ch.get("receivable_msat")) for ch in channels if isinstance(ch, dict))


def require_receivable(args: argparse.Namespace, amount_sats: int) -> None:
    receivable = channel_receivable_msat(args)
    if receivable is None:
        return
    if receivable < amount_sats * 1000:
        raise SatsfyError(
            f"This node can receive {receivable // 1000} sats. The invoice needs {amount_sats} sats. "
            "Open a channel with room to receive before selling."
        )


def spendable_msat(args: argparse.Namespace) -> int | None:
    try:
        body = cln_call(args.lightning_cli, args.rpc_file, "listfunds", [], args.network, timeout=15)
    except SatsfyError:
        return None
    total = 0
    seen = False
    for channel in body.get("channels") or []:
        if isinstance(channel, dict) and "spendable_msat" in channel:
            seen = True
            total += _msat_field(channel.get("spendable_msat"))
    for output in body.get("outputs") or []:
        if isinstance(output, dict) and output.get("status") == "confirmed" and output.get("reserved") is not True:
            seen = True
            total += _msat_field(output.get("amount_msat"))
    return total if seen else None


def allocate_by_weights(total: int, weights: list[int]) -> list[int]:
    whole = sum(weights)
    raw = [divmod(total * weight, whole) for weight in weights]
    base = [part for part, _remainder in raw]
    left = total - sum(base)
    order = sorted(range(len(raw)), key=lambda i: (raw[i][1], -i), reverse=True)
    for index in order[:left]:
        base[index] += 1
    return base


def checked_invoice(invoice: dict[str, Any], total_sats: int) -> tuple[str, str]:
    try:
        bolt11 = invoice["bolt11"]
        payment_hash = str(invoice["payment_hash"]).lower()
    except KeyError as exc:
        raise SatsfyError("Core Lightning invoice response did not include bolt11 and payment_hash.") from exc
    if not isinstance(bolt11, str) or not re.fullmatch(r"[0-9a-f]{64}", payment_hash):
        raise SatsfyError("Core Lightning invoice response did not include bolt11 and payment_hash.")
    if bolt11_amount_msat(bolt11) != total_sats * 1000:
        raise SatsfyError("Lightning invoice amount does not match the requested number of sats.")
    return bolt11, payment_hash


def create_stem_invoice(db: sqlite3.Connection, args: argparse.Namespace, stem: sqlite3.Row, expiry: int) -> dict[str, Any]:
    """Create one BOLT11 invoice for the stem price plus this node's fee."""
    fee = operator_fee_sats(args)
    total = int(stem["price_sats"]) + fee
    require_receivable(args, total)
    label = f"satsfy_{stem['id']}_{uuid.uuid4().hex[:16]}"
    description = f"Satsfy stem #{stem['id']}: {stem['name']}"[:120]
    invoice = cln_call(args.lightning_cli, args.rpc_file, "invoice",
                       [f"amount_msat={total}sat", f"label={label}", f"description={description}", f"expiry={expiry}"], args.network)
    bolt11, payment_hash = checked_invoice(invoice, total)
    name = operator_name(args)
    with db:
        cur = db.execute(
            "INSERT INTO invoices(stem_id,label,payment_hash,bolt11,amount_msat,operator_fee_msat,operator_name,status,created_at) VALUES(?,?,?,?,?,?,?,'unpaid',?)",
            (stem["id"], label, payment_hash, bolt11, total * 1000, fee * 1000, name, now()),
        )
        snapshot_invoice_splits(db, int(cur.lastrowid), stem["id"])
    return {"stem_id": int(stem["id"]), "stem_price_sats": int(stem["price_sats"]), "operator_fee_sats": fee,
            "amount_sats": total, "bolt11": bolt11, "payment_hash": payment_hash, "status_url": f"/api/invoices/{payment_hash}"}


def create_pass_invoice(db: sqlite3.Connection, args: argparse.Namespace) -> dict[str, Any]:
    """One invoice for play on this node. When paid, pubkey collaborators share it."""
    offer = subscription_offer(args)
    if not offer["offered"]:
        raise SatsfyError("This node is not offering a pass.")
    total = int(offer["price_sats"])
    days = int(offer["days"])
    require_receivable(args, total)
    label = f"satsfy_pass_{uuid.uuid4().hex[:16]}"
    description = f"Satsfy pass {days} days"[:120]
    invoice = cln_call(args.lightning_cli, args.rpc_file, "invoice",
                       [f"amount_msat={total}sat", f"label={label}", f"description={description}", f"expiry={args.invoice_expiry}"], args.network)
    bolt11, payment_hash = checked_invoice(invoice, total)
    with db:
        db.execute(
            "INSERT INTO passes(label,payment_hash,bolt11,amount_msat,days,status,created_at) VALUES(?,?,?,?,?,'unpaid',?)",
            (label, payment_hash, bolt11, total * 1000, days, now()),
        )
    return {"kind": "pass", "amount_sats": total, "days": days, "bolt11": bolt11,
            "payment_hash": payment_hash, "status_url": f"/api/passes/{payment_hash}"}


def settle_pass(db: sqlite3.Connection, args: argparse.Namespace, local: sqlite3.Row) -> dict[str, Any]:
    remote = get_remote_invoice(args, local)
    if not remote:
        raise SatsfyError("Invoice is missing from the configured Lightning node.")
    status = remote.get("status")
    if status == "paid":
        try:
            received = parse_msat(remote.get("amount_received_msat"))
        except SatsfyError as exc:
            raise SatsfyError(f"Node returned an invalid received amount for {local['label']}.") from exc
        if received < int(local["amount_msat"]):
            raise SatsfyError("Paid amount is smaller than the pass price.")
        if local["status"] != "paid":
            expires = int(time.time()) + int(local["days"]) * 86400
            with db:
                updated = db.execute("UPDATE passes SET status='paid',paid_at=?,expires_at=? WHERE id=? AND status='unpaid'", (now(), expires, local["id"])).rowcount
                if updated:
                    record_pass_credits(db, int(local["id"]), received)
            local = db.execute("SELECT * FROM passes WHERE id=?", (local["id"],)).fetchone()
        for _line in settle_collaborators(db, args):
            pass
        expires_at = int(local["expires_at"] or 0)
        if expires_at < int(time.time()):
            return {"status": "paid", "kind": "pass", "expired": True, "expires_at": expires_at, "days": int(local["days"])}
        token = secrets_token()
        with db:
            db.execute("INSERT INTO pass_grants(token_hash,pass_id,created_at) VALUES(?,?,?)",
                       (hashlib.sha256(token.encode()).hexdigest(), local["id"], now()))
        return {"status": "paid", "kind": "pass", "received_msat": received, "token": token,
                "expires_at": expires_at, "days": int(local["days"])}
    if status in ("unpaid", "expired"):
        if status == "expired":
            with db:
                db.execute("UPDATE passes SET status='expired' WHERE id=? AND status='unpaid'", (local["id"],))
        return {"status": status, "kind": "pass", "amount_sats": int(local["amount_msat"]) // 1000, "days": int(local["days"])}
    raise SatsfyError("Lightning node returned an unknown invoice status.")


def command_invoice(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if args.expiry < 60:
        raise SatsfyError("Invoice expiry must be at least 60 seconds.")
    stem = get_stem(db, args.id)
    require_valid_splits(db, stem['id'])
    created = create_stem_invoice(db, args, stem, args.expiry)
    print(f"Invoice created for {created['amount_sats']} sats (stem {created['stem_price_sats']} + node fee {created['operator_fee_sats']}).")
    print(f"Payment hash: {created['payment_hash']}")
    print(f"BOLT11: {created['bolt11']}")
    print("The node fee is included in this invoice and arrives in this Lightning wallet.")
    if getattr(args, "pay_collaborators", False):
        print("When this invoice is paid, compressed pubkey destinations are sent with keysend. Other destinations stay ledger notes.")
    else:
        print("Collaborator shares stay in the local ledger. Pass --pay-collaborators to keysend compressed pubkeys.")


def record_pass_credits(db: sqlite3.Connection, pass_id: int, received_msat: int) -> None:
    """Split one pass payment across the stems published at that moment."""
    if db.execute("SELECT 1 FROM pass_credits WHERE pass_id=? LIMIT 1", (pass_id,)).fetchone():
        return
    stems = db.execute("SELECT id, price_sats FROM stems WHERE published=1 ORDER BY id").fetchall()
    if not stems or received_msat <= 0:
        return
    weights = [max(int(stem["price_sats"]), 0) for stem in stems]
    if sum(weights) <= 0:
        weights = [1] * len(stems)
    for stem, stem_amount in zip(stems, allocate_by_weights(received_msat, weights)):
        if stem_amount <= 0:
            continue
        rows = db.execute(
            "SELECT recipient,basis_points,destination FROM splits WHERE stem_id=? ORDER BY ordinal",
            (stem["id"],),
        ).fetchall()
        if not rows or sum(int(row["basis_points"]) for row in rows) != 10000:
            continue
        for row, amount in zip(rows, split_msats(stem_amount, rows)):
            if amount <= 0:
                continue
            db.execute(
                "INSERT INTO pass_credits(pass_id,stem_id,recipient,destination,amount_msat,created_at) VALUES(?,?,?,?,?,?)",
                (pass_id, stem["id"], row["recipient"], row["destination"] or "", amount, now()),
            )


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
        if getattr(args, "pay_collaborators", False):
            for line in settle_collaborators(db, args):
                print(f"  {line}")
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
            for line in settle_collaborators(db, args):
                print(f"  {line}")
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
    fee_msat = int(local["operator_fee_msat"] or 0) if "operator_fee_msat" in local.keys() else 0
    if fee_msat < 0 or fee_msat > received:
        raise SatsfyError(f"Paid amount for {local['label']} does not cover the node fee; payment status not recorded.")
    credits = split_msats(received - fee_msat, shares)
    raw_paid = remote.get("paid_at", time.time())
    try:
        paid_at = datetime.fromtimestamp(int(raw_paid), timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        paid_at = now()
    with db:
        updated = db.execute("UPDATE invoices SET status='paid',paid_at=? WHERE id=? AND status='unpaid'", (paid_at, local['id'])).rowcount
        if updated:
            for share, amount in zip(shares, credits):
                if amount <= 0:
                    continue
                db.execute("INSERT INTO royalty_credits(invoice_id,recipient,destination,amount_msat,created_at) VALUES(?,?,?,?,?)",
                           (local['id'], share['recipient'], share['destination'], amount, paid_at))
            if fee_msat:
                name = local["operator_name"] if "operator_name" in local.keys() and local["operator_name"] else "Node"
                db.execute("INSERT INTO royalty_credits(invoice_id,recipient,destination,amount_msat,created_at) VALUES(?,?,?,?,?)",
                           (local['id'], name, "this lightning node", fee_msat, paid_at))
    return bool(updated), received


PUBKEY_RE = re.compile(r"^0[23][0-9a-fA-F]{64}$")


def held_collaborator_msat(db: sqlite3.Connection) -> int:
    """Pubkey shares whose keysend was started and has not completed. The wallet must keep this much."""
    queries = (
        "SELECT c.destination AS destination, c.amount_msat AS amount_msat, p.status AS status "
        "FROM royalty_credits c JOIN payouts p ON p.credit_id=c.id WHERE p.status!='paid'",
        "SELECT c.destination AS destination, c.amount_msat AS amount_msat, p.status AS status "
        "FROM pass_credits c JOIN pass_payouts p ON p.pass_credit_id=c.id WHERE p.status!='paid'",
    )
    total = 0
    for query in queries:
        for row in db.execute(query):
            if row["status"] in ("pending", "failed") and PUBKEY_RE.fullmatch(str(row["destination"] or "")):
                total += int(row["amount_msat"])
    return total


def refuse_if_spends_hold(db: sqlite3.Connection, args: argparse.Namespace, pay_msat: int) -> None:
    held = held_collaborator_msat(db)
    if held <= 0 or pay_msat <= 0:
        return
    spendable = spendable_msat(args)
    if spendable is None or spendable - pay_msat < held:
        raise SatsfyError(
            f"This wallet is holding {format_amount(held)} for collaborators whose keysend has not completed. This payment was refused."
        )


def settle_collaborators(db: sqlite3.Connection, args: argparse.Namespace) -> list[str]:
    """Keysend pubkey credits when the operator asked for payouts. Other destinations stay notes."""
    if not getattr(args, "pay_collaborators", False):
        return ["Credits are ledger entries only; no onward payments were sent."]
    credits = db.execute("SELECT * FROM royalty_credits ORDER BY id").fetchall()
    lines = [pay_one_credit(db, args, credit) for credit in credits]
    lines.extend(pay_pass_credits(db, args))
    return lines or ["No collaborator credits to pay."]


def pay_one_credit(db: sqlite3.Connection, args: argparse.Namespace, credit: sqlite3.Row) -> str:
    destination = str(credit["destination"] or "")
    amount = int(credit["amount_msat"])
    who = str(credit["recipient"])
    if destination == "this lightning node" or amount <= 0:
        return f"{who}: {format_amount(amount)} stays in this Lightning wallet."
    if not PUBKEY_RE.fullmatch(destination):
        return f"{who}: {format_amount(amount)} stays a ledger note. Destination is not a compressed secp256k1 pubkey."
    destination = destination.lower()
    existing = db.execute("SELECT status FROM payouts WHERE credit_id=?", (credit["id"],)).fetchone()
    if existing and existing["status"] == "paid":
        return f"{who}: {format_amount(amount)} keysend already sent to {destination}."
    label = f"satsfy_payout_{credit['id']}"
    if not existing:
        try:
            with db:
                db.execute(
                    "INSERT INTO payouts(credit_id,destination,amount_msat,label,status,detail,created_at) VALUES(?,?,?,?,'pending','',?)",
                    (credit["id"], destination, amount, label, now()),
                )
        except sqlite3.IntegrityError:
            existing = db.execute("SELECT status FROM payouts WHERE credit_id=?", (credit["id"],)).fetchone()
            if existing and existing["status"] == "paid":
                return f"{who}: {format_amount(amount)} keysend already sent to {destination}."
    status, detail = keysend_result(args, destination, amount, label)
    with db:
        db.execute(
            "UPDATE payouts SET status=?, detail=? WHERE credit_id=? AND status!='paid'",
            (status, detail, credit["id"]),
        )
    if status != "paid":
        return f"{who}: keysend failed. {detail} {format_amount(amount)} stays held in this wallet."
    return f"{who}: keysend {format_amount(amount)} to {destination}."


def keysend_result(args: argparse.Namespace, destination: str, amount: int, label: str) -> tuple[str, str]:
    try:
        result = cln_call(
            args.lightning_cli, args.rpc_file, "keysend",
            [f"destination={destination}", f"amount_msat={amount}msat", f"label={label}"],
            args.network, timeout=40,
        )
    except SatsfyError as exc:
        return "failed", str(exc)[:300]
    if result.get("status") != "complete":
        return "failed", "Keysend did not complete."
    reported = result.get("amount_msat")
    if reported is not None:
        try:
            sent = parse_msat(reported)
        except SatsfyError as exc:
            return "failed", str(exc)[:300]
        if sent != amount:
            return "failed", f"Node reported {sent} msat for a {amount} msat credit."
    return "paid", ""


def pay_pass_credits(db: sqlite3.Connection, args: argparse.Namespace) -> list[str]:
    lines = []
    credits = db.execute("SELECT * FROM pass_credits ORDER BY id").fetchall()
    for credit in credits:
        destination = str(credit["destination"] or "")
        amount = int(credit["amount_msat"])
        who = str(credit["recipient"])
        if not PUBKEY_RE.fullmatch(destination) or amount <= 0:
            continue
        destination = destination.lower()
        existing = db.execute("SELECT status FROM pass_payouts WHERE pass_credit_id=?", (credit["id"],)).fetchone()
        if existing and existing["status"] == "paid":
            lines.append(f"{who}: {format_amount(amount)} pass keysend already sent to {destination}.")
            continue
        label = f"satsfy_passpay_{credit['id']}"
        if not existing:
            try:
                with db:
                    db.execute(
                        "INSERT INTO pass_payouts(pass_credit_id,destination,amount_msat,label,status,detail,created_at) VALUES(?,?,?,?,'pending','',?)",
                        (credit["id"], destination, amount, label, now()),
                    )
            except sqlite3.IntegrityError:
                existing = db.execute("SELECT status FROM pass_payouts WHERE pass_credit_id=?", (credit["id"],)).fetchone()
                if existing and existing["status"] == "paid":
                    lines.append(f"{who}: {format_amount(amount)} pass keysend already sent to {destination}.")
                    continue
        status, detail = keysend_result(args, destination, amount, label)
        with db:
            db.execute(
                "UPDATE pass_payouts SET status=?, detail=? WHERE pass_credit_id=? AND status!='paid'",
                (status, detail, credit["id"]),
            )
        if status != "paid":
            lines.append(f"{who}: pass keysend failed. {detail} {format_amount(amount)} stays held in this wallet.")
        else:
            lines.append(f"{who}: pass keysend {format_amount(amount)} to {destination}.")
    return lines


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


def peer_base(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
        raise SatsfyError("Peer URL must be an https address without a password. HTTP is allowed only for localhost.")
    if parsed.scheme == "http" and host not in {"localhost", "127.0.0.1", "::1"}:
        raise SatsfyError("Remote peer URLs must use HTTPS. HTTP is allowed only for localhost.")
    if parsed.query or parsed.fragment:
        raise SatsfyError("Peer URL must not include a query or fragment.")
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def absolute_peer_url(base: str, url: str) -> str:
    if url.startswith("https://") or url.startswith("http://"):
        absolute = url
    else:
        absolute = base.rstrip("/") + "/" + url.lstrip("/")
    base_parts = urlparse(base)
    absolute_parts = urlparse(absolute)
    if (absolute_parts.scheme, absolute_parts.netloc) != (base_parts.scheme, base_parts.netloc):
        raise SatsfyError("Peer returned a link on a different host.")
    return absolute


def http_json(method: str, url: str, body: bytes | None = None, timeout: int = 10) -> dict[str, Any]:
    request = urllib.request.Request(url, data=body, method=method, headers={"Accept": "application/json"})
    if body is not None:
        request.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(RefuseRedirect)
    try:
        response = opener.open(request, timeout=timeout)
    except SatsfyError:
        raise
    except urllib.error.HTTPError as exc:
        detail = exc.read(1024).decode(errors="replace")[:300]
        raise SatsfyError(f"Peer returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, SatsfyError):
            raise exc.reason from exc
        raise SatsfyError(f"Peer request failed: {exc}") from exc
    except (OSError, TimeoutError) as exc:
        raise SatsfyError(f"Peer request failed: {exc}") from exc
    with response:
        raw = response.read(MAX_PEER_JSON + 1)
    if len(raw) > MAX_PEER_JSON:
        raise SatsfyError("Peer response is larger than 1 MiB.")
    try:
        payload = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SatsfyError(f"Peer request failed: {exc}") from exc
    if not isinstance(payload, dict):
        raise SatsfyError("Peer returned an unexpected response.")
    return payload


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise SatsfyError("Peer request redirected. Refusing to follow it.")


def fetch_peer_bytes(url: str) -> tuple[bytes, str]:
    opener = urllib.request.build_opener(RefuseRedirect)
    try:
        response = opener.open(urllib.request.Request(url), timeout=60)
    except SatsfyError:
        raise
    except (OSError, urllib.error.URLError) as exc:
        raise SatsfyError(f"Could not fetch the paid file from the origin node: {exc}") from exc
    with response:
        data = response.read(MAX_RELAY_BYTES + 1)
        content_type = response.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip() or "application/octet-stream"
    if len(data) > MAX_RELAY_BYTES:
        raise SatsfyError("Origin file is too large to relay.")
    if not data:
        raise SatsfyError("Origin node returned an empty file.")
    return data, content_type


def mark_forward_failed(db: sqlite3.Connection, order_id: int, detail: str) -> None:
    with db:
        db.execute(
            "UPDATE relay_invoices SET forward_status='failed', forward_detail=?, recovery_status='held' WHERE id=? AND forward_status!='paid' AND recovery_status!='refunded'",
            (detail[:300], order_id),
        )


def forward_origin(db: sqlite3.Connection, args: argparse.Namespace, order: sqlite3.Row) -> None:
    """Pay the origin invoice once. The operator fee stays on this node."""
    if order["recovery_status"] == "refunded":
        raise SatsfyError("This payment was refunded. Refusing to pay the origin.")
    expected = int(order["origin_amount_msat"])
    if bolt11_amount_msat(order["origin_bolt11"]) != expected:
        mark_forward_failed(db, int(order["id"]), "Stored origin invoice amount does not match the BOLT11 amount.")
        raise SatsfyError("Stored origin invoice amount does not match the BOLT11 amount. Refusing to pay it.")
    label = f"satsfy_fwd_{order['id']}"
    try:
        refuse_if_spends_hold(db, args, expected)
        result = cln_call(args.lightning_cli, args.rpc_file, "pay",
                          [f"bolt11={order['origin_bolt11']}", f"label={label}", f"maxfee={int(order['fee_msat'])}msat", "retry_for=20"],
                          args.network, timeout=40)
    except SatsfyError as exc:
        mark_forward_failed(db, int(order["id"]), str(exc))
        raise
    if result.get("status") != "complete":
        mark_forward_failed(db, int(order["id"]), "Lightning pay did not complete.")
        raise SatsfyError("Lightning pay to the origin node did not complete.")
    reported = result.get("amount_msat")
    if reported is not None:
        sent = parse_msat(reported)
        if sent < expected:
            mark_forward_failed(db, int(order["id"]), f"Paid {sent} msat; expected {expected}.")
            raise SatsfyError("Origin payment amount was smaller than the origin invoice.")
    with db:
        db.execute(
            "UPDATE relay_invoices SET forward_status='paid', forward_detail='', recovery_status='none' WHERE id=? AND recovery_status!='refunded'",
            (order["id"],),
        )


def settle_relay_invoice(db: sqlite3.Connection, args: argparse.Namespace, order: sqlite3.Row) -> dict[str, Any]:
    response = cln_call(args.lightning_cli, args.rpc_file, "listinvoices", [f"label={order['label']}"], args.network)
    matches = response.get("invoices", [])
    if not matches or matches[0].get("payment_hash") != order["payment_hash"]:
        raise SatsfyError("Relay invoice is missing from the configured Lightning node.")
    remote = matches[0]
    status = remote.get("status")
    if status == "expired":
        with db:
            db.execute("UPDATE relay_invoices SET status='expired' WHERE id=? AND status='unpaid'", (order["id"],))
        return {"status": "expired"}
    if status != "paid":
        return {"status": status if status in ("unpaid", "expired") else "unpaid"}
    received = parse_msat(remote.get("amount_received_msat"))
    if received < int(order["amount_msat"]):
        raise SatsfyError("Paid amount is smaller than the relay invoice.")
    paid_at = now()
    with db:
        db.execute("UPDATE relay_invoices SET status='paid', paid_at=COALESCE(paid_at, ?) WHERE id=?", (paid_at, order["id"]))
        db.execute("INSERT INTO node_fees(relay_invoice_id,recipient,amount_msat,created_at) VALUES(?,?,?,?) ON CONFLICT(relay_invoice_id) DO NOTHING",
                   (order["id"], order["operator_name"], order["fee_msat"], paid_at))
    current = db.execute("SELECT * FROM relay_invoices WHERE id=?", (order["id"],)).fetchone()
    if current["recovery_status"] == "refunded":
        return {"status": "paid", "forward_status": current["forward_status"], "recovery": "refunded",
                "received_msat": received, "refund_bolt11": current["refund_bolt11"]}
    if current["forward_status"] != "paid":
        try:
            forward_origin(db, args, current)
        except SatsfyError as exc:
            current = db.execute("SELECT * FROM relay_invoices WHERE id=?", (order["id"],)).fetchone()
            return {"status": "paid", "forward_status": "failed", "recovery": "held", "received_msat": received,
                    "error": str(exc), "refund_url": f"/api/invoices/{current['payment_hash']}/refund"}
        current = db.execute("SELECT * FROM relay_invoices WHERE id=?", (order["id"],)).fetchone()
    origin_status = http_json("GET", current["origin_status_url"])
    download_url = origin_status.get("download_url")
    if origin_status.get("status") != "paid" or not isinstance(download_url, str):
        return {"status": "paid", "forward_status": current["forward_status"], "received_msat": received,
                "error": "The origin node has not released the file yet."}
    absolute_peer_url(current["origin_url"], download_url)
    token = secrets_token()
    expires = int(time.time()) + args.poll_expiry
    with db:
        db.execute("DELETE FROM relay_downloads WHERE expires_at < ?", (int(time.time()),))
        db.execute("INSERT INTO relay_downloads(token_hash,relay_invoice_id,expires_at,created_at) VALUES(?,?,?,?)",
                   (hashlib.sha256(token.encode()).hexdigest(), current["id"], expires, now()))
    return {"status": "paid", "forward_status": "paid", "recovery": "none", "received_msat": received,
            "operator_fee_sats": int(current["fee_msat"]) // 1000,
            "download_url": f"/api/relay-downloads/{token}", "download_expires_at": expires}


def refund_relay_invoice(db: sqlite3.Connection, args: argparse.Namespace, order: sqlite3.Row, bolt11: str) -> dict[str, Any]:
    """Pay one refund invoice for the full amount the buyer already paid this relay."""
    current = db.execute("SELECT * FROM relay_invoices WHERE id=?", (order["id"],)).fetchone()
    if current["status"] != "paid":
        raise SatsfyError("Only a paid relay invoice can be refunded.")
    if current["forward_status"] == "paid":
        raise SatsfyError("The origin was already paid. A refund is not available.")
    if current["recovery_status"] == "refunded":
        raise SatsfyError("This payment was already refunded.")
    expected = int(current["amount_msat"])
    if bolt11_amount_msat(bolt11) != expected:
        raise SatsfyError("Refund invoice amount must equal the amount the buyer paid.")
    label = f"satsfy_refund_{current['id']}"
    try:
        refuse_if_spends_hold(db, args, expected)
        result = cln_call(
            args.lightning_cli, args.rpc_file, "pay",
            [f"bolt11={bolt11}", f"label={label}", f"maxfee={int(current['fee_msat'])}msat", "retry_for=20"],
            args.network, timeout=40,
        )
    except SatsfyError as exc:
        with db:
            db.execute(
                "UPDATE relay_invoices SET recovery_status='held', refund_detail=? WHERE id=? AND recovery_status!='refunded'",
                (str(exc)[:300], current["id"]),
            )
        raise
    if result.get("status") != "complete":
        with db:
            db.execute(
                "UPDATE relay_invoices SET recovery_status='held', refund_detail=? WHERE id=? AND recovery_status!='refunded'",
                ("Refund payment did not complete.", current["id"]),
            )
        raise SatsfyError("Refund payment did not complete.")
    reported = result.get("amount_msat")
    if reported is not None and parse_msat(reported) < expected:
        with db:
            db.execute(
                "UPDATE relay_invoices SET recovery_status='held', refund_detail=? WHERE id=? AND recovery_status!='refunded'",
                (f"Refund paid {parse_msat(reported)} msat; expected {expected}.", current["id"]),
            )
        raise SatsfyError("Refund payment was smaller than the amount the buyer paid.")
    with db:
        updated = db.execute(
            "UPDATE relay_invoices SET recovery_status='refunded', refund_bolt11=?, refund_detail='' WHERE id=? AND forward_status!='paid' AND recovery_status!='refunded'",
            (bolt11, current["id"]),
        ).rowcount
    if not updated:
        raise SatsfyError("This payment was already refunded.")
    return {"status": "paid", "recovery": "refunded", "refund_bolt11": bolt11, "received_msat": expected}


def create_relay_invoice(db: sqlite3.Connection, args: argparse.Namespace, peer: sqlite3.Row, stem_id: int) -> dict[str, Any]:
    fee = operator_fee_sats(args)
    if fee < 1:
        raise SatsfyError("Set --operator-fee to at least 1 sat before relaying another node's sale.")
    origin = http_json("POST", f"{peer['base_url']}/api/stems/{stem_id}/invoice", b"{}")
    amount_sats = origin.get("amount_sats")
    bolt11 = origin.get("bolt11")
    payment_hash = str(origin.get("payment_hash", "")).lower()
    status_url = origin.get("status_url")
    if isinstance(amount_sats, bool) or not isinstance(amount_sats, int) or amount_sats < 1:
        raise SatsfyError("Peer invoice did not include a price.")
    if not isinstance(bolt11, str) or not isinstance(status_url, str) or not re.fullmatch(r"[0-9a-f]{64}", payment_hash):
        raise SatsfyError("Peer invoice response was incomplete.")
    if bolt11_amount_msat(bolt11) != amount_sats * 1000:
        raise SatsfyError("Peer invoice amount does not match its BOLT11 invoice.")
    origin_status = absolute_peer_url(peer["base_url"], status_url)
    total = amount_sats + fee
    label = f"satsfy_relay_{peer['id']}_{stem_id}_{uuid.uuid4().hex[:12]}"
    invoice = cln_call(args.lightning_cli, args.rpc_file, "invoice",
                       [f"amount_msat={total}sat", f"label={label}", f"description=Satsfy relay stem {stem_id}"[:120], f"expiry={args.invoice_expiry}"], args.network)
    local_bolt11, local_hash = checked_invoice(invoice, total)
    name = operator_name(args)
    with db:
        db.execute(
            "INSERT INTO relay_invoices(label,payment_hash,bolt11,amount_msat,fee_msat,operator_name,origin_url,origin_stem_id,origin_bolt11,origin_payment_hash,origin_amount_msat,origin_status_url,status,forward_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'unpaid','pending',?)",
            (label, local_hash, local_bolt11, total * 1000, fee * 1000, name, peer["base_url"], stem_id, bolt11, payment_hash, amount_sats * 1000, origin_status, now()),
        )
    return {"origin": peer["base_url"], "origin_stem_id": stem_id, "stem_price_sats": amount_sats, "operator_fee_sats": fee,
            "amount_sats": total, "bolt11": local_bolt11, "payment_hash": local_hash, "status_url": f"/api/invoices/{local_hash}"}


def command_peer(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if args.peer_command == "add":
        base = peer_base(args.url)
        try:
            with db:
                cur = db.execute("INSERT INTO peers(base_url, added_at) VALUES(?,?)", (base, now()))
        except sqlite3.IntegrityError as exc:
            raise SatsfyError(f"Peer already exists: {base}") from exc
        print(f"Added peer #{cur.lastrowid}: {base}")
        return
    if args.peer_command == "list":
        rows = db.execute("SELECT id,base_url,added_at FROM peers ORDER BY id").fetchall()
        if not rows:
            print("No peers yet. Add one with: satsfy peer add https://node.example")
            return
        for row in rows:
            print(f"#{row['id']}  {row['base_url']}  added {row['added_at']}")
        return
    with db:
        deleted = db.execute("DELETE FROM peers WHERE id=?", (args.id,)).rowcount
    if not deleted:
        raise SatsfyError(f"No peer with id {args.id}.")
    print(f"Removed peer #{args.id}.")


def fee_totals(db: sqlite3.Connection) -> tuple[int, int]:
    hosted = db.execute("SELECT COALESCE(SUM(amount_msat),0) AS amount FROM royalty_credits WHERE destination='this lightning node'").fetchone()["amount"]
    relayed = db.execute(
        "SELECT COALESCE(SUM(n.amount_msat),0) AS amount FROM node_fees n JOIN relay_invoices r ON r.id=n.relay_invoice_id WHERE r.recovery_status!='refunded'"
    ).fetchone()["amount"]
    return int(hosted), int(relayed)


def command_fees(_args: argparse.Namespace, db: sqlite3.Connection) -> None:
    hosted, relayed = fee_totals(db)
    print(f"Hosting fees: {format_amount(hosted)}")
    print(f"Relay fees:   {format_amount(relayed)}")
    print(f"Total:        {format_amount(hosted + relayed)}")
    held = held_collaborator_msat(db)
    outside = " A payment sent with lightning-cli is outside this check." if held else ""
    print(f"Held for collaborators: {format_amount(held)}.{outside}")
    print("These are sats received by this Lightning node. Refunded relay sales are not included. Collaborator splits are not included.")


def command_payouts(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if not args.pay_collaborators:
        print("Collaborator payouts are off. Pass --pay-collaborators to keysend stored compressed pubkeys.")
        print("Other destinations stay ledger notes.")
        return
    for line in settle_collaborators(db, args):
        print(line)


def command_relay(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if args.relay_command == "list":
        rows = db.execute(
            "SELECT id,payment_hash,status,forward_status,recovery_status,amount_msat,fee_msat,origin_url FROM relay_invoices ORDER BY id"
        ).fetchall()
        if not rows:
            print("No relayed sales yet.")
            return
        for row in rows:
            print(
                f"#{row['id']} {row['status']}/{row['forward_status']}/{row['recovery_status']} "
                f"{format_amount(row['amount_msat'])} fee {format_amount(row['fee_msat'])} {row['origin_url']} {row['payment_hash']}"
            )
        return
    payment_hash = args.payment_hash.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", payment_hash):
        raise SatsfyError("Payment hash must be 64 hexadecimal characters.")
    order = db.execute("SELECT * FROM relay_invoices WHERE payment_hash=?", (payment_hash,)).fetchone()
    if not order:
        raise SatsfyError("No relayed invoice with that payment hash.")
    result = refund_relay_invoice(db, args, order, args.bolt11.strip())
    print(f"Refund sent. Recovery is {result['recovery']}.")


def command_serve(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    fee = operator_fee_sats(args)
    name = operator_name(args)
    httpd = make_server(args)
    host, port = httpd.server_address[:2]
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: server is bound to a non-loopback interface. Put it behind HTTPS and a firewall before public use.", file=sys.stderr)
    print(f"Satsfy node listening at http://{host}:{port}")
    offer = subscription_offer(args)
    if offer["offered"]:
        print(f"Pass: {offer['price_sats']} sats for {offer['days']} days. A paid pass is split across stems published at that moment. Pubkey shares are sent when --pay-collaborators is set.")
    share = public_url(args)
    if share:
        print(f"Buyer address: {share}")
    else:
        print("Buyer page is on this computer. Set --public-url after you put HTTPS in front of the node.")
    held = held_collaborator_msat(db)
    if held:
        print(f"Held for collaborators: {format_amount(held)}. Those sats stay in this wallet until the keysends complete.")
    print(f"Operator fee: {fee} sats per sale, kept by {name} in this Lightning wallet.")
    print("GET /api/node · GET /api/status · GET /STATUS.txt · GET /INSTALL.txt · GET /api/network · GET /api/fees · POST /api/stems/{id}/invoice · GET /api/invoices/{payment_hash}")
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
    subscription_offer(args)
    public_url(args)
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
                if path in {"/", "/styles.css", "/frontend.js", "/README.md", "/STATUS.txt", "/INSTALL.txt"}:
                    static_files = {"/": ("index.html", "text/html; charset=utf-8"),
                                    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                                    "/frontend.js": ("frontend.js", "text/javascript; charset=utf-8"),
                                    "/README.md": ("README.md", "text/plain; charset=utf-8"),
                                    "/STATUS.txt": ("STATUS.txt", "text/plain; charset=utf-8"),
                                    "/INSTALL.txt": ("INSTALL.txt", "text/plain; charset=utf-8")}
                    filename, content_type = static_files[path]
                    data = (Path(__file__).parent / filename).read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path == "/api/node":
                    fee = operator_fee_sats(args)
                    self.reply_json(200, {"software": "satsfy", "name": operator_name(args), "fee_sats": fee,
                                          "network": args.network or "bitcoin", "pay_collaborators": bool(getattr(args, "pay_collaborators", False)),
                                          "subscription": subscription_offer(args), "public_url": public_url(args)})
                    return
                if path == "/api/nostr":
                    self.reply_json(200, nostr_status())
                    return
                if path == "/api/status":
                    self.reply_json(200, public_status(args))
                    return
                if path == "/api/fees":
                    with database(db_path) as db2:
                        hosted, relayed = fee_totals(db2)
                        held = held_collaborator_msat(db2)
                    receivable = channel_receivable_msat(args)
                    body = {"hosting_msat": hosted, "relay_msat": relayed, "total_msat": hosted + relayed,
                            "held_msat": held, "public_url": public_url(args)}
                    if receivable is not None:
                        body["receivable_sats"] = receivable // 1000
                    self.reply_json(200, body)
                    return
                if path == "/api/network":
                    fee = operator_fee_sats(args)
                    with database(db_path) as db2:
                        local_rows = published_stem_views(db2, fee)
                        peers = db2.execute("SELECT id,base_url FROM peers ORDER BY id").fetchall()
                    peer_views = []
                    for peer in peers:
                        view: dict[str, Any] = {"id": peer["id"], "base_url": peer["base_url"], "stems": []}
                        try:
                            remote = http_json("GET", f"{peer['base_url']}/api/node")
                            catalog = http_json("GET", f"{peer['base_url']}/api/stems")
                            view["name"] = remote.get("name", "")
                            view["fee_sats"] = remote.get("fee_sats", 0)
                            view["stems"] = catalog.get("stems", []) if isinstance(catalog.get("stems"), list) else []
                        except SatsfyError as exc:
                            view["error"] = str(exc)
                        peer_views.append(view)
                    self.reply_json(200, {"node": {"name": operator_name(args), "fee_sats": fee, "subscription": subscription_offer(args), "public_url": public_url(args)},
                                          "stems": local_rows, "peers": peer_views})
                    return
                if path == "/api/stems":
                    fee = operator_fee_sats(args)
                    with database(db_path) as db2:
                        stems = published_stem_views(db2, fee)
                    self.reply_json(200, {"stems": stems})
                    return
                match = re.fullmatch(r"/api/stems/(\d+)", path)
                if match:
                    fee = operator_fee_sats(args)
                    with database(db_path) as db2:
                        stems = [row for row in published_stem_views(db2, fee) if int(row["id"]) == int(match.group(1))]
                    if not stems:
                        self.reply_json(404, {"error": "Stem not found."}); return
                    self.reply_json(200, stems[0]); return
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
                            settle_collaborators(db2, args)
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
                match = re.fullmatch(r"/api/relay-downloads/([A-Za-z0-9_-]{32,64})", path)
                if match:
                    token_hash = hashlib.sha256(match.group(1).encode()).hexdigest()
                    with database(db_path) as db2:
                        grant = db2.execute(
                            "SELECT d.expires_at,r.* FROM relay_downloads d JOIN relay_invoices r ON r.id=d.relay_invoice_id WHERE d.token_hash=?",
                            (token_hash,),
                        ).fetchone()
                    if not grant or grant["expires_at"] < int(time.time()) or grant["forward_status"] != "paid":
                        self.reply_json(403, {"error": "Relay download link is invalid or expired."}); return
                    origin_status = http_json("GET", grant["origin_status_url"])
                    origin_download = origin_status.get("download_url")
                    if origin_status.get("status") != "paid" or not isinstance(origin_download, str):
                        self.reply_json(409, {"error": "The origin node has not released the file."}); return
                    data, content_type = fetch_peer_bytes(absolute_peer_url(grant["origin_url"], origin_download))
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                match = re.fullmatch(r"/api/passes/([0-9a-fA-F]{64})", path)
                if match:
                    with database(db_path) as db2:
                        local = db2.execute("SELECT * FROM passes WHERE payment_hash=?", (match.group(1).lower(),)).fetchone()
                        if not local:
                            self.reply_json(404, {"error": "Pass invoice not found."}); return
                        self.reply_json(200, settle_pass(db2, args, local))
                    return
                match = re.fullmatch(r"/api/passes/play/(\d+)/([A-Za-z0-9_-]{32,64})", path)
                if match:
                    token_hash = hashlib.sha256(match.group(2).encode()).hexdigest()
                    with database(db_path) as db2:
                        grant = db2.execute(
                            "SELECT p.expires_at,p.status FROM pass_grants g JOIN passes p ON p.id=g.pass_id WHERE g.token_hash=?",
                            (token_hash,),
                        ).fetchone()
                        stem = db2.execute("SELECT path,sha256,published FROM stems WHERE id=?", (int(match.group(1)),)).fetchone()
                    if not grant or grant["status"] != "paid" or int(grant["expires_at"] or 0) < int(time.time()):
                        self.reply_json(403, {"error": "Pass is invalid or expired."}); return
                    if not stem or not stem["published"]:
                        self.reply_json(404, {"error": "Stem not found."}); return
                    source = Path(stem["path"])
                    if not source.is_file():
                        self.reply_json(410, {"error": "The source file is no longer available."}); return
                    if not hmac.compare_digest(digest_file(source), stem["sha256"]):
                        self.reply_json(409, {"error": "The source file has changed since it was cataloged."}); return
                    self.send_audio(source)
                    return
                match = re.fullmatch(r"/api/invoices/([0-9a-fA-F]{64})", path)
                if match:
                    with database(db_path) as db2:
                        local = db2.execute("SELECT * FROM invoices WHERE payment_hash=?", (match.group(1).lower(),)).fetchone()
                        if not local:
                            order = db2.execute("SELECT * FROM relay_invoices WHERE payment_hash=?", (match.group(1).lower(),)).fetchone()
                            if not order:
                                self.reply_json(404, {"error": "Invoice not found."}); return
                            self.reply_json(200, settle_relay_invoice(db2, args, order))
                            return
                        remote = get_remote_invoice(args, local)
                        if not remote:
                            self.reply_json(404, {"error": "Invoice is missing from the configured Lightning node."}); return
                        status = remote.get("status")
                        if status == "paid":
                            _first_record, received = record_paid_invoice(db2, local, remote)
                            settle_collaborators(db2, args)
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

        def send_audio(self, source: Path) -> None:
            types = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}
            size = source.stat().st_size
            start, end = 0, max(0, size - 1)
            status = 200
            header = self.headers.get("Range", "")
            if header.startswith("bytes=") and size:
                piece = header[6:].split(",", 1)[0].strip()
                left, _, right = piece.partition("-")
                try:
                    if left:
                        start = int(left)
                        end = int(right) if right else size - 1
                    elif right:
                        start = max(0, size - int(right))
                        end = size - 1
                    else:
                        raise ValueError
                except ValueError:
                    start, end = 0, -1
                if start < 0 or start >= size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
            length = 0 if size == 0 else end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", types.get(source.suffix.lower(), "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with source.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining:
                    block = handle.read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)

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
                                settle_collaborators(db2, args)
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
            refund_match = re.fullmatch(r"/api/invoices/([0-9a-fA-F]{64})/refund", post_path)
            if refund_match:
                if self.limited():
                    self.reply_json(429, {"error": "Refund request rate limit reached. Try again later."}); return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 2 or length > 4096:
                        self.reply_json(413, {"error": "Refund body must be under 4096 bytes."}); return
                    try:
                        body = json.loads(self.rfile.read(length))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        self.reply_json(400, {"error": "Refund body must be JSON."}); return
                    bolt11 = body.get("bolt11") if isinstance(body, dict) else None
                    if not isinstance(bolt11, str):
                        self.reply_json(400, {"error": "JSON body needs a string bolt11 field."}); return
                    with database(db_path) as db2:
                        order = db2.execute("SELECT * FROM relay_invoices WHERE payment_hash=?", (refund_match.group(1).lower(),)).fetchone()
                        if not order:
                            self.reply_json(404, {"error": "Refunds are for relayed payments held on this node."}); return
                        self.reply_json(200, refund_relay_invoice(db2, args, order, bolt11.strip()))
                except SatsfyError as exc:
                    self.reply_json(503, {"error": str(exc)})
                except (OSError, sqlite3.Error, ValueError) as exc:
                    self.reply_error(exc)
                return
            relay_match = re.fullmatch(r"/api/network/peers/(\d+)/stems/(\d+)/invoice", post_path)
            if relay_match:
                if self.limited():
                    self.reply_json(429, {"error": "Invoice creation rate limit reached. Try again later."}); return
                try:
                    with database(db_path) as db2:
                        peer = db2.execute("SELECT * FROM peers WHERE id=?", (int(relay_match.group(1)),)).fetchone()
                        if not peer:
                            self.reply_json(404, {"error": "Peer not found."}); return
                        self.reply_json(201, create_relay_invoice(db2, args, peer, int(relay_match.group(2))))
                except SatsfyError as exc:
                    self.reply_json(503, {"error": str(exc)})
                except (OSError, sqlite3.Error) as exc:
                    self.reply_error(exc)
                return
            if post_path == "/api/subscribe":
                if self.limited():
                    self.reply_json(429, {"error": "Request rate limit reached. Try again later."}); return
                try:
                    offer = subscription_offer(args)
                    if not offer["offered"]:
                        self.reply_json(404, {"error": "This node is not offering a pass."}); return
                    with database(db_path) as db2:
                        self.reply_json(201, create_pass_invoice(db2, args))
                except SatsfyError as e:
                    self.reply_json(503, {"error": str(e)})
                except (OSError, sqlite3.Error) as e:
                    self.reply_error(e)
                return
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
                    self.reply_json(201, create_stem_invoice(db2, args, stem, args.invoice_expiry))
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
    passed = db.execute("SELECT recipient,destination,SUM(amount_msat) amount FROM pass_credits GROUP BY recipient,destination ORDER BY recipient").fetchall()
    if not rows and not passed:
        print("No confirmed payments or royalty credits yet.")
        return
    if rows:
        print("Confirmed royalty credits. Pubkey destinations are keyed only when --pay-collaborators is set:")
        for r in rows:
            dest = r['destination'] or "destination not configured"
            print(f"  {r['recipient']:<24} {format_amount(r['amount']):>14}  {dest}")
    if passed:
        print("Pass credits, split by the published catalog at the moment the pass was paid:")
        for r in passed:
            dest = r['destination'] or "destination not configured"
            print(f"  {r['recipient']:<24} {format_amount(r['amount']):>14}  {dest}")
    held = held_collaborator_msat(db)
    outside = " A payment sent with lightning-cli is outside this check." if held else ""
    print(f"Held for collaborators: {format_amount(held)}. A failed keysend stays in this wallet until it completes.{outside}")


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


def command_claim(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    """Ask NAK to sign this file's SHA-256. Satsfy stores the event and does not sign it."""
    stem = get_stem(db, args.id)
    source = Path(stem["path"])
    if not source.is_file():
        raise SatsfyError("The source file is no longer available.")
    current = digest_file(source)
    if not hmac.compare_digest(current, stem["sha256"]):
        raise SatsfyError("The source file has changed since it was cataloged.")
    nak = shutil.which(args.nak) or (args.nak if Path(args.nak).is_file() else "")
    if not nak:
        raise SatsfyError("Install NAK to sign the file hash. Satsfy does not sign by itself.")
    if not os.environ.get("NOSTR_SECRET_KEY"):
        raise SatsfyError("Set NOSTR_SECRET_KEY for NAK. Satsfy does not store that key.")
    content = f"satsfy-claim\n{stem['sha256']}\n"
    try:
        signed = subprocess.run([nak, "event", "-k", "1", "-c", content], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SatsfyError(f"NAK could not sign the claim: {exc}") from exc
    if signed.returncode:
        detail = (signed.stderr or signed.stdout).strip()
        raise SatsfyError(f"NAK did not sign the claim: {detail[:300]}")
    try:
        event = json.loads(signed.stdout)
    except json.JSONDecodeError as exc:
        raise SatsfyError("NAK did not return a signed event.") from exc
    pubkey = str(event.get("pubkey") or "")
    if event.get("content") != content or not re.fullmatch(r"[0-9a-fA-F]{64}", pubkey):
        raise SatsfyError("NAK returned an event that does not claim this file hash.")
    try:
        verified = subprocess.run([nak, "verify"], input=json.dumps(event), text=True, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SatsfyError(f"NAK could not check the claim: {exc}") from exc
    if verified.returncode:
        raise SatsfyError("NAK did not accept the claim signature.")
    with db:
        db.execute(
            "INSERT INTO claims(stem_id,sha256,pubkey,event_json,created_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(stem_id) DO UPDATE SET sha256=excluded.sha256, pubkey=excluded.pubkey, event_json=excluded.event_json, created_at=excluded.created_at",
            (stem["id"], stem["sha256"], pubkey.lower(), json.dumps(event), now()),
        )
    print(f"Claim recorded for stem #{stem['id']} ({stem['name']}).")
    print(f"Key {pubkey.lower()} signed SHA-256 {stem['sha256']}.")
    print("This is a claim by that key. It is not a copyright judgment, and it does not remove a copy from another node.")


def command_provenance_note(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    if not TXID_RE.fullmatch(args.txid):
        raise SatsfyError("Transaction id must be exactly 64 hexadecimal characters.")
    with db:
        db.execute("INSERT INTO provenance(stem_id,txid,noted_at) VALUES(?,?,?) ON CONFLICT(stem_id) DO UPDATE SET txid=excluded.txid,noted_at=excluded.noted_at",
                   (args.id, args.txid.lower(), now()))
    print(f"Recorded transaction reference for stem #{args.id} ({stem['name']}).")
    print("The reference is not independently verified as an Ordinals inscription. Use inscribe --commit to ask ord.")


INSCRIPTION_ID_RE = re.compile(r"^[0-9a-fA-F]{64}i\d+$")


def parse_ord_inscription(output: str) -> tuple[str, str]:
    """Read a reveal txid and inscription id from ord's JSON or labeled text. Do not invent either."""
    text = output.strip()
    reveal = ""
    inscription_id = ""
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                parsed = None
    if isinstance(parsed, dict):
        reveal = str(parsed.get("reveal") or parsed.get("txid") or "")
        inscriptions = parsed.get("inscriptions")
        if isinstance(inscriptions, list) and inscriptions:
            first = inscriptions[0]
            if isinstance(first, dict):
                inscription_id = str(first.get("id") or first.get("inscription_id") or "")
            elif isinstance(first, str):
                inscription_id = first
        if not inscription_id:
            inscription_id = str(parsed.get("inscription_id") or parsed.get("inscription") or "")
    if not INSCRIPTION_ID_RE.fullmatch(inscription_id):
        found = re.search(r"\b([0-9a-fA-F]{64}i\d+)\b", text)
        inscription_id = found.group(1) if found else ""
    if not TXID_RE.fullmatch(reveal):
        labeled = re.search(r"\breveal\b[^0-9a-fA-F]{0,40}([0-9a-fA-F]{64})", text, re.IGNORECASE)
        if not labeled:
            labeled = re.search(r"\btxid\b[^0-9a-fA-F]{0,40}([0-9a-fA-F]{64})", text, re.IGNORECASE)
        reveal = labeled.group(1) if labeled else ""
    if not TXID_RE.fullmatch(reveal):
        prefix = inscription_id[:64].lower() if inscription_id else ""
        standalone = [item for item in re.findall(r"\b([0-9a-fA-F]{64})\b", text) if item.lower() != prefix]
        reveal = standalone[0] if len(standalone) == 1 else ""
    if TXID_RE.fullmatch(reveal) and INSCRIPTION_ID_RE.fullmatch(inscription_id):
        return reveal.lower(), inscription_id.lower()
    return "", ""


def command_inscribe(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    if not args.commit:
        raise SatsfyError("Inscribing spends bitcoin and cannot be undone. Re-run with --commit after you have checked the file and the fee rate.")
    if not shutil.which(args.ord_cli) and not Path(args.ord_cli).is_file():
        raise SatsfyError(f"Cannot find ord ({args.ord_cli}). Install ord and retry.")
    cmd = [args.ord_cli]
    network_flag = {"regtest": "--regtest", "signet": "--signet", "testnet": "--testnet", "testnet4": "--testnet4"}.get(args.network or "")
    if network_flag:
        cmd.append(network_flag)
    if args.ord_data_dir:
        cmd.extend(["--data-dir", str(Path(args.ord_data_dir).expanduser())])
    cmd.extend(["wallet", "inscribe", "--file", stem["path"]])
    if args.fee_rate is not None:
        if args.fee_rate < 1:
            raise SatsfyError("Fee rate must be at least 1 sat/vB.")
        cmd.extend(["--fee-rate", str(args.fee_rate)])
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SatsfyError(f"ord could not run: {exc}") from exc
    output = result.stdout or ""
    if result.stderr:
        output = f"{output}\n{result.stderr}"
    if result.returncode:
        raise SatsfyError(f"ord failed: {output.strip()[:400]}")
    reveal, inscription_id = parse_ord_inscription(output)
    if not reveal or not inscription_id:
        raise SatsfyError("ord finished without a reveal transaction and an inscription id. Nothing was recorded.")
    with db:
        db.execute(
            "INSERT INTO provenance(stem_id,txid,inscription_id,noted_at) VALUES(?,?,?,?) "
            "ON CONFLICT(stem_id) DO UPDATE SET txid=excluded.txid, inscription_id=excluded.inscription_id, noted_at=excluded.noted_at",
            (stem["id"], reveal, inscription_id, now()),
        )
    print(f"Recorded reveal {reveal} and inscription {inscription_id} for stem #{stem['id']} ({stem['name']}).")
    print("Those values are what ord printed. Satsfy did not re-check them on chain.")


def configured_relays() -> list[str]:
    raw = os.environ.get("SATSFY_NOSTR_RELAYS", "").strip()
    if not raw:
        raw = "wss://nos.lol,wss://relay.damus.io,wss://relay.primal.net"
    relays: list[str] = []
    for part in raw.split(","):
        relay = part.strip()
        parsed = urlparse(relay)
        if parsed.scheme != "wss" or not parsed.hostname or parsed.username or parsed.password:
            continue
        if parsed.query or parsed.fragment:
            continue
        relays.append(relay)
        if len(relays) == 5:
            break
    return relays


def nostr_pubkey(nak: str, secret: str) -> str:
    if not nak or not secret:
        return ""
    try:
        result = subprocess.run(
            [nak, "key", "public"],
            input=secret + "\n",
            text=True,
            capture_output=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode:
        return ""
    for line in result.stdout.splitlines():
        token = line.strip()
        if re.fullmatch(r"[0-9a-fA-F]{64}", token):
            return token.lower()
    return ""


def relay_reachable(nak: str, url: str) -> bool:
    try:
        result = subprocess.run(
            [nak, "req", "-k", "1", "-l", "1", url],
            text=True,
            capture_output=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def nostr_status() -> dict[str, Any]:
    """Report NAK and relay reachability. The secret key is never included."""
    nak = shutil.which("nak") or ""
    secret = os.environ.get("NOSTR_SECRET_KEY", "").strip()
    relays = configured_relays()
    cache_key = (nak, bool(secret), tuple(relays))
    now_ts = time.time()
    if _NOSTR_CACHE["key"] == cache_key and now_ts - float(_NOSTR_CACHE["at"]) < 45 and isinstance(_NOSTR_CACHE["body"], dict):
        return _NOSTR_CACHE["body"]
    pubkey = nostr_pubkey(nak, secret) if nak and secret else ""
    if nak and relays:
        with ThreadPoolExecutor(max_workers=len(relays)) as pool:
            flags = list(pool.map(lambda url: relay_reachable(nak, url), relays))
        probed = [{"url": url, "reachable": ok} for url, ok in zip(relays, flags)]
    else:
        probed = [{"url": url, "reachable": False} for url in relays]
    reached = sum(1 for row in probed if row["reachable"])
    connected = bool(pubkey) and reached > 0
    if connected:
        detail = "NAK derived the public key and at least one relay accepted a read."
    elif pubkey:
        detail = "NAK derived the public key. No configured relay answered."
    elif nak and not secret:
        detail = "NAK is installed. Set NOSTR_SECRET_KEY to use this node's signer."
    elif not nak:
        detail = "Install NAK to derive a public key and check relays."
    else:
        detail = "NAK could not derive a public key from NOSTR_SECRET_KEY."
    body = {
        "connected": connected,
        "nak": bool(nak),
        "signer": bool(secret),
        "pubkey": pubkey or None,
        "relays": probed,
        "detail": detail,
    }
    _NOSTR_CACHE["key"] = cache_key
    _NOSTR_CACHE["at"] = now_ts
    _NOSTR_CACHE["body"] = body
    return body


_LIGHTNING_CACHE: dict[str, Any] = {"at": 0.0, "body": None}


def status_document() -> bytes:
    return (Path(__file__).resolve().parent / "STATUS.txt").read_bytes()


def status_records(text: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Read the security and upgrade lines from STATUS.txt."""
    section = ""
    security: list[dict[str, str]] = []
    upgrades: list[dict[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line == "SECURITY UPDATES":
            section = "security"
            continue
        if line == "APP UPGRADES":
            section = "upgrades"
            continue
        if not line.startswith("- ") or section not in {"security", "upgrades"}:
            if line.isupper() and " " in line:
                section = ""
            continue
        parts = [part.strip() for part in line[2:].split("|")]
        if section == "security" and len(parts) == 3:
            security.append({"date": parts[0], "id": parts[1], "summary": parts[2]})
        elif section == "upgrades" and len(parts) == 3:
            upgrades.append({"version": parts[0], "date": parts[1], "summary": parts[2]})
    return security, upgrades


def lightning_brief(args: argparse.Namespace) -> dict[str, Any]:
    now_ts = time.time()
    cached = _LIGHTNING_CACHE.get("body")
    if isinstance(cached, dict) and now_ts - float(_LIGHTNING_CACHE["at"]) < 20:
        return cached
    body: dict[str, Any] = {"reachable": False}
    if getattr(args, "rpc_file", ""):
        try:
            info = cln_call(args.lightning_cli, args.rpc_file, "getinfo", [], args.network, timeout=8)
        except SatsfyError:
            info = None
        if isinstance(info, dict):
            node_id = info.get("id")
            height = info.get("blockheight")
            body = {
                "reachable": True,
                "alias": info.get("alias") if isinstance(info.get("alias"), str) else "",
                "blockheight": height if isinstance(height, int) else None,
                "id": node_id.lower() if isinstance(node_id, str) and re.fullmatch(r"[0-9a-fA-F]{66}", node_id) else None,
                "network": info.get("network") if isinstance(info.get("network"), str) else "",
            }
    _LIGHTNING_CACHE["at"] = now_ts
    _LIGHTNING_CACHE["body"] = body
    return body


def public_status(args: argparse.Namespace) -> dict[str, Any]:
    document = status_document()
    security, upgrades = status_records(document.decode("utf-8"))
    cached = _NOSTR_CACHE.get("body")
    nostr = cached if isinstance(cached, dict) else {}
    return {
        "software": "satsfy",
        "status_version": "1",
        "node": {
            "running": True,
            "name": operator_name(args),
            "fee_sats": operator_fee_sats(args),
            "network": args.network or "bitcoin",
            "pay_collaborators": bool(getattr(args, "pay_collaborators", False)),
            "subscription": subscription_offer(args),
        },
        "lightning": lightning_brief(args),
        "nostr": {
            "connected": bool(nostr.get("connected")),
            "checked": bool(nostr),
            "pubkey": nostr.get("pubkey"),
            "detail": nostr.get("detail") or "Relay check has not run yet. GET /api/nostr runs it.",
        },
        "audit": {
            "sha256": hashlib.sha256(document).hexdigest(),
            "file": "/STATUS.txt",
            "signed": False,
        },
        "security_updates": security,
        "app_upgrades": upgrades,
    }


def command_zap_verify(args: argparse.Namespace, _db: sqlite3.Connection) -> None:
    path = Path(args.event).expanduser()
    try:
        event = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SatsfyError(f"Could not read the zap event: {exc}") from exc
    if not isinstance(event, dict) or event.get("kind") != 9735:
        raise SatsfyError("Zap receipt must be a JSON object of kind 9735.")
    tags = event.get("tags")
    if not isinstance(tags, list):
        raise SatsfyError("Zap receipt needs a tags array.")

    def tag_value(name: str) -> str | None:
        for item in tags:
            if isinstance(item, list) and len(item) >= 2 and item[0] == name and isinstance(item[1], str):
                return item[1]
        return None

    bolt11 = tag_value("bolt11")
    description = tag_value("description")
    recipient = tag_value("p")
    if not bolt11 or description is None or not recipient or not re.fullmatch(r"[0-9a-fA-F]{64}", recipient):
        raise SatsfyError("Zap receipt needs bolt11, description, and a 64-hex p tag.")
    try:
        request = json.loads(description)
    except json.JSONDecodeError as exc:
        raise SatsfyError("Zap description is not JSON.") from exc
    if not isinstance(request, dict) or request.get("kind") != 9734:
        raise SatsfyError("Zap description must be a kind 9734 request.")
    digest = hashlib.sha256(description.encode("utf-8")).digest()
    hashed = bolt11_description_hash(bolt11)
    if hashed is None:
        raise SatsfyError("BOLT11 invoice has no description hash.")
    if not hmac.compare_digest(digest, hashed):
        raise SatsfyError("Zap description hash does not match the invoice.")
    print("Description hash matches the invoice (SHA-256).")
    nak = shutil.which(args.nak) or (args.nak if Path(args.nak).is_file() else "")
    if not nak:
        print("Signature was not checked. Install NAK and run this command again to verify the secp256k1 signature.")
        return
    try:
        result = subprocess.run([nak, "verify"], input=json.dumps(event), text=True, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SatsfyError(f"NAK could not check the signature: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SatsfyError(f"NAK did not accept the signature: {detail[:300]}")
    print("Signature checked with NAK.")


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
                           "Derivative created with local MusicGen; source stem attribution retained.", args.publish,
                           "ai", f"Created by this node's MusicGen command ({args.model}).")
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
    p.add_argument("--operator-fee", type=int, default=0, help="Sats this node adds to each sale and keeps in its Lightning wallet")
    p.add_argument("--operator-name", default="Node", help="Name credited for the operator fee")
    p.add_argument("--pay-collaborators", action="store_true", help="Keysend royalty credits whose destination is a compressed secp256k1 pubkey")
    sub = p.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="Add an audio stem to your local catalog")
    add.add_argument("path"); add.add_argument("--name"); add.add_argument("--price", type=int, required=True)
    add.add_argument("--owner", default="Artist"); add.add_argument("--splits", help="e.g. Artist=70,Producer=20,Engineer=10")
    add.add_argument("--license", default="Personal use only; contact artist for licensing."); add.add_argument("--publish", action="store_true", help="Make this stem visible through the marketplace API")
    add.add_argument("--maker", choices=("human", "ai", "hybrid"), help="Who made the stem. Omit this to use a generator name found in the file, or leave it unstated.")
    add.set_defaults(func=command_add)
    derive = sub.add_parser("derive", help="Add a derivative file linked to its source stem")
    derive.add_argument("from_id", type=int); derive.add_argument("path"); derive.add_argument("--name"); derive.add_argument("--price", type=int, required=True)
    derive.add_argument("--owner", default="Artist"); derive.add_argument("--splits"); derive.add_argument("--license", default="Personal use only; contact artist for licensing."); derive.add_argument("--publish", action="store_true")
    derive.add_argument("--maker", choices=("human", "ai", "hybrid"), help="Who made the derivative. Omit this to use a generator name found in the file, or leave it unstated.")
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
    claim = sub.add_parser("claim", help="Sign a stem's SHA-256 with NAK. The signature is a claim by that key.")
    claim.add_argument("id", type=int)
    claim.add_argument("--nak", default="nak")
    claim.set_defaults(func=command_claim)
    inscribe = sub.add_parser("inscribe", help="Ask ord to inscribe a stem and record only the reveal it prints")
    inscribe.add_argument("id", type=int)
    inscribe.add_argument("--commit", action="store_true", help="Spend bitcoin. Required, because an inscription cannot be undone.")
    inscribe.add_argument("--ord-cli", default="ord")
    inscribe.add_argument("--fee-rate", type=int)
    inscribe.add_argument("--ord-data-dir")
    inscribe.set_defaults(func=command_inscribe)
    zap = sub.add_parser("zap-verify", help="Check a NIP-57 kind 9735 receipt against its invoice description hash")
    zap.add_argument("event")
    zap.add_argument("--nak", default="nak")
    zap.set_defaults(func=command_zap_verify)
    payouts = sub.add_parser("payouts", help="Keysend unpaid collaborator credits to stored compressed pubkeys")
    payouts.set_defaults(func=command_payouts)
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
    peer = sub.add_parser("peer", help="Remember another Satsfy node")
    peer_commands = peer.add_subparsers(dest="peer_command", required=True)
    peer_add = peer_commands.add_parser("add", help="Add a node by its HTTPS URL. HTTP is accepted only for localhost.")
    peer_add.add_argument("url"); peer_add.set_defaults(func=command_peer)
    peer_list = peer_commands.add_parser("list", help="List remembered nodes"); peer_list.set_defaults(func=command_peer)
    peer_remove = peer_commands.add_parser("remove", help="Forget a node")
    peer_remove.add_argument("id", type=int); peer_remove.set_defaults(func=command_peer)
    fees = sub.add_parser("fees", help="Show sats this node kept as operator fees"); fees.set_defaults(func=command_fees)
    relay = sub.add_parser("relay", help="List relayed sales or refund one that did not reach the origin")
    relay_commands = relay.add_subparsers(dest="relay_command", required=True)
    relay_list = relay_commands.add_parser("list", help="List relayed sales and their recovery state")
    relay_list.set_defaults(func=command_relay)
    relay_refund = relay_commands.add_parser("refund", help="Pay a buyer refund invoice for a held relay sale")
    relay_refund.add_argument("payment_hash")
    relay_refund.add_argument("bolt11")
    relay_refund.set_defaults(func=command_relay)

    def add_listen_arguments(target: argparse.ArgumentParser) -> None:
        target.add_argument("--host", default="127.0.0.1"); target.add_argument("--port", type=int, default=8000)
        target.add_argument("--invoice-expiry", type=int, default=3600); target.add_argument("--poll-expiry", type=int, default=3600)
        target.add_argument("--stream-chunk-seconds", type=int, default=10); target.add_argument("--stream-chunk-price", type=int, default=10)
        target.add_argument("--subscription-sats", type=int, default=0, help="Price of a play pass for this node's published stems. 0 turns the pass off.")
        target.add_argument("--subscription-days", type=int, default=30, help="How many days a paid pass lasts, from 1 to 365.")
        target.add_argument("--public-url", default="", help="HTTPS address buyers open after a proxy is in front. Does not change the bind address.")
        target.add_argument("--rate-limit", type=int, default=12, help="Maximum invoice requests per client IP per minute")
        target.add_argument("--access-log", action="store_true"); target.set_defaults(func=command_serve)

    serve = sub.add_parser("serve", help="Run a buyer-facing catalog and paid-download API")
    add_listen_arguments(serve)
    node = sub.add_parser("node", help="Run a Satsfy node on Bitcoin Lightning and keep the operator fee")
    add_listen_arguments(node)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        needs_lightning = args.command in ("invoice", "sync") or (
            args.command == "payouts" and args.pay_collaborators
        ) or (args.command == "relay" and getattr(args, "relay_command", "") == "refund")
        if needs_lightning and not args.rpc_file:
            raise SatsfyError("Set LIGHTNING_RPC to your Core Lightning RPC socket, or pass --rpc-file.")
        with database(args.db) as db:
            args.func(args, db)
        return 0
    except (SatsfyError, sqlite3.Error, OSError, ValueError) as e:
        print(f"satsfy: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
