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
        self.assertTrue(invoice["bolt11"].startswith("lnbcrt1"))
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


if __name__ == "__main__":
    unittest.main()
