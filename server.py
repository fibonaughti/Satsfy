"""Buyer HTTP server, optional TLS, and the public status page."""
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

_NOSTR_CACHE: dict[str, Any] = {"key": None, "at": 0.0, "body": None}

def command_serve(args: argparse.Namespace, db: sqlite3.Connection) -> None:
    fee = operator_fee_sats(args)
    name = operator_name(args)
    httpd = make_server(args)
    host, port = httpd.server_address[:2]
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: server is bound to a non-loopback interface. Put it behind HTTPS and a firewall before public use.", file=sys.stderr)
    scheme = "https" if str(getattr(args, "tls_cert", "") or "") else "http"
    print(f"Satsfy node listening at {scheme}://{host}:{port}")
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
    print("Paid downloads are bearer links. An expired link can be replaced from that same payment. No second invoice is created.")
    if getattr(args, "guard_operator", False):
        print("Operator routes ask for a bearer token from: satsfy token add --label NAME")
    print("The bind stays on the address you set. 0.0.0.0 is refused. TLS is optional and does not open every interface.")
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

    if args.host in ("0.0.0.0", "::", ""):
        raise SatsfyError("Refusing to listen on every interface. Use 127.0.0.1, localhost, or ::1.")
    if args.port < 0 or args.port > 65535:
        raise SatsfyError("Port must be from 0 to 65535. Use 0 to ask the OS for a free port.")
    tls_cert = str(getattr(args, "tls_cert", "") or "")
    tls_key = str(getattr(args, "tls_key", "") or "")
    if bool(tls_cert) != bool(tls_key):
        raise SatsfyError("TLS needs both --tls-cert and --tls-key.")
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

        def operator_allowed(self) -> bool:
            if not getattr(args, "guard_operator", False):
                return True
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            if scheme.casefold() != "bearer" or not token or len(token) > 200:
                return False
            digest = hashlib.sha256(token.encode()).hexdigest()
            with database(db_path) as db2:
                row = db2.execute("SELECT scope FROM api_tokens WHERE token_hash=?", (digest,)).fetchone()
            return bool(row and row["scope"] == "operator")

        def read_json(self, limit: int) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.reply_json(400, {"error": "Content-Length must be an integer."})
                return None
            if length < 2 or length > limit:
                self.reply_json(413, {"error": "Request body must be under 4096 bytes."})
                return None
            try:
                body = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.reply_json(400, {"error": "Request body must be valid JSON."})
                return None
            if not isinstance(body, dict):
                self.reply_json(400, {"error": "JSON body must be an object."})
                return None
            return body

        def post_reissue(self, kind: str) -> None:
            if self.limited():
                self.reply_json(429, {"error": "Request rate limit reached. Try again later."})
                return
            body = self.read_json(4096)
            if body is None:
                return
            try:
                which, value = reissue_selector(body)
                with database(db_path) as db2:
                    if kind == "stem":
                        payload = reissue_stem_download(db2, args.poll_expiry, which, value)
                    elif kind == "chunk":
                        payload = reissue_chunk_download(db2, args.poll_expiry, which, value)
                    elif kind == "relay":
                        payload = reissue_relay_download(db2, args.poll_expiry, which, value)
                    else:
                        payload = reissue_pass_play(db2, which, value)
                self.reply_json(200, payload)
            except SatsfyError as exc:
                self.reply_json(reissue_http_status(exc), {"error": str(exc)})
            except (OSError, sqlite3.Error) as exc:
                self.reply_error(exc)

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
                    if not self.operator_allowed():
                        self.reply_json(401, {"error": "Operator token required."})
                        return
                    self.reply_json(200, public_status(args))
                    return
                if path == "/api/directory":
                    with database(db_path) as db2:
                        rows = db2.execute(
                            "SELECT pubkey,sha256,name,price_sats,maker,seen_at FROM directory ORDER BY seen_at DESC, name LIMIT 80"
                        ).fetchall()
                    self.reply_json(200, {"notes": [dict(row) for row in rows]})
                    return
                if path == "/api/fees":
                    if not self.operator_allowed():
                        self.reply_json(401, {"error": "Operator token required."})
                        return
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
                            token, digest, expires = fresh_bearer(args.poll_expiry)
                            with db2:
                                db2.execute("INSERT INTO stream_chunk_downloads(token_hash,stream_id,chunk_index,expires_at,created_at) VALUES(?,?,?,?,?)",
                                            (digest, stream['id'], current['chunk_index'], expires, now()))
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
                    if not grant or grant["forward_status"] != "paid":
                        self.reply_json(403, {"error": "Relay download link is invalid or expired."}); return
                    if grant["expires_at"] < int(time.time()):
                        self.reply_json(410, {"error": "Relay download link expired. Ask for a new link for this same payment. No new invoice is created.",
                                              "expired": True, "reissue_url": "/api/relay-downloads/reissue"}); return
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
                            token, digest, expires = fresh_bearer(args.poll_expiry)
                            with db2:
                                db2.execute("INSERT INTO downloads(token_hash,invoice_id,expires_at,created_at) VALUES(?,?,?,?)",
                                            (digest, local['id'], expires, now()))
                            self.reply_json(200, {"status": "paid", "received_msat": received,
                                                  "download_url": f"/download/{token}", "download_expires_at": expires,
                                                  "reissue_url": "/api/downloads/reissue", "payment_hash": local["payment_hash"]})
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
                    if not grant:
                        self.reply_json(403, {"error": "Chunk access link is invalid or expired."}); return
                    if grant['expires_at'] < int(time.time()):
                        self.reply_json(410, {"error": "Chunk link expired. Ask for a new link for this same chunk. No new invoice is created.",
                                              "expired": True, "reissue_url": "/api/stream-chunks/reissue"}); return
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
                    if not grant or grant['status'] != 'paid':
                        self.reply_json(403, {"error": "Download link is invalid or expired. Check your paid invoice status for a fresh link."}); return
                    if grant['expires_at'] < int(time.time()):
                        self.reply_json(410, {"error": "Download link expired. Ask for a new link with this token or the payment hash. No new invoice is created.",
                                              "expired": True, "reissue_url": "/api/downloads/reissue"}); return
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
            if post_path == "/api/downloads/reissue":
                self.post_reissue("stem"); return
            if post_path == "/api/stream-chunks/reissue":
                self.post_reissue("chunk"); return
            if post_path == "/api/relay-downloads/reissue":
                self.post_reissue("relay"); return
            if post_path == "/api/passes/reissue":
                self.post_reissue("pass"); return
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
    if tls_cert:
        cert_path = Path(tls_cert).expanduser()
        key_path = Path(tls_key).expanduser()
        if not cert_path.is_file() or not key_path.is_file():
            httpd.server_close()
            raise SatsfyError("TLS certificate or key file was not found.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            context.load_cert_chain(str(cert_path), str(key_path))
        except ssl.SSLError as exc:
            httpd.server_close()
            raise SatsfyError("Could not load the TLS certificate.") from exc
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    return httpd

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

