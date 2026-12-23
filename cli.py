"""Command line. `python3 satsfy.py` loads this through satsfy.py."""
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
from lightning import *  # noqa: F401,F403
from server import *  # noqa: F401,F403

def command_add(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    path = Path(args.path)
    name = args.name or path.stem.replace("_", " ").replace("-", " ")
    maker, detail = resolve_maker(getattr(args, "maker", None), generator_marks(path))
    stem_id = create_stem(db, path, name, args.price, args.owner, args.splits, license_text=args.license, published=args.publish, maker=maker, maker_detail=detail, genre=normalize_genre(getattr(args, "genre", None)))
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
    print(f"  Genre: {stem['genre'] if 'genre' in stem.keys() and stem['genre'] else 'Other'}")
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

def command_genre(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    genre = normalize_genre(args.genre)
    with db:
        db.execute("UPDATE stems SET genre=? WHERE id=?", (genre, stem["id"]))
    print(f"{stem['name']} is {genre}.")

def command_publish(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    stem = get_stem(db, args.id)
    with db:
        db.execute("UPDATE stems SET published=? WHERE id=?", (int(args.state == "publish"), args.id))
    state = "published to the local marketplace" if args.state == "publish" else "removed from the local marketplace"
    print(f"Stem #{args.id} ({stem['name']}) {state}.")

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
    if args.peer_command == "catalog":
        peer = db.execute("SELECT id,base_url FROM peers WHERE id=?", (args.id,)).fetchone()
        if not peer:
            raise SatsfyError(f"No peer with id {args.id}.")
        catalog = http_json("GET", f"{peer['base_url']}/api/stems")
        stems = catalog.get("stems")
        if not isinstance(stems, list):
            raise SatsfyError("Peer catalog was not a stem list.")
        if not stems:
            print(f"Peer #{peer['id']} has no published stems.")
            return
        print(f"Peer #{peer['id']} {peer['base_url']}")
        for stem in stems:
            if not isinstance(stem, dict):
                continue
            print(f"  #{stem.get('id')}  {stem.get('name', '')}  {stem.get('price_sats', '')} sats  {stem.get('sha256', '')}")
        return
    with db:
        deleted = db.execute("DELETE FROM peers WHERE id=?", (args.id,)).rowcount
    if not deleted:
        raise SatsfyError(f"No peer with id {args.id}.")
    print(f"Removed peer #{args.id}.")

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

def command_token(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    if args.token_command == "add":
        label = args.label.strip()
        if not label or len(label) > 40:
            raise SatsfyError("Token label must be 1–40 characters.")
        token, digest, _expires = fresh_bearer(3600)
        try:
            with db:
                db.execute(
                    "INSERT INTO api_tokens(token_hash,scope,label,created_at) VALUES(?,?,?,?)",
                    (digest, "operator", label, now()),
                )
        except sqlite3.IntegrityError as exc:
            raise SatsfyError(f"An operator token named {label} already exists.") from exc
        print(f"Operator token for {label}. Copy it now. The database stores only its SHA-256.")
        print(token)
        return
    if args.token_command == "list":
        rows = db.execute("SELECT label,scope,created_at FROM api_tokens ORDER BY created_at").fetchall()
        if not rows:
            print("No operator tokens yet.")
            return
        for row in rows:
            print(f"{row['label']}  {row['scope']}  {row['created_at']}")
        return
    with db:
        deleted = db.execute("DELETE FROM api_tokens WHERE label=?", (args.label.strip(),)).rowcount
    if not deleted:
        raise SatsfyError("No operator token with that label.")
    print(f"Revoked operator token {args.label.strip()}.")

def command_nostr_catalog(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    nak = shutil.which(args.nak)
    if not nak:
        raise SatsfyError(f"Cannot find Nostr Army Knife ('{args.nak}'). Install NAK and retry.")
    if not os.environ.get("NOSTR_SECRET_KEY"):
        raise SatsfyError("Set NOSTR_SECRET_KEY in your shell using your NAK-supported signer/key before publishing.")
    if not args.relay:
        raise SatsfyError("Add at least one --relay wss://... destination.")
    content = json.dumps(catalog_document(db), separators=(",", ":"), ensure_ascii=False)
    if len(content) > 32000:
        raise SatsfyError("Catalog note is too long.")
    cmd = [nak, "event", "-k", "1", "-c", content, "--tag", "t=satsfy-catalog"]
    for relay in args.relay:
        if not relay.startswith("wss://") or any(piece in relay for piece in (" ", "\n", "\r")):
            raise SatsfyError(f"Relay must use wss://: {relay}")
        cmd.append(relay)
    try:
        result = subprocess.run(cmd, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SatsfyError(f"NAK could not publish the catalog: {exc}") from exc
    if result.returncode:
        raise SatsfyError(f"NAK publish failed with exit status {result.returncode}.")
    print("Catalog note signed by NAK and submitted to the requested relays. It lists names, prices, and SHA-256. It does not include the files.")

def command_nostr_find(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    nak = shutil.which(args.nak)
    if not nak:
        raise SatsfyError(f"Cannot find Nostr Army Knife ('{args.nak}'). Install NAK and retry.")
    relays = list(args.relay) if args.relay else configured_relays()
    if not relays:
        raise SatsfyError("Add at least one --relay wss://... destination.")
    cmd = [nak, "req", "-k", "1", "--tag", "t=satsfy-catalog", "-l", "40"]
    for relay in relays:
        if not relay.startswith("wss://") or any(piece in relay for piece in (" ", "\n", "\r")):
            raise SatsfyError(f"Relay must use wss://: {relay}")
        cmd.append(relay)
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SatsfyError(f"NAK could not read relays: {exc}") from exc
    if result.returncode:
        raise SatsfyError(f"NAK read failed with exit status {result.returncode}.")
    saved = 0
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            saved += remember_directory(db, event)
    print(f"Saved {saved} catalog row{'s' if saved != 1 else ''} from Nostr.")

def command_directory(_args: argparse.Namespace, db: sqlite3.Connection) -> None:
    rows = db.execute(
        "SELECT pubkey,name,price_sats,sha256,maker FROM directory ORDER BY seen_at DESC, name LIMIT 80"
    ).fetchall()
    if not rows:
        print("No Nostr catalog notes yet. Run: satsfy nostr-find")
        return
    for row in rows:
        print(f"{row['pubkey'][:8]}  {row['name']}  {row['price_sats']} sats  {row['maker']}  {row['sha256']}")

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
    add.add_argument("--genre", default="Other", help="EDM, Rock, Pop, Jazz, or Other")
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
    genre = sub.add_parser("genre", help="Set a song's genre: EDM, Rock, Pop, Jazz, or Other")
    genre.add_argument("id", type=int)
    genre.add_argument("genre")
    genre.set_defaults(func=command_genre)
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
    peer_catalog = peer_commands.add_parser("catalog", help="List another node's published stems")
    peer_catalog.add_argument("id", type=int); peer_catalog.set_defaults(func=command_peer)
    token = sub.add_parser("token", help="Manage operator bearer tokens. The database stores only the SHA-256.")
    token_commands = token.add_subparsers(dest="token_command", required=True)
    token_add = token_commands.add_parser("add", help="Create an operator token and print it once")
    token_add.add_argument("--label", required=True); token_add.set_defaults(func=command_token)
    token_list = token_commands.add_parser("list", help="List operator token labels"); token_list.set_defaults(func=command_token)
    token_revoke = token_commands.add_parser("revoke", help="Forget an operator token by label")
    token_revoke.add_argument("label"); token_revoke.set_defaults(func=command_token)
    directory = sub.add_parser("directory", help="List catalog notes saved from Nostr"); directory.set_defaults(func=command_directory)
    nostr_catalog = sub.add_parser("nostr-catalog", help="Publish this node's catalog as a NAK-signed note")
    nostr_catalog.add_argument("--nak", default="nak")
    nostr_catalog.add_argument("--relay", action="append", default=[], help="Nostr relay URL (wss://); repeat for each relay")
    nostr_catalog.set_defaults(func=command_nostr_catalog)
    nostr_find = sub.add_parser("nostr-find", help="Read satsfy catalog notes from relays and store them locally")
    nostr_find.add_argument("--nak", default="nak")
    nostr_find.add_argument("--relay", action="append", default=[], help="Nostr relay URL (wss://). Defaults to the configured relays.")
    nostr_find.set_defaults(func=command_nostr_find)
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
        target.add_argument("--tls-cert", default="", help="PEM certificate for HTTPS on this bind. Does not change the bind address.")
        target.add_argument("--tls-key", default="", help="PEM private key for --tls-cert. Keep this file off the checkout.")
        target.add_argument("--guard-operator", action="store_true", help="Require an operator token for /api/fees and /api/status. Buyer payments stay open.")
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

