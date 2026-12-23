"""Buyer-flow tests. They use tests/fake_lightning.py and do not need a node."""
from __future__ import annotations

import hashlib
import http.server
import json
import math
import os
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import satsfy  # noqa: E402

FAKE_CLI = Path(__file__).resolve().parent / "fake_lightning.py"


def write_wav(path: Path, seconds: float = 0.4, rate: int = 8000) -> None:
    count = int(seconds * rate)
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = bytearray()
        for index in range(count):
            sample = int(6000 * math.sin(2 * math.pi * 440 * index / rate))
            frames += struct.pack("<h", sample)
        handle.writeframes(frames)


def run(*args: str) -> tuple[int, str]:
    from io import StringIO
    import contextlib

    buffer = StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        code = satsfy.main(list(args))
    return code, buffer.getvalue()


class AmountAndSplitTests(unittest.TestCase):
    def test_parse_msat_accepts_core_lightning_shapes(self) -> None:
        self.assertEqual(satsfy.parse_msat(200000), 200000)
        self.assertEqual(satsfy.parse_msat("200000msat"), 200000)
        self.assertEqual(satsfy.parse_msat("200sat"), 200000)
        with self.assertRaises(satsfy.SatsfyError):
            satsfy.parse_msat("nope")
        with self.assertRaises(satsfy.SatsfyError):
            satsfy.parse_msat(True)
        with self.assertRaises(satsfy.SatsfyError):
            satsfy.parse_msat(-1)

    def test_split_msats_uses_largest_remainder(self) -> None:
        shares = [{"basis_points": 7000}, {"basis_points": 2000}, {"basis_points": 1000}]
        self.assertEqual(satsfy.split_msats(1000, shares), [700, 200, 100])
        uneven = [{"basis_points": 3334}, {"basis_points": 3333}, {"basis_points": 3333}]
        parts = satsfy.split_msats(10, uneven)
        self.assertEqual(sum(parts), 10)
        self.assertEqual(parts[0], 4)

    def test_catalog_rejects_splits_that_do_not_total_100(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "kick.wav"
            write_wav(audio)
            code, _output = run("--db", str(root / "satsfy.sqlite3"), "add", str(audio), "--price", "10", "--splits", "A=60,B=30")
        self.assertEqual(code, 2)


class BuyerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "satsfy.sqlite3"
        self.rpc = self.root / "lightning.json"
        self.audio = self.root / "kick.wav"
        write_wav(self.audio, seconds=1.2)
        code, output = run(
            "--db", str(self.db), "add", str(self.audio), "--name", "Velvet Kick",
            "--price", "200", "--owner", "Fibonaughti", "--splits", "Fibonaughti=70,Producer=30", "--publish",
        )
        self.assertEqual(code, 0, output)
        code, listed = run("--db", str(self.db), "list")
        self.assertEqual(code, 0, listed)
        self.assertIn("public", listed)
        hidden = self.root / "private.wav"
        write_wav(hidden)
        code, _output = run("--db", str(self.db), "add", str(hidden), "--name", "Private Take", "--price", "50", "--owner", "Fibonaughti")
        self.assertEqual(code, 0)
        args = satsfy.build_parser().parse_args([
            "--db", str(self.db),
            "--lightning-cli", str(FAKE_CLI),
            "--rpc-file", str(self.rpc),
            "--network", "regtest",
            "serve", "--port", "0", "--stream-chunk-seconds", "1", "--stream-chunk-price", "10",
        ])
        self.httpd = satsfy.make_server(args)
        self.addCleanup(self.httpd.server_close)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.wait_until_up()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.thread.join(timeout=3)

    def wait_until_up(self) -> None:
        last_error: Exception | None = None
        for _ in range(50):
            try:
                self.request("GET", "/api/stems")
                return
            except Exception as exc:  # server thread may still be binding
                last_error = exc
                time.sleep(0.05)
        self.fail(f"server did not start: {last_error}")

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict, bytes, str]:
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read()
                status = response.status
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            content_type = exc.headers.get("Content-Type", "")
            payload = json.loads(raw.decode()) if "json" in content_type else {}
            return exc.code, payload, raw, content_type
        payload = json.loads(raw.decode()) if "json" in content_type else {}
        return status, payload, raw, content_type

    def mark_paid(self, payment_hash: str, amount: int | str) -> None:
        state = json.loads(self.rpc.read_text(encoding="utf-8"))
        matched = [row for row in state["invoices"] if row["payment_hash"] == payment_hash]
        self.assertEqual(len(matched), 1)
        matched[0]["status"] = "paid"
        matched[0]["amount_received_msat"] = amount
        matched[0]["paid_at"] = int(time.time())
        temporary = self.rpc.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(self.rpc)

    def test_page_and_private_catalog(self) -> None:
        status, _payload, raw, _kind = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Own your sounds", raw)
        self.assertIn(b"You keep the files and the wallet.", raw)
        self.assertIn(b"The sats go to this node's wallet.", raw)
        self.assertIn(b"GET A PASS", raw)
        self.assertIn(b'id="view-switch"', raw)
        self.assertIn(b">Listen<", raw)
        self.assertIn(b"Run this node", raw)
        self.assertIn(b"Sign the file hash.", raw)
        self.assertIn(b"Include AI songs", raw)
        self.assertIn(b"Give this line to your AI.", raw)
        self.assertIn(b"https://raw.githubusercontent.com/fibonaughti/Satsfy/main/INSTALL.txt", raw)
        status, _payload, install, install_type = self.request("GET", "/INSTALL.txt")
        self.assertEqual(status, 200)
        self.assertIn("text/plain", install_type)
        self.assertEqual(install, (Path(satsfy.__file__).resolve().parent / "INSTALL.txt").read_bytes())
        self.assertIn(b"Do not start Bitcoin mainnet", install)
        self.assertIn(b"Do not ask where to put the checkout.", install)
        self.assertIn(b"scan this checkout for faults and suggest upgrades", install)
        self.assertIn(b"not an independent audit", install)
        self.assertIn(b"127.0.0.1", install)
        self.assertIn(b"player-audio", raw)
        self.assertIn(b'id="player-wave"', raw)
        self.assertIn(b"Your library", raw)
        self.assertIn(b"Browse is free.", raw)
        self.assertIn(b"EDM", raw)
        self.assertIn(b"Rock", raw)
        self.assertIn(b"Pop", raw)
        self.assertIn(b"Jazz", raw)
        self.assertIn(b">Other<", raw)
        self.assertIn(b"Include AI songs", raw)
        self.assertNotIn(b"All makers", raw)
        self.assertNotIn(b"GET STEM", raw)
        self.assertNotIn(b'data-filter="Drums"', raw)
        self.assertEqual(raw.count(b'class="tab-link'), 4)
        status, _payload, script, script_type = self.request("GET", "/frontend.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", script_type)
        self.assertIn(b"function invoiceQrMarkup", script)
        self.assertIn(b"Scan with a Lightning wallet.", script)
        self.assertIn(b'lightning:"+String(bolt11)', script)
        status, _payload, css, css_type = self.request("GET", "/styles.css")
        self.assertEqual(status, 200)
        self.assertIn("css", css_type)
        self.assertIn(b".invoice-qr", css)
        status, node, _raw, _kind = self.request("GET", "/api/node")
        self.assertEqual(status, 200)
        self.assertEqual(node["subscription"], {"offered": False, "price_sats": 0, "days": 0})
        status, missing_pass, _raw, _kind = self.request("POST", "/api/subscribe", b"")
        self.assertEqual(status, 404, missing_pass)
        status, catalog, _raw, _kind = self.request("GET", "/api/stems")
        self.assertEqual(status, 200)
        self.assertEqual([row["name"] for row in catalog["stems"]], ["Velvet Kick"])
        self.assertEqual(catalog["stems"][0]["genre"], "Other")
        code, output = run("--db", str(self.db), "genre", "1", "edm")
        self.assertEqual(code, 0, output)
        status, catalog, _raw, _kind = self.request("GET", "/api/stems")
        self.assertEqual(catalog["stems"][0]["genre"], "EDM")
        code, rejected = run("--db", str(self.db), "genre", "1", "Drums")
        self.assertNotEqual(code, 0, rejected)
        status, missing, _raw, _kind = self.request("POST", "/api/stems/2/invoice", b"")
        self.assertEqual(status, 404)
        self.assertIn("error", missing)

    def test_paid_download_and_hash_check(self) -> None:
        status, invoice, _raw, _kind = self.request("POST", "/api/stems/1/invoice", b"")
        self.assertEqual(status, 201, invoice)
        self.assertTrue(invoice["bolt11"].startswith("lnbcrt"))
        self.assertEqual(satsfy.bolt11_amount_msat(invoice["bolt11"]), 200_000)
        status, waiting, _raw, _kind = self.request("GET", invoice["status_url"])
        self.assertEqual(waiting["status"], "unpaid")
        self.mark_paid(invoice["payment_hash"], "200000msat")
        status, paid, _raw, _kind = self.request("GET", invoice["status_url"])
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["received_msat"], 200000)
        status, _payload, downloaded, _kind = self.request("GET", paid["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(downloaded, self.audio.read_bytes())
        self.audio.write_bytes(self.audio.read_bytes() + b"changed")
        status, changed, _raw, _kind = self.request("GET", paid["download_url"])
        self.assertEqual(status, 409)
        self.assertIn("changed", changed["error"])
        code, credits = run("--db", str(self.db), "credits")
        self.assertEqual(code, 0, credits)
        self.assertIn("Fibonaughti", credits)
        self.assertIn("140 sats", credits)
        self.assertIn("Producer", credits)
        self.assertIn("60 sats", credits)

    def test_buyer_recovers_an_expired_download_without_paying_again(self) -> None:
        status, invoice, _raw, _kind = self.request("POST", "/api/stems/1/invoice", b"")
        self.assertEqual(status, 201, invoice)
        self.mark_paid(invoice["payment_hash"], "200000msat")
        status, paid, _raw, _kind = self.request("GET", invoice["status_url"])
        self.assertEqual(paid["status"], "paid")
        token = paid["download_url"].rsplit("/", 1)[-1]
        status, _payload, downloaded, _kind = self.request("GET", paid["download_url"])
        self.assertEqual(downloaded, self.audio.read_bytes())
        with sqlite3.connect(self.db) as db:
            db.execute(
                "UPDATE downloads SET expires_at=1 WHERE token_hash=?",
                (hashlib.sha256(token.encode()).hexdigest(),),
            )
        status, expired, _raw, _kind = self.request("GET", paid["download_url"])
        self.assertEqual(status, 410, expired)
        self.assertTrue(expired.get("expired"))
        self.assertEqual(expired.get("reissue_url"), "/api/downloads/reissue")
        before = len(json.loads(self.rpc.read_text(encoding="utf-8"))["invoices"])
        for body in ({"token": token}, {"payment_hash": invoice["payment_hash"]}, {"payment_hash": invoice["payment_hash"]}):
            status, renewed, _raw, _kind = self.request(
                "POST", "/api/downloads/reissue",
                json.dumps(body).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(status, 200, renewed)
            self.assertTrue(renewed.get("reissued"))
            self.assertEqual(len(json.loads(self.rpc.read_text(encoding="utf-8"))["invoices"]), before)
            status, _payload, again, _kind = self.request("GET", renewed["download_url"])
            self.assertEqual(status, 200)
            self.assertEqual(again, self.audio.read_bytes())
            self.assertNotIn(renewed["download_url"].rsplit("/", 1)[-1], self.db.read_text(encoding="utf-8", errors="ignore"))
        status, missing, _raw, _kind = self.request(
            "POST", "/api/downloads/reissue",
            json.dumps({"token": "a" * 32}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 404, missing)
        status, unpaid, _raw, _kind = self.request("POST", "/api/stems/1/invoice", b"")
        self.assertEqual(status, 201, unpaid)
        status, refused, _raw, _kind = self.request(
            "POST", "/api/downloads/reissue",
            json.dumps({"payment_hash": unpaid["payment_hash"]}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 409, refused)

    def test_paid_preview_chunk_then_finish(self) -> None:
        status, started, _raw, _kind = self.request("POST", "/api/stems/1/stream", b"")
        self.assertEqual(status, 201, started)
        self.assertGreaterEqual(started["chunk_count"], 2)
        self.assertEqual(started["chunk_price_sats"], 10)
        self.mark_paid(started["payment_hash"], 10000)
        status, ready, _raw, _kind = self.request("GET", "/api/streams/status", headers={"Authorization": f"Bearer {started['stream_token']}"})
        self.assertEqual(ready["status"], "paid", ready)
        status, _payload, audio, kind = self.request("GET", ready["chunk_url"])
        self.assertEqual(status, 200)
        self.assertIn("audio/mpeg", kind)
        self.assertGreater(len(audio), 100)
        chunk_token = ready["chunk_url"].rsplit("/", 1)[-1]
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE stream_chunk_downloads SET expires_at=1")
        status, expired, _raw, _kind = self.request("GET", ready["chunk_url"])
        self.assertEqual(status, 410, expired)
        invoices_before = len(json.loads(self.rpc.read_text(encoding="utf-8"))["invoices"])
        status, renewed, _raw, _kind = self.request(
            "POST", "/api/stream-chunks/reissue",
            json.dumps({"token": chunk_token}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, renewed)
        self.assertNotEqual(renewed["chunk_url"], ready["chunk_url"])
        self.assertEqual(len(json.loads(self.rpc.read_text(encoding="utf-8"))["invoices"]), invoices_before)
        status, _payload, replaced, kind = self.request("GET", renewed["chunk_url"])
        self.assertEqual(status, 200)
        self.assertIn("audio/mpeg", kind)
        self.assertGreater(len(replaced), 100)
        status, nxt, _raw, _kind = self.request("POST", "/api/streams/next", headers={"Authorization": f"Bearer {started['stream_token']}"})
        self.assertEqual(status, 201, nxt)
        self.assertEqual(nxt["chunk_index"], 1)
        self.assertEqual(nxt["chunk_price_sats"], 10)
        self.assertIn("bolt11", nxt)

    def test_session_request_requires_token(self) -> None:
        code, output = run("--db", str(self.db), "session", "start", "Friday beat session")
        self.assertEqual(code, 0, output)
        token = output.split("Listener request token (share privately over HTTPS): ", 1)[1].splitlines()[0]
        status, denied, _raw, _kind = self.request(
            "POST", "/api/sessions/1/requests",
            json.dumps({"requester": "Listener42", "request": "Brighter hats"}).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer nope"},
        )
        self.assertEqual(status, 403, denied)
        status, queued, _raw, _kind = self.request(
            "POST", "/api/sessions/1/requests",
            json.dumps({"requester": "Listener42", "request": "Brighter hats"}).encode(),
            {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        self.assertEqual(status, 201, queued)
        code, listed = run("--db", str(self.db), "session", "list", "--active")
        self.assertEqual(code, 0, listed)
        self.assertIn("Brighter hats", listed)


class CryptoPolicyTests(unittest.TestCase):
    def test_product_code_stays_on_sha256(self) -> None:
        root = Path(__file__).resolve().parents[1]
        banned = (
            "hashlib.md5", "hashlib.sha1", "hashlib.sha512", "hashlib.sha3", "hashlib.blake",
            "ed25519", "curve25519", "nacl", "secp256r1", "ripemd",
        )
        product = ("satsfy.py", "catalog.py", "lightning.py", "server.py", "cli.py", "frontend.js", "index.html")
        for name in product:
            text = (root / name).read_text(encoding="utf-8").lower()
            for word in banned:
                self.assertNotIn(word, text, f"{name} mentions {word}")
        combined = "\n".join((root / name).read_text(encoding="utf-8") for name in product if name.endswith(".py"))
        self.assertIn("hashlib.sha256", combined)
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("SHA-256", readme)
        self.assertIn("secp256k1", readme)


class NostrStatusTests(unittest.TestCase):
    def test_status_uses_nak_and_hides_the_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nak = root / "nak"
            nak.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = key ] && [ \"$2\" = public ]; then\n"
                "  while read -r line; do :; done\n"
                "  printf '%s\\n' 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = req ]; then\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            nak.chmod(0o755)
            secret = "nsec1unit-test-secret-not-a-real-key"
            saved = {name: os.environ.get(name) for name in ("PATH", "NOSTR_SECRET_KEY", "SATSFY_NOSTR_RELAYS")}
            os.environ["PATH"] = str(root)
            os.environ["NOSTR_SECRET_KEY"] = secret
            os.environ["SATSFY_NOSTR_RELAYS"] = "wss://relay.example,http://drop-me.example"
            satsfy._NOSTR_CACHE.update(key=None, at=0.0, body=None)
            db, rpc = root / "nostr.sqlite3", root / "rpc.json"
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "--network", "regtest", "node", "--port", "0",
            ])
            httpd = satsfy.make_server(args)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{httpd.server_address[1]}"
                with urllib.request.urlopen(base + "/api/nostr", timeout=10) as response:
                    body = json.loads(response.read().decode())
                encoded = json.dumps(body)
                self.assertNotIn(secret, encoded)
                self.assertNotIn("nsec", encoded)
                self.assertTrue(body["connected"], body)
                self.assertTrue(body["nak"])
                self.assertTrue(body["signer"])
                self.assertEqual(body["pubkey"], "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef")
                self.assertEqual(body["relays"], [{"url": "wss://relay.example", "reachable": True}])
                os.environ.pop("NOSTR_SECRET_KEY")
                os.environ["PATH"] = "/usr/bin"
                satsfy._NOSTR_CACHE.update(key=None, at=0.0, body=None)
                with urllib.request.urlopen(base + "/api/nostr", timeout=10) as response:
                    quiet = json.loads(response.read().decode())
                self.assertFalse(quiet["connected"])
                self.assertFalse(quiet["nak"])
                self.assertFalse(quiet["signer"])
                self.assertIsNone(quiet["pubkey"])
                self.assertNotIn(secret, json.dumps(quiet))
            finally:
                httpd.shutdown()
                thread.join(timeout=3)
                httpd.server_close()
                for name, value in saved.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
                satsfy._NOSTR_CACHE.update(key=None, at=0.0, body=None)


class PublicStatusTests(unittest.TestCase):
    def test_status_hash_matches_the_file_and_hides_the_secret(self) -> None:
        document = (Path(satsfy.__file__).resolve().parent / "STATUS.txt").read_bytes()
        digest = hashlib.sha256(document).hexdigest()
        secret = os.environ.get("NOSTR_SECRET_KEY")
        satsfy._LIGHTNING_CACHE.update(at=0.0, body=None)
        satsfy._NOSTR_CACHE.update(key=None, at=0.0, body=None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, rpc = root / "status.sqlite3", root / "rpc.json"
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "--network", "regtest", "--operator-fee", "10", "--operator-name", "Ada Node",
                "node", "--port", "0",
            ])
            httpd = satsfy.make_server(args)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{httpd.server_address[1]}"
                with urllib.request.urlopen(base + "/api/status", timeout=10) as response:
                    body = json.loads(response.read().decode())
                encoded = json.dumps(body)
                if secret:
                    self.assertNotIn(secret, encoded)
                self.assertNotIn("nsec", encoded)
                self.assertEqual(body["audit"]["sha256"], digest)
                self.assertFalse(body["audit"]["signed"])
                self.assertEqual(body["audit"]["file"], "/STATUS.txt")
                self.assertTrue(body["node"]["running"])
                self.assertEqual(body["node"]["name"], "Ada Node")
                self.assertEqual(body["node"]["fee_sats"], 10)
                self.assertEqual(body["node"]["network"], "regtest")
                self.assertFalse(body["lightning"]["reachable"])
                self.assertFalse(body["nostr"]["checked"])
                self.assertGreaterEqual(len(body["security_updates"]), 4)
                self.assertGreaterEqual(len(body["app_upgrades"]), 5)
                text = document.decode("utf-8")
                for item in body["security_updates"]:
                    self.assertIn(item["id"], text)
                for item in body["app_upgrades"]:
                    self.assertIn(item["version"], text)
                summaries = " ".join(item["summary"] for item in body["app_upgrades"])
                self.assertIn("Phone layout", summaries)
                with urllib.request.urlopen(base + "/STATUS.txt", timeout=10) as response:
                    served = response.read()
                self.assertEqual(served, document)
                self.assertEqual(hashlib.sha256(served).hexdigest(), digest)
            finally:
                httpd.shutdown()
                thread.join(timeout=3)
                httpd.server_close()
                satsfy._LIGHTNING_CACHE.update(at=0.0, body=None)
                satsfy._NOSTR_CACHE.update(key=None, at=0.0, body=None)


class MakerTests(unittest.TestCase):
    def test_a_generator_name_is_ai_and_silence_stays_unstated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = root / "plain.wav"
            write_wav(plain)
            self.assertEqual(satsfy.generator_marks(plain), [])
            marked = root / "marked.wav"
            write_wav(marked)
            marked.write_bytes(marked.read_bytes() + b"\nSuno AI\n")
            self.assertEqual(satsfy.generator_marks(marked), ["Suno"])
            ordinary = root / "ordinary.wav"
            write_wav(ordinary)
            ordinary.write_bytes(ordinary.read_bytes() + b" audio data ")
            self.assertEqual(satsfy.generator_marks(ordinary), [])
        self.assertEqual(satsfy.resolve_maker(None, ["Suno"]), ("ai", "File text names Suno."))
        human, note = satsfy.resolve_maker("human", ["Suno"])
        self.assertEqual(human, "human")
        self.assertIn("Artist says a person made this stem.", note)
        self.assertIn("Suno", note)
        self.assertEqual(satsfy.resolve_maker(None, []), ("undeclared", ""))
        db_dir = tempfile.TemporaryDirectory()
        self.addCleanup(db_dir.cleanup)
        db_path = Path(db_dir.name) / "maker.sqlite3"
        audio = Path(db_dir.name) / "marked.wav"
        write_wav(audio)
        audio.write_bytes(audio.read_bytes() + b"\nCreated with Suno\n")
        code, output = run("--db", str(db_path), "add", str(audio), "--name", "Marked tone", "--price", "25", "--publish")
        self.assertEqual(code, 0, output)
        self.assertIn("Maker: ai.", output)
        with satsfy.database(db_path) as db:
            row = db.execute("SELECT maker,maker_detail FROM stems WHERE name='Marked tone'").fetchone()
        self.assertEqual(row["maker"], "ai")
        self.assertIn("Suno", row["maker_detail"])


class Bolt11Tests(unittest.TestCase):
    def test_known_amounts(self) -> None:
        self.assertEqual(satsfy.bolt11_amount_msat("lnbc10n1pexample"), 1_000)
        self.assertEqual(satsfy.bolt11_amount_msat("lnbc1u1pexample"), 100_000)
        self.assertEqual(satsfy.bolt11_amount_msat("lnbcrt2000n1" + "ab" * 32), 200_000)
        self.assertEqual(satsfy.bolt11_amount_msat("lnbc2500u1pexample"), 250_000_000)
        with self.assertRaises(satsfy.SatsfyError):
            satsfy.bolt11_amount_msat("lnbc1qexample")


class NodeFeeTests(unittest.TestCase):
    def request(self, base: str, method: str, path: str, body: bytes | None = None) -> tuple[int, dict, bytes]:
        req = urllib.request.Request(base + path, data=body, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read()
                status = response.status
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            payload = json.loads(raw.decode()) if "json" in exc.headers.get("Content-Type", "") else {}
            return exc.code, payload, raw
        payload = json.loads(raw.decode()) if "json" in content_type else {}
        return status, payload, raw

    def start(self, db: Path, rpc: Path, fee: int, pay_collaborators: bool = False):
        argv = [
            "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
            "--network", "regtest", "--operator-fee", str(fee), "--operator-name", "Relay" if fee else "Host",
        ]
        if pay_collaborators:
            argv.append("--pay-collaborators")
        argv += ["node", "--port", "0"]
        args = satsfy.build_parser().parse_args(argv)
        httpd = satsfy.make_server(args)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return httpd, thread, f"http://127.0.0.1:{httpd.server_address[1]}"

    def stop(self, httpd, thread: threading.Thread) -> None:
        httpd.shutdown()
        thread.join(timeout=3)
        httpd.server_close()

    def test_operator_fee_stays_in_the_host_wallet_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "kick.wav"
            write_wav(audio)
            db, rpc = root / "host.sqlite3", root / "host.json"
            code, output = run("--db", str(db), "--operator-fee", "5", "--operator-name", "Host", "add", str(audio), "--price", "200", "--owner", "Fibonaughti", "--splits", "Fibonaughti=70,Producer=30", "--publish")
            self.assertEqual(code, 0, output)
            httpd, thread, base = self.start(db, rpc, 5)
            try:
                status, invoice, _raw = self.request(base, "POST", "/api/stems/1/invoice", b"")
                self.assertEqual(status, 201, invoice)
                self.assertEqual(invoice["amount_sats"], 205)
                self.assertEqual(satsfy.bolt11_amount_msat(invoice["bolt11"]), 205_000)
                state = json.loads(rpc.read_text(encoding="utf-8"))
                state["invoices"][0]["status"] = "paid"
                state["invoices"][0]["amount_received_msat"] = 205_000
                state["invoices"][0]["paid_at"] = int(time.time())
                rpc.write_text(json.dumps(state), encoding="utf-8")
                status, paid, _raw = self.request(base, "GET", invoice["status_url"])
                self.assertEqual(paid["status"], "paid", paid)
                code, credits = run("--db", str(db), "credits")
                self.assertEqual(code, 0, credits)
                self.assertIn("140 sats", credits)
                self.assertIn("60 sats", credits)
                code, fees = run("--db", str(db), "fees")
                self.assertEqual(code, 0, fees)
                self.assertIn("Hosting fees: 5 sats", fees)
                status, fee_body, _raw = self.request(base, "GET", "/api/fees")
                self.assertEqual(status, 200, fee_body)
                self.assertEqual(fee_body["hosting_msat"], 5_000)
                self.assertNotIn("keysend", rpc.read_text(encoding="utf-8"))
            finally:
                self.stop(httpd, thread)

    def test_relay_keeps_a_fee_and_pays_the_origin_invoice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "kick.wav"
            write_wav(audio)
            origin_db, origin_rpc = root / "origin.sqlite3", root / "origin.json"
            relay_db, relay_rpc = root / "relay.sqlite3", root / "relay.json"
            code, output = run("--db", str(origin_db), "add", str(audio), "--name", "Velvet Kick", "--price", "200", "--owner", "Fibonaughti", "--splits", "Fibonaughti=70,Producer=30", "--publish")
            self.assertEqual(code, 0, output)
            origin_httpd, origin_thread, origin_base = self.start(origin_db, origin_rpc, 0)
            relay_httpd, relay_thread, relay_base = self.start(relay_db, relay_rpc, 7)
            for base in (origin_base, relay_base):
                ready = False
                for _ in range(50):
                    try:
                        self.request(base, "GET", "/api/node")
                        ready = True
                        break
                    except (urllib.error.URLError, TimeoutError):
                        time.sleep(0.05)
                self.assertTrue(ready, f"{base} did not start")
            try:
                code, output = run("--db", str(relay_db), "peer", "add", origin_base)
                self.assertEqual(code, 0, output)
                code, catalog = run("--db", str(relay_db), "peer", "catalog", "1")
                self.assertEqual(code, 0, catalog)
                self.assertIn("Velvet Kick", catalog)
                self.assertIn("200 sats", catalog)
                status, network, _raw = self.request(relay_base, "GET", "/api/network")
                self.assertEqual(status, 200, network)
                self.assertEqual(network["peers"][0]["stems"][0]["name"], "Velvet Kick")
                status, invoice, _raw = self.request(relay_base, "POST", "/api/network/peers/1/stems/1/invoice", b"{}")
                self.assertEqual(status, 201, invoice)
                self.assertEqual(invoice["amount_sats"], 207)
                self.assertEqual(invoice["operator_fee_sats"], 7)
                with sqlite3.connect(relay_db) as conn:
                    split = conn.execute("SELECT origin_msat, fee_msat FROM relay_splits").fetchone()
                self.assertEqual(tuple(split), (200_000, 7_000))
                state = json.loads(relay_rpc.read_text(encoding="utf-8"))
                relay_invoice = next(row for row in state["invoices"] if row["payment_hash"] == invoice["payment_hash"])
                relay_invoice["status"] = "paid"
                relay_invoice["amount_received_msat"] = 207_000
                relay_invoice["paid_at"] = int(time.time())
                relay_rpc.write_text(json.dumps(state), encoding="utf-8")
                status, paid, _raw = self.request(relay_base, "GET", invoice["status_url"])
                self.assertEqual(paid.get("status"), "paid", paid)
                self.assertEqual(paid.get("forward_status"), "paid", paid)
                status, _payload, downloaded = self.request(relay_base, "GET", paid["download_url"])
                self.assertEqual(status, 200)
                self.assertEqual(downloaded, audio.read_bytes())
                relay_token = paid["download_url"].rsplit("/", 1)[-1]
                with sqlite3.connect(relay_db) as conn:
                    conn.execute("UPDATE relay_downloads SET expires_at=1")
                status, expired, _raw = self.request(relay_base, "GET", paid["download_url"])
                self.assertEqual(status, 410, expired)
                pays_before = len(json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"])
                status, renewed, _raw = self.request(
                    relay_base, "POST", "/api/relay-downloads/reissue", json.dumps({"token": relay_token}).encode(),
                )
                self.assertEqual(status, 200, renewed)
                self.assertEqual(len(json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"]), pays_before)
                status, _payload, replaced = self.request(relay_base, "GET", renewed["download_url"])
                self.assertEqual(replaced, audio.read_bytes())
                code, fees = run("--db", str(relay_db), "fees")
                self.assertIn("Relay fees:   7 sats", fees)
                code, credits = run("--db", str(origin_db), "credits")
                self.assertIn("140 sats", credits)
                self.assertIn("60 sats", credits)
                pays = json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"]
                self.assertEqual(len(pays), 1)
                self.assertEqual(pays[0]["amount_msat"], 200_000)
                status, again, _raw = self.request(relay_base, "GET", invoice["status_url"])
                self.assertEqual(again.get("forward_status"), "paid", again)
                self.assertEqual(len(json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"]), 1)
            finally:
                self.stop(relay_httpd, relay_thread)
                self.stop(origin_httpd, origin_thread)

    def _relay_pair(self, root: Path, fee: int = 7):
        audio = root / "kick.wav"
        write_wav(audio)
        origin_db, origin_rpc = root / "origin.sqlite3", root / "origin.json"
        relay_db, relay_rpc = root / "relay.sqlite3", root / "relay.json"
        code, output = run("--db", str(origin_db), "add", str(audio), "--name", "Velvet Kick", "--price", "200", "--owner", "Fibonaughti", "--splits", "Fibonaughti=70,Producer=30", "--publish")
        self.assertEqual(code, 0, output)
        origin = self.start(origin_db, origin_rpc, 0)
        relay = self.start(relay_db, relay_rpc, fee)
        for base in (origin[2], relay[2]):
            ready = False
            for _ in range(50):
                try:
                    self.request(base, "GET", "/api/node")
                    ready = True
                    break
                except (urllib.error.URLError, TimeoutError):
                    time.sleep(0.05)
            self.assertTrue(ready, f"{base} did not start")
        code, output = run("--db", str(relay_db), "peer", "add", origin[2])
        self.assertEqual(code, 0, output)
        return audio, origin, relay

    def _mark_relay_paid(self, relay_rpc: Path, payment_hash: str, amount_msat: int) -> None:
        state = json.loads(relay_rpc.read_text(encoding="utf-8"))
        invoice = next(row for row in state["invoices"] if row["payment_hash"] == payment_hash)
        invoice["status"] = "paid"
        invoice["amount_received_msat"] = amount_msat
        invoice["paid_at"] = int(time.time())
        relay_rpc.write_text(json.dumps(state), encoding="utf-8")

    def test_failed_forward_is_held_then_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _audio, origin, relay = self._relay_pair(root)
            origin_rpc, relay_rpc, relay_base = root / "origin.json", root / "relay.json", relay[2]
            try:
                status, invoice, _raw = self.request(relay_base, "POST", "/api/network/peers/1/stems/1/invoice", b"{}")
                self.assertEqual(status, 201, invoice)
                self._mark_relay_paid(relay_rpc, invoice["payment_hash"], 207_000)
                origin_state = json.loads(origin_rpc.read_text(encoding="utf-8"))
                origin_state["invoices"][0]["fail_pay"] = True
                origin_rpc.write_text(json.dumps(origin_state), encoding="utf-8")
                status, held, _raw = self.request(relay_base, "GET", invoice["status_url"])
                self.assertEqual(status, 200, held)
                self.assertEqual(held.get("recovery"), "held", held)
                self.assertEqual(held.get("forward_status"), "failed")
                self.assertIn("refund_url", held)
                pays = json.loads(relay_rpc.read_text(encoding="utf-8")).get("pays", [])
                self.assertEqual([row for row in pays if row["status"] == "complete"], [])
                origin_state = json.loads(origin_rpc.read_text(encoding="utf-8"))
                origin_state["invoices"][0]["fail_pay"] = False
                origin_rpc.write_text(json.dumps(origin_state), encoding="utf-8")
                status, paid, _raw = self.request(relay_base, "GET", invoice["status_url"])
                self.assertEqual(paid.get("forward_status"), "paid", paid)
                self.assertIn("download_url", paid)
                pays = json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"]
                self.assertEqual(len([row for row in pays if row["status"] == "complete"]), 1)
                self.assertEqual(pays[-1]["amount_msat"], 200_000)
            finally:
                self.stop(relay[0], relay[1])
                self.stop(origin[0], origin[1])

    def test_refund_pays_the_buyer_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _audio, origin, relay = self._relay_pair(root)
            relay_rpc, relay_base = root / "relay.json", relay[2]
            origin_rpc = root / "origin.json"
            try:
                status, invoice, _raw = self.request(relay_base, "POST", "/api/network/peers/1/stems/1/invoice", b"{}")
                self.assertEqual(status, 201, invoice)
                self._mark_relay_paid(relay_rpc, invoice["payment_hash"], 207_000)
                origin_state = json.loads(origin_rpc.read_text(encoding="utf-8"))
                origin_state["invoices"][0]["fail_pay"] = True
                origin_rpc.write_text(json.dumps(origin_state), encoding="utf-8")
                status, held, _raw = self.request(relay_base, "GET", invoice["status_url"])
                self.assertEqual(held.get("recovery"), "held", held)
                refund_hash = "cd" * 32
                refund_bolt = f"lnbcrt2070n1{refund_hash}"
                state = json.loads(relay_rpc.read_text(encoding="utf-8"))
                state["invoices"].append({
                    "label": "buyer-refund", "bolt11": refund_bolt, "payment_hash": refund_hash,
                    "status": "unpaid", "amount_msat": 207_000, "amount_received_msat": 0, "paid_at": 0,
                })
                relay_rpc.write_text(json.dumps(state), encoding="utf-8")
                status, refunded, _raw = self.request(relay_base, "POST", held["refund_url"], json.dumps({"bolt11": refund_bolt}).encode())
                self.assertEqual(status, 200, refunded)
                self.assertEqual(refunded.get("recovery"), "refunded")
                origin_state = json.loads(origin_rpc.read_text(encoding="utf-8"))
                self.assertEqual(origin_state["invoices"][0]["status"], "unpaid")
                status, again, _raw = self.request(relay_base, "POST", held["refund_url"], json.dumps({"bolt11": refund_bolt}).encode())
                self.assertEqual(status, 503, again)
                self.assertIn("already refunded", again.get("error", ""))
                pays = [row for row in json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"] if row["status"] == "complete"]
                self.assertEqual(len(pays), 1)
                self.assertEqual(pays[0]["amount_msat"], 207_000)
                code, fees = run("--db", str(root / "relay.sqlite3"), "fees")
                self.assertIn("Relay fees:   0 sats", fees)
            finally:
                self.stop(relay[0], relay[1])
                self.stop(origin[0], origin[1])

    def test_interrupted_forward_does_not_pay_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _audio, origin, relay = self._relay_pair(root)
            relay_rpc, relay_base = root / "relay.json", relay[2]
            origin_rpc = root / "origin.json"
            try:
                status, invoice, _raw = self.request(relay_base, "POST", "/api/network/peers/1/stems/1/invoice", b"{}")
                self.assertEqual(status, 201, invoice)
                order_id = sqlite3.connect(root / "relay.sqlite3").execute("SELECT id FROM relay_invoices").fetchone()[0]
                self._mark_relay_paid(relay_rpc, invoice["payment_hash"], 207_000)
                state = json.loads(relay_rpc.read_text(encoding="utf-8"))
                state["pays"] = [{"label": f"satsfy_fwd_{order_id}", "bolt11": "already", "status": "complete", "amount_msat": 200_000}]
                relay_rpc.write_text(json.dumps(state), encoding="utf-8")
                origin_state = json.loads(origin_rpc.read_text(encoding="utf-8"))
                origin_state["invoices"][0]["status"] = "paid"
                origin_state["invoices"][0]["amount_received_msat"] = 200_000
                origin_state["invoices"][0]["paid_at"] = int(time.time())
                origin_rpc.write_text(json.dumps(origin_state), encoding="utf-8")
                status, paid, _raw = self.request(relay_base, "GET", invoice["status_url"])
                self.assertEqual(paid.get("forward_status"), "paid", paid)
                pays = json.loads(relay_rpc.read_text(encoding="utf-8"))["pays"]
                self.assertEqual(len(pays), 1)
                self.assertEqual(len([row for row in pays if row["status"] == "complete"]), 1)
            finally:
                self.stop(relay[0], relay[1])
                self.stop(origin[0], origin[1])

    def test_pay_collaborators_keysends_a_pubkey_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "kick.wav"
            write_wav(audio)
            pubkey = "03" + ("ab" * 32)
            db, rpc = root / "host.sqlite3", root / "host.json"
            code, output = run("--db", str(db), "add", str(audio), "--price", "200", "--owner", "Fibonaughti", "--splits", f"Fibonaughti=100@{pubkey}", "--publish")
            self.assertEqual(code, 0, output)
            httpd, thread, base = self.start(db, rpc, 0, pay_collaborators=True)
            try:
                status, invoice, _raw = self.request(base, "POST", "/api/stems/1/invoice", b"")
                self.assertEqual(status, 201, invoice)
                state = json.loads(rpc.read_text(encoding="utf-8"))
                state["invoices"][0]["status"] = "paid"
                state["invoices"][0]["amount_received_msat"] = 200_000
                state["invoices"][0]["paid_at"] = int(time.time())
                rpc.write_text(json.dumps(state), encoding="utf-8")
                status, paid, _raw = self.request(base, "GET", invoice["status_url"])
                self.assertEqual(paid["status"], "paid", paid)
                pays = [row for row in json.loads(rpc.read_text(encoding="utf-8"))["pays"] if row.get("kind") == "keysend" and row["status"] == "complete"]
                self.assertEqual(len(pays), 1)
                self.assertEqual(pays[0]["destination"], pubkey)
                self.assertEqual(pays[0]["amount_msat"], 200_000)
                status, _again, _raw = self.request(base, "GET", invoice["status_url"])
                pays = [row for row in json.loads(rpc.read_text(encoding="utf-8"))["pays"] if row.get("kind") == "keysend" and row["status"] == "complete"]
                self.assertEqual(len(pays), 1)
            finally:
                self.stop(httpd, thread)


class PeerHardeningTests(unittest.TestCase):
    def test_remote_peers_require_https(self) -> None:
        self.assertEqual(satsfy.peer_base("https://example.com/node/"), "https://example.com/node")
        self.assertEqual(satsfy.peer_base("http://127.0.0.1:9"), "http://127.0.0.1:9")
        self.assertEqual(satsfy.peer_base("http://[::1]:9/"), "http://[::1]:9")
        with self.assertRaises(satsfy.SatsfyError):
            satsfy.peer_base("http://example.com")
        with tempfile.TemporaryDirectory() as tmp:
            code, output = run("--db", str(Path(tmp) / "satsfy.sqlite3"), "peer", "add", "http://example.com")
        self.assertEqual(code, 2, output)
        self.assertIn("HTTPS", output)

    def test_peer_json_rejects_redirects_and_large_bodies(self) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.startswith("/big"):
                    body = b'{"pad":"' + (b"a" * (satsfy.MAX_PEER_JSON + 8)) + b'"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/nope")
                self.end_headers()

            def log_message(self, fmt: str, *args: object) -> None:
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with self.assertRaises(satsfy.SatsfyError) as redirected:
                satsfy.http_json("GET", base + "/")
            self.assertIn("redirect", str(redirected.exception).lower())
            with self.assertRaises(satsfy.SatsfyError) as oversized:
                satsfy.http_json("GET", base + "/big")
            self.assertIn("1 MiB", str(oversized.exception))
        finally:
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()


class ReceiptAndInscriptionTests(unittest.TestCase):
    def test_bech32_and_description_hash_roundtrip(self) -> None:
        data = [0, 14, 20, 15, 7, 13, 26, 0, 25, 18, 6, 11, 13, 8, 21, 4, 20, 3, 17, 2, 29, 3, 12, 29, 3, 4, 15, 24, 20, 6, 14, 30, 22]
        encoded = satsfy.bech32_encode("bc", data)
        self.assertEqual(encoded, "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4")
        hrp, decoded = satsfy.bech32_decode(encoded)
        self.assertEqual((hrp, decoded), ("bc", data))
        description = json.dumps({"kind": 9734, "content": "zap", "tags": [], "created_at": 1})
        digest = hashlib.sha256(description.encode()).digest()
        bolt11 = satsfy.bolt11_with_description_hash("lnbcrt2000n", digest)
        self.assertEqual(satsfy.bolt11_amount_msat(bolt11), 200_000)
        self.assertEqual(satsfy.bolt11_description_hash(bolt11), digest)

    def test_zap_verify_checks_hash_and_reports_nak_honestly(self) -> None:
        description = json.dumps({"kind": 9734, "content": "thanks", "tags": [], "created_at": 5})
        digest = hashlib.sha256(description.encode()).digest()
        bolt11 = satsfy.bolt11_with_description_hash("lnbcrt2000n", digest)
        event = {
            "kind": 9735,
            "tags": [["bolt11", bolt11], ["description", description], ["p", "ab" * 32]],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "event.json"
            path.write_text(json.dumps(event), encoding="utf-8")
            db = root / "satsfy.sqlite3"
            code, output = run("--db", str(db), "zap-verify", str(path), "--nak", str(root / "missing-nak"))
            self.assertEqual(code, 0, output)
            self.assertIn("Description hash matches", output)
            self.assertIn("Signature was not checked", output)
            nak = root / "nak"
            nak.write_text("#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\nraise SystemExit(0)\n", encoding="utf-8")
            nak.chmod(0o755)
            code, output = run("--db", str(db), "zap-verify", str(path), "--nak", str(nak))
            self.assertEqual(code, 0, output)
            self.assertIn("Signature checked with NAK.", output)
            nak.write_text("#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\nprint('bad signature', file=sys.stderr)\nraise SystemExit(1)\n", encoding="utf-8")
            code, output = run("--db", str(db), "zap-verify", str(path), "--nak", str(nak))
            self.assertEqual(code, 2, output)
            self.assertIn("did not accept", output)
            event["tags"][1][1] = json.dumps({"kind": 9734, "content": "other"})
            path.write_text(json.dumps(event), encoding="utf-8")
            code, output = run("--db", str(db), "zap-verify", str(path), "--nak", str(root / "missing-nak"))
            self.assertEqual(code, 2, output)
            self.assertIn("does not match", output)

    def test_inscribe_records_only_what_ord_prints(self) -> None:
        reveal = "ab" * 32
        inscription = ("cd" * 32) + "i0"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "kick.wav"
            write_wav(audio)
            db = root / "satsfy.sqlite3"
            code, output = run("--db", str(db), "add", str(audio), "--price", "200", "--publish")
            self.assertEqual(code, 0, output)
            script = root / "ord"
            script.write_text(
                "#!/usr/bin/env python3\nimport json\nprint(json.dumps({'reveal': '%s', 'inscriptions': [{'id': '%s'}]}))\n" % (reveal, inscription),
                encoding="utf-8",
            )
            script.chmod(0o755)
            code, output = run("--db", str(db), "--network", "regtest", "inscribe", "1", "--ord-cli", str(script))
            self.assertEqual(code, 2, output)
            self.assertIn("cannot be undone", output)
            self.assertIsNone(sqlite3.connect(db).execute("SELECT txid FROM provenance").fetchone())
            code, output = run("--db", str(db), "--network", "regtest", "inscribe", "1", "--commit", "--ord-cli", str(script))
            self.assertEqual(code, 0, output)
            self.assertIn(reveal, output)
            self.assertIn(inscription, output)
            row = sqlite3.connect(db).execute("SELECT txid, inscription_id FROM provenance").fetchone()
            self.assertEqual(row, (reveal, inscription))
            blank = root / "blank-ord"
            blank.write_text("#!/usr/bin/env python3\nprint('commit aa' + 'aa'*31)\nprint('reveal bb' + 'bb'*31)\n", encoding="utf-8")
            blank.chmod(0o755)
            code, output = run("--db", str(db), "--network", "regtest", "inscribe", "1", "--commit", "--ord-cli", str(blank))
            self.assertEqual(code, 2, output)
            self.assertIn("Nothing was recorded", output)
            row = sqlite3.connect(db).execute("SELECT txid, inscription_id FROM provenance").fetchone()
            self.assertEqual(row, (reveal, inscription))


class SubscriptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "satsfy.sqlite3"
        self.rpc = self.root / "lightning.json"
        self.audio = self.root / "kick.wav"
        write_wav(self.audio, seconds=1.2)
        code, output = run(
            "--db", str(self.db), "add", str(self.audio), "--name", "Velvet Kick",
            "--price", "200", "--owner", "Fibonaughti", "--splits", "Fibonaughti=70,Producer=30", "--publish",
        )
        self.assertEqual(code, 0, output)
        hidden = self.root / "private.wav"
        write_wav(hidden)
        code, _output = run("--db", str(self.db), "add", str(hidden), "--name", "Private Take", "--price", "50", "--owner", "Fibonaughti")
        self.assertEqual(code, 0)
        args = satsfy.build_parser().parse_args([
            "--db", str(self.db),
            "--lightning-cli", str(FAKE_CLI),
            "--rpc-file", str(self.rpc),
            "--operator-fee", "10",
            "--network", "regtest",
            "serve", "--port", "0", "--subscription-sats", "1000", "--subscription-days", "30",
        ])
        self.httpd = satsfy.make_server(args)
        self.addCleanup(self.httpd.server_close)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        last_error: Exception | None = None
        for _ in range(50):
            try:
                urllib.request.urlopen(self.base + "/api/node", timeout=2).close()
                return
            except Exception as exc:
                last_error = exc
                time.sleep(0.05)
        self.fail(f"server did not start: {last_error}")

    def stop(self) -> None:
        self.httpd.shutdown()
        self.thread.join(timeout=3)

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict, bytes]:
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read()
                content_type = response.headers.get("Content-Type", "")
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            content_type = exc.headers.get("Content-Type", "")
            payload = json.loads(raw.decode()) if "json" in content_type else {}
            return exc.code, payload, raw
        payload = json.loads(raw.decode()) if "json" in content_type else {}
        return status, payload, raw

    def mark_paid(self, payment_hash: str) -> None:
        state = json.loads(self.rpc.read_text(encoding="utf-8"))
        matched = [row for row in state["invoices"] if row["payment_hash"] == payment_hash]
        self.assertEqual(len(matched), 1)
        matched[0]["status"] = "paid"
        matched[0]["amount_received_msat"] = 1_000_000
        matched[0]["paid_at"] = int(time.time())
        temporary = self.rpc.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        temporary.replace(self.rpc)

    def test_offer_stays_off_at_price_zero(self) -> None:
        off = type("Args", (), {"subscription_sats": 0, "subscription_days": 30})()
        self.assertEqual(satsfy.subscription_offer(off), {"offered": False, "price_sats": 0, "days": 0})
        bad = type("Args", (), {"subscription_sats": -1, "subscription_days": 30})()
        with self.assertRaises(satsfy.SatsfyError):
            satsfy.subscription_offer(bad)

    def test_a_paid_pass_plays_published_stems_and_skips_royalties(self) -> None:
        status, node, _raw = self.request("GET", "/api/node")
        self.assertEqual(status, 200)
        self.assertEqual(node["subscription"], {"offered": True, "price_sats": 1000, "days": 30})
        self.assertEqual(node["public_url"], "")
        status, network, _raw = self.request("GET", "/api/network")
        self.assertEqual(network["node"]["subscription"]["offered"], True)
        status, invoice, _raw = self.request("POST", "/api/subscribe", b"")
        self.assertEqual(status, 201, invoice)
        self.assertEqual(invoice["kind"], "pass")
        self.assertEqual(invoice["amount_sats"], 1000)
        self.assertEqual(invoice["days"], 30)
        self.assertEqual(satsfy.bolt11_amount_msat(invoice["bolt11"]), 1_000_000)
        status, waiting, _raw = self.request("GET", invoice["status_url"])
        self.assertEqual(waiting["status"], "unpaid")
        self.assertNotIn("token", waiting)
        self.mark_paid(invoice["payment_hash"])
        status, paid, _raw = self.request("GET", invoice["status_url"])
        self.assertEqual(status, 200, paid)
        self.assertEqual(paid["status"], "paid")
        self.assertEqual(paid["kind"], "pass")
        token = paid["token"]
        self.assertGreaterEqual(len(token), 32)
        self.assertNotIn(token, self.db.read_text(encoding="utf-8", errors="ignore"))
        status, _payload, audio = self.request("GET", f"/api/passes/play/1/{token}")
        self.assertEqual(status, 200)
        self.assertEqual(audio, self.audio.read_bytes())
        status, _payload, ranged = self.request("GET", f"/api/passes/play/1/{token}", headers={"Range": "bytes=0-15"})
        self.assertEqual(status, 206)
        self.assertEqual(ranged, self.audio.read_bytes()[:16])
        status, again, _raw = self.request("GET", invoice["status_url"])
        self.assertNotEqual(again["token"], token)
        status, _payload, second = self.request("GET", f"/api/passes/play/1/{again['token']}")
        self.assertEqual(status, 200)
        self.assertEqual(second, self.audio.read_bytes())
        status, hidden, _raw = self.request("GET", f"/api/passes/play/2/{token}")
        self.assertEqual(status, 404, hidden)
        status, missing, _raw = self.request("GET", f"/api/passes/play/99/{token}")
        self.assertEqual(status, 404, missing)
        status, denied, _raw = self.request("GET", "/api/passes/play/1/" + ("a" * 32))
        self.assertEqual(status, 403, denied)
        code, credits = run("--db", str(self.db), "credits")
        self.assertEqual(code, 0, credits)
        self.assertIn("Producer", credits)
        self.assertIn("300 sats", credits)
        self.assertIn("Held for collaborators: 0 sats", credits)
        code, listed = run("--db", str(self.db), "invoices")
        self.assertEqual(code, 0, listed)
        self.assertIn("No Lightning invoices", listed)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE passes SET expires_at=1 WHERE payment_hash=?", (invoice["payment_hash"],))
        status, ended, _raw = self.request("GET", invoice["status_url"])
        self.assertEqual(ended.get("expired"), True)
        self.assertNotIn("token", ended)
        status, stale, _raw = self.request("GET", f"/api/passes/play/1/{token}")
        self.assertEqual(status, 403, stale)

    def test_pass_token_can_be_replaced_without_extending_it(self) -> None:
        status, invoice, _raw = self.request("POST", "/api/subscribe", b"")
        self.assertEqual(status, 201, invoice)
        self.mark_paid(invoice["payment_hash"])
        status, paid, _raw = self.request("GET", invoice["status_url"])
        token = paid["token"]
        expires = paid["expires_at"]
        before = len(json.loads(self.rpc.read_text(encoding="utf-8"))["invoices"])
        status, renewed, _raw = self.request(
            "POST", "/api/passes/reissue",
            json.dumps({"token": token}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, renewed)
        self.assertNotEqual(renewed["token"], token)
        self.assertEqual(renewed["expires_at"], expires)
        self.assertEqual(len(json.loads(self.rpc.read_text(encoding="utf-8"))["invoices"]), before)
        self.assertNotIn(renewed["token"], self.db.read_text(encoding="utf-8", errors="ignore"))
        status, _payload, audio = self.request("GET", f"/api/passes/play/1/{renewed['token']}")
        self.assertEqual(status, 200)
        self.assertEqual(audio, self.audio.read_bytes())
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE passes SET expires_at=1 WHERE payment_hash=?", (invoice["payment_hash"],))
        status, ended, _raw = self.request(
            "POST", "/api/passes/reissue",
            json.dumps({"payment_hash": invoice["payment_hash"]}).encode(),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 409, ended)
        self.assertNotIn("token", ended)


class MoneyTests(unittest.TestCase):
    def test_public_url_accepts_https_and_loopback_only(self) -> None:
        self.assertEqual(satsfy.public_url(type("A", (), {"public_url": ""})()), "")
        self.assertEqual(satsfy.public_url(type("A", (), {"public_url": "https://mira.example/shop/"})()), "https://mira.example/shop")
        self.assertEqual(satsfy.public_url(type("A", (), {"public_url": "http://127.0.0.1:8000"})()), "http://127.0.0.1:8000")
        for bad in ("http://evil.example", "https://user:pw@mira.example", "https://mira.example/shop?x=1"):
            with self.assertRaises(satsfy.SatsfyError):
                satsfy.public_url(type("A", (), {"public_url": bad})())

    def test_invoice_refuses_when_the_channel_cannot_receive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "chop.wav"
            write_wav(audio)
            db, rpc = root / "satsfy.sqlite3", root / "lightning.json"
            code, output = run("--db", str(db), "add", str(audio), "--name", "Vocal chop", "--price", "200", "--owner", "Mira", "--splits", "Mira=100", "--publish")
            self.assertEqual(code, 0, output)
            rpc.write_text(json.dumps({"channels": [{"receivable_msat": 1000}], "invoices": []}), encoding="utf-8")
            code, output = run("--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc), "--network", "regtest", "invoice", "1")
            self.assertEqual(code, 2, output)
            self.assertIn("can receive 1 sats", output)
            self.assertIn("needs 200 sats", output)
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "--network", "regtest", "node", "--port", "0",
            ])
            httpd = satsfy.make_server(args)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                req = urllib.request.Request(base + "/api/stems/1/invoice", data=b"", method="POST")
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(req, timeout=30)
                self.assertEqual(caught.exception.code, 503)
                self.assertIn("can receive 1 sats", caught.exception.read().decode())
            finally:
                httpd.shutdown()
                thread.join(timeout=3)
                httpd.server_close()
            rpc.write_text(json.dumps({"channels": [], "invoices": []}), encoding="utf-8")
            code, output = run("--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc), "--network", "regtest", "invoice", "1")
            self.assertEqual(code, 0, output)

    def test_failed_keysend_holds_nia_share_and_still_releases_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "chop.wav"
            write_wav(audio)
            nia = "02" + ("ab" * 32)
            db, rpc = root / "satsfy.sqlite3", root / "lightning.json"
            code, output = run(
                "--db", str(db), "add", str(audio), "--name", "Vocal chop", "--price", "5000", "--owner", "Mira",
                "--splits", f"Mira=70,Nia=30@{nia}", "--publish",
            )
            self.assertEqual(code, 0, output)
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "--network", "regtest", "--operator-fee", "50", "--operator-name", "Mira",
                "--pay-collaborators", "node", "--port", "0",
            ])
            httpd = satsfy.make_server(args)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                req = urllib.request.Request(base + "/api/stems/1/invoice", data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=30) as response:
                    invoice = json.loads(response.read().decode())
                self.assertEqual(invoice["amount_sats"], 5050)
                self.assertEqual(satsfy.bolt11_amount_msat(invoice["bolt11"]), 5_050_000)
                state = json.loads(rpc.read_text(encoding="utf-8"))
                state["fail_keysend"] = True
                state["invoices"][0]["status"] = "paid"
                state["invoices"][0]["amount_received_msat"] = 5_050_000
                state["invoices"][0]["paid_at"] = int(time.time())
                rpc.write_text(json.dumps(state), encoding="utf-8")
                req = urllib.request.Request(base + invoice["status_url"])
                with urllib.request.urlopen(req, timeout=30) as response:
                    paid = json.loads(response.read().decode())
                self.assertEqual(paid["status"], "paid")
                req = urllib.request.Request(base + paid["download_url"])
                with urllib.request.urlopen(req, timeout=30) as response:
                    downloaded = response.read()
                self.assertEqual(downloaded, audio.read_bytes())
            finally:
                httpd.shutdown()
                thread.join(timeout=3)
                httpd.server_close()
            code, credits = run("--db", str(db), "credits")
            self.assertEqual(code, 0, credits)
            self.assertIn("3500 sats", credits)
            self.assertIn("1500 sats", credits)
            self.assertIn("50 sats", credits)
            self.assertIn("Held for collaborators: 1500 sats", credits)
            self.assertIn("lightning-cli", credits)
            state = json.loads(rpc.read_text(encoding="utf-8"))
            self.assertFalse(any(row.get("kind") == "keysend" and row.get("status") == "complete" for row in state.get("pays", [])))
            state.pop("funds", None)
            rpc.write_text(json.dumps(state), encoding="utf-8")
            with satsfy.database(db) as conn:
                with self.assertRaises(satsfy.SatsfyError) as caught:
                    satsfy.refuse_if_spends_hold(conn, args, 1000)
            self.assertIn("holding", str(caught.exception))
            state["funds"] = {"channels": [{"spendable_msat": 5_050_000}], "outputs": []}
            rpc.write_text(json.dumps(state), encoding="utf-8")
            with satsfy.database(db) as conn:
                with self.assertRaises(satsfy.SatsfyError):
                    satsfy.refuse_if_spends_hold(conn, args, 4_000_000)
                satsfy.refuse_if_spends_hold(conn, args, 1000)
            state["fail_keysend"] = False
            rpc.write_text(json.dumps(state), encoding="utf-8")
            code, output = run(
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "--network", "regtest", "--pay-collaborators", "sync",
            )
            self.assertEqual(code, 0, output)
            code, credits = run("--db", str(db), "credits")
            self.assertIn("Held for collaborators: 0 sats", credits)
            pays = [row for row in json.loads(rpc.read_text(encoding="utf-8"))["pays"] if row.get("kind") == "keysend" and row.get("status") == "complete"]
            self.assertEqual(len(pays), 1)
            self.assertEqual(pays[0]["destination"], nia)
            self.assertEqual(pays[0]["amount_msat"], 1_500_000)

    def test_a_name_without_a_payout_is_not_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "chop.wav"
            write_wav(audio)
            nia = "02" + ("cd" * 32)
            db, rpc = root / "satsfy.sqlite3", root / "lightning.json"
            code, output = run(
                "--db", str(db), "add", str(audio), "--price", "5000", "--owner", "Mira",
                "--splits", f"Mira=70,Nia=30@{nia}", "--publish",
            )
            self.assertEqual(code, 0, output)
            code, output = run("--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc), "--network", "regtest", "invoice", "1")
            self.assertEqual(code, 0, output)
            state = json.loads(rpc.read_text(encoding="utf-8"))
            state["invoices"][0]["status"] = "paid"
            state["invoices"][0]["amount_received_msat"] = 5_000_000
            state["invoices"][0]["paid_at"] = int(time.time())
            rpc.write_text(json.dumps(state), encoding="utf-8")
            code, output = run("--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc), "--network", "regtest", "sync")
            self.assertEqual(code, 0, output)
            code, credits = run("--db", str(db), "credits")
            self.assertIn("1500 sats", credits)
            self.assertIn("Held for collaborators: 0 sats", credits)

    def test_pass_keysends_a_pubkey_share_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "chop.wav"
            write_wav(audio)
            nia = "02" + ("cd" * 32)
            db, rpc = root / "satsfy.sqlite3", root / "lightning.json"
            code, output = run(
                "--db", str(db), "add", str(audio), "--name", "Vocal chop", "--price", "5000", "--owner", "Mira",
                "--splits", f"Mira=70,Nia=30@{nia}", "--publish",
            )
            self.assertEqual(code, 0, output)
            hidden = root / "private.wav"
            write_wav(hidden)
            code, output = run("--db", str(db), "add", str(hidden), "--name", "Private take", "--price", "50", "--owner", "Mira")
            self.assertEqual(code, 0, output)
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "--network", "regtest", "--operator-fee", "50", "--pay-collaborators",
                "serve", "--port", "0", "--subscription-sats", "1000", "--subscription-days", "30",
            ])
            with satsfy.database(db) as conn:
                created = satsfy.create_pass_invoice(conn, args)
            self.assertEqual(created["amount_sats"], 1000)
            self.assertEqual(satsfy.bolt11_amount_msat(created["bolt11"]), 1_000_000)
            state = json.loads(rpc.read_text(encoding="utf-8"))
            state["fail_keysend"] = True
            matched = [row for row in state["invoices"] if row["payment_hash"] == created["payment_hash"]]
            matched[0]["status"] = "paid"
            matched[0]["amount_received_msat"] = 1_000_000
            matched[0]["paid_at"] = int(time.time())
            rpc.write_text(json.dumps(state), encoding="utf-8")
            with satsfy.database(db) as conn:
                local = conn.execute("SELECT * FROM passes WHERE payment_hash=?", (created["payment_hash"],)).fetchone()
                paid = satsfy.settle_pass(conn, args, local)
            self.assertEqual(paid["status"], "paid")
            self.assertGreaterEqual(len(paid["token"]), 32)
            code, credits = run("--db", str(db), "credits")
            self.assertIn("300 sats", credits)
            self.assertIn("Held for collaborators: 300 sats", credits)
            self.assertNotIn("Private", credits)
            later = root / "later.wav"
            write_wav(later)
            code, output = run("--db", str(db), "add", str(later), "--name", "Later stem", "--price", "9000", "--owner", "Mira", "--publish")
            self.assertEqual(code, 0, output)
            state = json.loads(rpc.read_text(encoding="utf-8"))
            state["fail_keysend"] = False
            rpc.write_text(json.dumps(state), encoding="utf-8")
            with satsfy.database(db) as conn:
                local = conn.execute("SELECT * FROM passes WHERE payment_hash=?", (created["payment_hash"],)).fetchone()
                satsfy.settle_pass(conn, args, local)
                stems = {int(row["stem_id"]) for row in conn.execute("SELECT stem_id FROM pass_credits")}
            self.assertEqual(stems, {1})
            pays = [row for row in json.loads(rpc.read_text(encoding="utf-8"))["pays"] if row.get("kind") == "keysend" and row.get("status") == "complete"]
            self.assertEqual([(row["destination"], row["amount_msat"]) for row in pays], [(nia, 300_000)])
            code, credits = run("--db", str(db), "credits")
            self.assertIn("Held for collaborators: 0 sats", credits)

    def test_claim_records_a_nak_signature_over_the_file_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / "chop.wav"
            write_wav(audio)
            db = root / "satsfy.sqlite3"
            code, output = run("--db", str(db), "add", str(audio), "--name", "Vocal chop", "--price", "5000", "--owner", "Mira", "--publish")
            self.assertEqual(code, 0, output)
            digest = satsfy.digest_file(audio)
            nak = root / "nak"
            nak.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args[:1] == ['verify']:\n"
                "    event = json.loads(sys.stdin.read() or '{}')\n"
                "    ok = str(event.get('content') or '').startswith('satsfy-claim\\n')\n"
                "    raise SystemExit(0 if ok else 1)\n"
                "if 'event' in args:\n"
                "    content = args[args.index('-c') + 1]\n"
                "    json.dump({'kind': 1, 'content': content, 'pubkey': 'ab' * 32, 'sig': 'cd' * 64, 'id': 'ef' * 32, 'created_at': 1, 'tags': []}, sys.stdout)\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(1)\n",
                encoding="utf-8",
            )
            nak.chmod(0o755)
            saved = os.environ.get("NOSTR_SECRET_KEY")
            os.environ.pop("NOSTR_SECRET_KEY", None)
            try:
                code, output = run("--db", str(db), "claim", "1", "--nak", str(nak))
                self.assertEqual(code, 2, output)
                self.assertIn("NOSTR_SECRET_KEY", output)
                secret = "nsec-test-do-not-print"
                os.environ["NOSTR_SECRET_KEY"] = secret
                code, output = run("--db", str(db), "claim", "1", "--nak", str(nak))
                self.assertEqual(code, 0, output)
                self.assertNotIn(secret, output)
                self.assertIn("not a copyright judgment", output)
                self.assertIn(digest, output)
                with satsfy.database(db) as conn:
                    views = satsfy.published_stem_views(conn, 0)
                    event = json.loads(conn.execute("SELECT event_json FROM claims WHERE stem_id=1").fetchone()["event_json"])
                self.assertEqual(views[0]["claim_pubkey"], "ab" * 32)
                self.assertEqual(event["content"], f"satsfy-claim\n{digest}\n")
                with satsfy.database(db) as conn:
                    with conn:
                        conn.execute("UPDATE claims SET sha256=? WHERE stem_id=1", ("00" * 32,))
                    views = satsfy.published_stem_views(conn, 0)
                self.assertEqual(views[0]["claim_pubkey"], "")
                audio.write_bytes(audio.read_bytes() + b"x")
                code, output = run("--db", str(db), "claim", "1", "--nak", str(nak))
                self.assertEqual(code, 2, output)
                self.assertIn("changed", output)
            finally:
                if saved is None:
                    os.environ.pop("NOSTR_SECRET_KEY", None)
                else:
                    os.environ["NOSTR_SECRET_KEY"] = saved


class ServeHardeningTests(unittest.TestCase):
    def test_refuses_every_interface_and_speaks_tls_on_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, rpc = root / "satsfy.sqlite3", root / "lightning.json"
            refused = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "serve", "--host", "0.0.0.0", "--port", "0",
            ])
            with self.assertRaises(satsfy.SatsfyError) as caught:
                satsfy.make_server(refused)
            self.assertIn("every interface", str(caught.exception))
            import shutil
            import ssl
            import subprocess
            openssl = shutil.which("openssl")
            self.assertIsNotNone(openssl)
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(
                [openssl, "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key), "-out", str(cert),
                 "-days", "1", "-nodes", "-subj", "/CN=localhost"],
                check=True, capture_output=True, timeout=30,
            )
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "serve", "--host", "127.0.0.1", "--port", "0",
                "--tls-cert", str(cert), "--tls-key", str(key),
            ])
            httpd = satsfy.make_server(args)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                port = httpd.server_address[1]
                with urllib.request.urlopen(f"https://127.0.0.1:{port}/api/node", context=context, timeout=10) as response:
                    body = json.loads(response.read().decode())
                self.assertEqual(body["software"], "satsfy")
                self.assertEqual(response.status, 200)
            finally:
                httpd.shutdown()
                thread.join(timeout=3)
                httpd.server_close()

    def test_operator_token_guards_fees_and_stores_only_the_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, rpc = root / "satsfy.sqlite3", root / "lightning.json"
            code, output = run("--db", str(db), "token", "add", "--label", "laptop")
            self.assertEqual(code, 0, output)
            token = output.strip().splitlines()[-1]
            self.assertGreaterEqual(len(token), 32)
            stored = sqlite3.connect(db).execute("SELECT token_hash, scope FROM api_tokens").fetchone()
            self.assertEqual(stored[0], hashlib.sha256(token.encode()).hexdigest())
            self.assertEqual(stored[1], "operator")
            self.assertNotIn(token, Path(db).read_text(encoding="utf-8", errors="ignore"))
            code, listed = run("--db", str(db), "token", "list")
            self.assertIn("laptop", listed)
            self.assertNotIn(token, listed)
            args = satsfy.build_parser().parse_args([
                "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
                "serve", "--port", "0", "--guard-operator",
            ])
            httpd = satsfy.make_server(args)
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(base + "/api/fees", timeout=10)
                self.assertEqual(denied.exception.code, 401)
                request = urllib.request.Request(base + "/api/fees", headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(request, timeout=10) as response:
                    body = json.loads(response.read().decode())
                self.assertIn("total_msat", body)
                open_catalog = urllib.request.urlopen(base + "/api/stems", timeout=10)
                self.assertEqual(open_catalog.status, 200)
                open_catalog.close()
            finally:
                httpd.shutdown()
                thread.join(timeout=3)
                httpd.server_close()
            code, revoked = run("--db", str(db), "token", "revoke", "laptop")
            self.assertEqual(code, 0, revoked)
            self.assertIsNone(sqlite3.connect(db).execute("SELECT token_hash FROM api_tokens").fetchone())

    def test_nostr_catalog_round_trip_stores_names_not_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "satsfy.sqlite3"
            audio = root / "tone.wav"
            write_wav(audio)
            code, output = run("--db", str(db), "add", str(audio), "--name", "Harbor Tone", "--price", "15", "--maker", "human", "--publish")
            self.assertEqual(code, 0, output)
            nak = root / "nak"
            argv_file = root / "argv.txt"
            event = {
                "kind": 1,
                "pubkey": "ab" * 32,
                "content": json.dumps({
                    "satsfy": "catalog",
                    "stems": [{
                        "id": 9,
                        "name": "Remote Tone",
                        "price_sats": 12,
                        "sha256": "cd" * 32,
                        "maker": "human",
                    }],
                }, separators=(",", ":")),
                "tags": [["t", "satsfy-catalog"]],
            }
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")
            nak.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$@\" > \"$NAK_ARGV\"\n"
                "if [ \"$1\" = req ]; then\n"
                "  cat \"$NAK_EVENT\"\n"
                "  printf '\\n'\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            nak.chmod(0o755)
            secret = "nsec-test-do-not-print"
            saved = os.environ.get("NOSTR_SECRET_KEY")
            os.environ["NOSTR_SECRET_KEY"] = secret
            os.environ["NAK_ARGV"] = str(argv_file)
            os.environ["NAK_EVENT"] = str(event_path)
            try:
                code, output = run("--db", str(db), "nostr-catalog", "--nak", str(nak), "--relay", "wss://relay.example")
                self.assertEqual(code, 0, output)
                recorded = argv_file.read_text(encoding="utf-8")
                self.assertNotIn(secret, recorded)
                self.assertNotIn(str(audio), recorded)
                self.assertIn("satsfy-catalog", recorded)
                self.assertIn("Harbor Tone", recorded)
                code, found = run("--db", str(db), "nostr-find", "--nak", str(nak), "--relay", "wss://relay.example")
                self.assertEqual(code, 0, found)
                self.assertIn("Saved 1 catalog row", found)
                code, listed = run("--db", str(db), "directory")
                self.assertEqual(code, 0, listed)
                self.assertIn("Remote Tone", listed)
                self.assertNotIn(secret, listed)
            finally:
                if saved is None:
                    os.environ.pop("NOSTR_SECRET_KEY", None)
                else:
                    os.environ["NOSTR_SECRET_KEY"] = saved
                os.environ.pop("NAK_ARGV", None)
                os.environ.pop("NAK_EVENT", None)


if __name__ == "__main__":
    unittest.main()
