"""Buyer-flow tests. They use tests/fake_lightning.py and do not need a node."""
from __future__ import annotations

import json
import math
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
        status, catalog, _raw, _kind = self.request("GET", "/api/stems")
        self.assertEqual(status, 200)
        self.assertEqual([row["name"] for row in catalog["stems"]], ["Velvet Kick"])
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
        for name in ("satsfy.py", "frontend.js", "index.html"):
            text = (root / name).read_text(encoding="utf-8").lower()
            for word in banned:
                self.assertNotIn(word, text, f"{name} mentions {word}")
        source = (root / "satsfy.py").read_text(encoding="utf-8")
        self.assertIn("hashlib.sha256", source)
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertIn("SHA-256", readme)
        self.assertIn("secp256k1", readme)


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

    def start(self, db: Path, rpc: Path, fee: int):
        args = satsfy.build_parser().parse_args([
            "--db", str(db), "--lightning-cli", str(FAKE_CLI), "--rpc-file", str(rpc),
            "--network", "regtest", "--operator-fee", str(fee), "--operator-name", "Relay" if fee else "Host",
            "node", "--port", "0",
        ])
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
                status, network, _raw = self.request(relay_base, "GET", "/api/network")
                self.assertEqual(status, 200, network)
                self.assertEqual(network["peers"][0]["stems"][0]["name"], "Velvet Kick")
                status, invoice, _raw = self.request(relay_base, "POST", "/api/network/peers/1/stems/1/invoice", b"{}")
                self.assertEqual(status, 201, invoice)
                self.assertEqual(invoice["amount_sats"], 207)
                self.assertEqual(invoice["operator_fee_sats"], 7)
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


if __name__ == "__main__":
    unittest.main()
