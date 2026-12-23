"""Core Lightning invoices, keysends, BOLT11 checks, and peer HTTP."""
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

from catalog import *  # noqa: F401,F403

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

def get_remote_invoice(args: argparse.Namespace, local: sqlite3.Row) -> dict[str, Any] | None:
    response = cln_call(args.lightning_cli, args.rpc_file, "listinvoices", [f"label={local['label']}"], args.network)
    matches = response.get("invoices", [])
    if not matches:
        return None
    remote = matches[0]
    if remote.get("payment_hash") != local["payment_hash"]:
        raise SatsfyError("Core Lightning returned an invoice with an unexpected payment hash.")
    return remote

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
    token, digest, expires = fresh_bearer(args.poll_expiry)
    with db:
        db.execute("INSERT INTO relay_downloads(token_hash,relay_invoice_id,expires_at,created_at) VALUES(?,?,?,?)",
                   (digest, current["id"], expires, now()))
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
        cur = db.execute(
            "INSERT INTO relay_invoices(label,payment_hash,bolt11,amount_msat,fee_msat,operator_name,origin_url,origin_stem_id,origin_bolt11,origin_payment_hash,origin_amount_msat,origin_status_url,status,forward_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'unpaid','pending',?)",
            (label, local_hash, local_bolt11, total * 1000, fee * 1000, name, peer["base_url"], stem_id, bolt11, payment_hash, amount_sats * 1000, origin_status, now()),
        )
        db.execute(
            "INSERT INTO relay_splits(relay_invoice_id,origin_msat,fee_msat,created_at) VALUES(?,?,?,?)",
            (cur.lastrowid, amount_sats * 1000, fee * 1000, now()),
        )
    return {"origin": peer["base_url"], "origin_stem_id": stem_id, "stem_price_sats": amount_sats, "operator_fee_sats": fee,
            "amount_sats": total, "bolt11": local_bolt11, "payment_hash": local_hash, "status_url": f"/api/invoices/{local_hash}"}

_LIGHTNING_CACHE: dict[str, Any] = {"at": 0.0, "body": None}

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

