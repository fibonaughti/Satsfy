# Contributing

Issues and pull requests are welcome. The useful kind of change is one that keeps the documented behavior true.

## Run the tests

```sh
python3 -m unittest discover -s tests -v
```

The suite uses `tests/fake_lightning.py` instead of a Lightning node. Install `ffmpeg` if you want the paid-preview test to render a chunk.

## What belongs in this repository

- Fixes to the catalog, invoice, download, preview-chunk, and session flows.
- Clearer errors, tests, and docs for behavior the code already has.
- A new Lightning backend that creates a normal invoice and reports paid, unpaid, or expired the way Core Lightning does.
- A payout that sends more than the stored credit, or that sends a destination which is not a compressed secp256k1 pubkey already stored on the credit.

A relay may pay only the origin BOLT11 stored for that sale, after the amount in the invoice matches the amount the peer quoted. A refund may pay one buyer-supplied BOLT11 only when the origin was not paid, and only for the full amount the buyer already paid this node. Do not pay any other invoice or address supplied by the buyer.

## What does not belong

Do not add a command that claims to inscribe an Ordinal, verify a zap, forward a payout, or prove a file on chain unless that command really does the thing and the test shows it. `inscribe` records only what `ord` prints. `zap-verify` compares a SHA-256 description hash and reports a signature only after NAK exits 0. A keysend is marked paid only when Core Lightning reports the same amount as the credit. A stored transaction id from `inscription-note` is still a note. Say so in the output and the README.

Keep the core program on the Python standard library. Optional tools such as `ffmpeg`, NAK, and MusicGen stay optional.

Hash with SHA-256. Leave invoice signatures to Core Lightning and Nostr signatures to NAK. Both of those tools use secp256k1. Do not add MD5, SHA-1, SHA-512, BLAKE, or another curve to this program. The test suite rejects those names in `satsfy.py`, `catalog.py`, `lightning.py`, `server.py`, `cli.py`, and the buyer page.

## Secrets

Do not commit Lightning RPC sockets, Nostr keys, databases, or audio you do not have rights to publish. `NOSTR_SECRET_KEY` is read from the environment only.
