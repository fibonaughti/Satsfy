"""SQLite catalog, royalty splits, bearer grants, and the public stem view."""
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
import ssl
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
PUBKEY_RE = re.compile(r"^0[23][0-9a-fA-F]{64}$")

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
      CREATE TABLE IF NOT EXISTS relay_splits (
        relay_invoice_id INTEGER PRIMARY KEY REFERENCES relay_invoices(id) ON DELETE CASCADE,
        origin_msat INTEGER NOT NULL CHECK(origin_msat > 0),
        fee_msat INTEGER NOT NULL CHECK(fee_msat >= 0),
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS api_tokens (
        token_hash TEXT PRIMARY KEY,
        scope TEXT NOT NULL CHECK(scope IN ('operator')),
        label TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS directory (
        pubkey TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        name TEXT NOT NULL,
        price_sats INTEGER NOT NULL CHECK(price_sats >= 0),
        maker TEXT NOT NULL DEFAULT 'undeclared',
        seen_at TEXT NOT NULL,
        PRIMARY KEY(pubkey, sha256)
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
    if "genre" not in columns:
        db.execute("ALTER TABLE stems ADD COLUMN genre TEXT NOT NULL DEFAULT 'Other'")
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
GENRES = ("EDM", "Rock", "Pop", "Jazz", "Other")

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

def normalize_genre(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return "Other"
    for name in GENRES:
        if text.lower() == name.lower():
            return name
    raise SatsfyError("Genre must be EDM, Rock, Pop, Jazz, or Other.")

def create_stem(db: sqlite3.Connection, path: Path, name: str, price: int,
                owner: str, split_spec: str | None, parent_id: int | None = None,
                license_text: str = "Personal use only; contact artist for licensing.", published: bool = False,
                maker: str = "undeclared", maker_detail: str = "", genre: str = "Other") -> int:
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
    genre = normalize_genre(genre)
    cur = db.execute(
        "INSERT INTO stems(name,path,sha256,price_sats,published,license,owner,parent_id,created_at,maker,maker_detail,genre) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (name.strip(), str(path), digest_file(path), price, int(published), license_text, owner.strip(), parent_id, now(), maker, maker_detail[:240], genre),
    )
    stem_id = int(cur.lastrowid)
    save_splits(db, stem_id, entries)
    return stem_id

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
    rows = db.execute("SELECT id,name,price_sats,sha256,license,owner,maker,maker_detail,genre FROM stems WHERE published=1 ORDER BY id").fetchall()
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

def allocate_by_weights(total: int, weights: list[int]) -> list[int]:
    whole = sum(weights)
    raw = [divmod(total * weight, whole) for weight in weights]
    base = [part for part, _remainder in raw]
    left = total - sum(base)
    order = sorted(range(len(raw)), key=lambda i: (raw[i][1], -i), reverse=True)
    for index in order[:left]:
        base[index] += 1
    return base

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

_BEARER_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")

def fresh_bearer(lifetime: int) -> tuple[str, str, int]:
    """Return a new bearer token, its SHA-256, and the unix expiry. The raw token is not stored."""
    token = secrets_token()
    return token, hashlib.sha256(token.encode()).hexdigest(), int(time.time()) + int(lifetime)

def reissue_http_status(exc: SatsfyError) -> int:
    text = str(exc)
    if "not on this node" in text or text.startswith("No "):
        return 404
    if "not marked paid" in text or "has ended" in text or "preview chunk" in text or "origin has not" in text:
        return 409
    return 400

def reissue_selector(payload: dict[str, Any]) -> tuple[str, str]:
    token = payload.get("token", "")
    payment_hash = payload.get("payment_hash", "")
    if not isinstance(token, str) or not isinstance(payment_hash, str):
        raise SatsfyError("Send the old download token or the 64-character payment hash.")
    token = token.strip()
    payment_hash = payment_hash.strip().lower()
    if token and payment_hash:
        raise SatsfyError("Send the old token or the payment hash, not both.")
    if token:
        if not _BEARER_RE.fullmatch(token):
            raise SatsfyError("Send the old download token or the 64-character payment hash.")
        return "token", token
    if re.fullmatch(r"[0-9a-f]{64}", payment_hash):
        return "hash", payment_hash
    raise SatsfyError("Send the old download token or the 64-character payment hash.")

def reissue_stem_download(db: sqlite3.Connection, lifetime: int, kind: str, value: str) -> dict[str, Any]:
    """Replace a paid stem link. Does not create an invoice and does not call Lightning."""
    if kind == "token":
        row = db.execute(
            "SELECT i.* FROM downloads d JOIN invoices i ON i.id=d.invoice_id WHERE d.token_hash=?",
            (hashlib.sha256(value.encode()).hexdigest(),),
        ).fetchone()
        if not row:
            raise SatsfyError("That download token is not on this node.")
    else:
        row = db.execute("SELECT * FROM invoices WHERE payment_hash=?", (value,)).fetchone()
        if not row:
            raise SatsfyError("No stem invoice with that payment hash.")
    if row["stream_id"] is not None:
        raise SatsfyError("That payment is a preview chunk. Ask for a new chunk link instead.")
    if row["status"] != "paid":
        raise SatsfyError("That payment is not marked paid, so no new link is issued.")
    token, digest, expires = fresh_bearer(lifetime)
    with db:
        db.execute(
            "INSERT INTO downloads(token_hash,invoice_id,expires_at,created_at) VALUES(?,?,?,?)",
            (digest, row["id"], expires, now()),
        )
    return {"reissued": True, "download_url": f"/download/{token}", "download_expires_at": expires,
            "payment_hash": row["payment_hash"]}

def reissue_chunk_download(db: sqlite3.Connection, lifetime: int, kind: str, value: str) -> dict[str, Any]:
    """Replace a paid preview-chunk link. Does not create an invoice."""
    if kind == "token":
        row = db.execute(
            "SELECT d.stream_id,d.chunk_index,i.status,i.payment_hash FROM stream_chunk_downloads d "
            "JOIN stream_chunks c ON c.stream_id=d.stream_id AND c.chunk_index=d.chunk_index "
            "JOIN invoices i ON i.id=c.invoice_id WHERE d.token_hash=?",
            (hashlib.sha256(value.encode()).hexdigest(),),
        ).fetchone()
        if not row:
            raise SatsfyError("That chunk token is not on this node.")
    else:
        row = db.execute(
            "SELECT c.stream_id,c.chunk_index,i.status,i.payment_hash FROM invoices i "
            "JOIN stream_chunks c ON c.invoice_id=i.id WHERE i.payment_hash=?",
            (value,),
        ).fetchone()
        if not row:
            raise SatsfyError("No preview chunk with that payment hash.")
    if row["status"] != "paid":
        raise SatsfyError("That chunk is not marked paid, so no new link is issued.")
    token, digest, expires = fresh_bearer(lifetime)
    with db:
        db.execute(
            "INSERT INTO stream_chunk_downloads(token_hash,stream_id,chunk_index,expires_at,created_at) VALUES(?,?,?,?,?)",
            (digest, row["stream_id"], row["chunk_index"], expires, now()),
        )
    return {"reissued": True, "chunk_url": f"/api/stream-chunks/{token}", "chunk_expires_at": expires,
            "chunk_index": row["chunk_index"], "payment_hash": row["payment_hash"]}

def reissue_relay_download(db: sqlite3.Connection, lifetime: int, kind: str, value: str) -> dict[str, Any]:
    """Replace a relay download link after the origin was paid. Does not pay anyone again."""
    if kind == "token":
        row = db.execute(
            "SELECT r.* FROM relay_downloads d JOIN relay_invoices r ON r.id=d.relay_invoice_id WHERE d.token_hash=?",
            (hashlib.sha256(value.encode()).hexdigest(),),
        ).fetchone()
        if not row:
            raise SatsfyError("That relay token is not on this node.")
    else:
        row = db.execute("SELECT * FROM relay_invoices WHERE payment_hash=?", (value,)).fetchone()
        if not row:
            raise SatsfyError("No relay payment with that payment hash.")
    if row["status"] != "paid":
        raise SatsfyError("That relay payment is not marked paid, so no new link is issued.")
    if row["forward_status"] != "paid":
        raise SatsfyError("The origin has not been paid, so the file is not released.")
    token, digest, expires = fresh_bearer(lifetime)
    with db:
        db.execute(
            "INSERT INTO relay_downloads(token_hash,relay_invoice_id,expires_at,created_at) VALUES(?,?,?,?)",
            (digest, row["id"], expires, now()),
        )
    return {"reissued": True, "download_url": f"/api/relay-downloads/{token}", "download_expires_at": expires,
            "payment_hash": row["payment_hash"]}

def reissue_pass_play(db: sqlite3.Connection, kind: str, value: str) -> dict[str, Any]:
    """Replace a pass play token while the paid window is still open. Does not extend the pass."""
    if kind == "token":
        row = db.execute(
            "SELECT p.* FROM pass_grants g JOIN passes p ON p.id=g.pass_id WHERE g.token_hash=?",
            (hashlib.sha256(value.encode()).hexdigest(),),
        ).fetchone()
        if not row:
            raise SatsfyError("That pass token is not on this node.")
    else:
        row = db.execute("SELECT * FROM passes WHERE payment_hash=?", (value,)).fetchone()
        if not row:
            raise SatsfyError("No pass with that payment hash.")
    if row["status"] != "paid":
        raise SatsfyError("That pass is not marked paid, so no new link is issued.")
    expires_at = int(row["expires_at"] or 0)
    if expires_at < int(time.time()):
        raise SatsfyError("That pass has ended. A new link cannot extend it.")
    token, digest, _expires = fresh_bearer(3600)
    with db:
        db.execute(
            "INSERT INTO pass_grants(token_hash,pass_id,created_at) VALUES(?,?,?)",
            (digest, row["id"], now()),
        )
    return {"reissued": True, "kind": "pass", "token": token, "expires_at": expires_at, "payment_hash": row["payment_hash"]}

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

def authorize_stream(db: sqlite3.Connection, authorization: str) -> tuple[sqlite3.Row, str]:
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token or len(token) > 160:
        raise SatsfyError("Provide the stream token in the Authorization: Bearer header.")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    stream = db.execute("SELECT * FROM streams WHERE access_hash=?", (token_hash,)).fetchone()
    if not stream:
        raise SatsfyError("Unknown stream token.")
    return stream, token

def fee_totals(db: sqlite3.Connection) -> tuple[int, int]:
    hosted = db.execute("SELECT COALESCE(SUM(amount_msat),0) AS amount FROM royalty_credits WHERE destination='this lightning node'").fetchone()["amount"]
    relayed = db.execute(
        "SELECT COALESCE(SUM(n.amount_msat),0) AS amount FROM node_fees n JOIN relay_invoices r ON r.id=n.relay_invoice_id WHERE r.recovery_status!='refunded'"
    ).fetchone()["amount"]
    return int(hosted), int(relayed)

def catalog_document(db: sqlite3.Connection) -> dict[str, Any]:
    """Public catalog note. Names, prices, and SHA-256 only. No file paths and no keys."""
    rows = db.execute(
        "SELECT id,name,price_sats,sha256,maker FROM stems WHERE published=1 ORDER BY id LIMIT 40"
    ).fetchall()
    stems = []
    for row in rows:
        stems.append({
            "id": int(row["id"]),
            "name": str(row["name"])[:80],
            "price_sats": int(row["price_sats"]),
            "sha256": row["sha256"],
            "maker": row["maker"] or "undeclared",
        })
    return {"satsfy": "catalog", "stems": stems}

def remember_directory(db: sqlite3.Connection, event: dict[str, Any]) -> int:
    content = event.get("content")
    pubkey = str(event.get("pubkey") or "")
    if not isinstance(content, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", pubkey):
        return 0
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        return 0
    if not isinstance(body, dict) or body.get("satsfy") != "catalog" or not isinstance(body.get("stems"), list):
        return 0
    saved = 0
    with db:
        for stem in body["stems"][:40]:
            if not isinstance(stem, dict):
                continue
            name = stem.get("name")
            digest = str(stem.get("sha256") or "").lower()
            price = stem.get("price_sats")
            maker = stem.get("maker") if stem.get("maker") in ("human", "ai", "hybrid", "undeclared") else "undeclared"
            if not isinstance(name, str) or not name.strip() or not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            if isinstance(price, bool) or not isinstance(price, int) or price < 0:
                continue
            db.execute(
                "INSERT INTO directory(pubkey,sha256,name,price_sats,maker,seen_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(pubkey,sha256) DO UPDATE SET name=excluded.name, price_sats=excluded.price_sats, "
                "maker=excluded.maker, seen_at=excluded.seen_at",
                (pubkey.lower(), digest, name.strip()[:80], price, maker, now()),
            )
            saved += 1
    return saved

