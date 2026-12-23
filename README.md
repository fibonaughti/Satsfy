# Satsfy

**Own your sounds. Stream for sats.**

## Give this line to your AI

Copy this into a coding agent. It reads the install file, sets Satsfy up on that computer, and asks before it installs Lightning. You pay for your own agent's usage.

```
Get https://raw.githubusercontent.com/fibonaughti/Satsfy/main/INSTALL.txt and install Satsfy for me. Walk me through it.
```

The same line is on the buyer page. The agent does not start a mainnet download unless you ask for mainnet. After the page is open it can scan the checkout for faults and suggest upgrades. That scan runs only if you ask, and it is not an audit.

Satsfy is a local-first stem catalog and a small buyer API. You keep the audio files. You keep the wallet. You set the price and the royalty splits. Satsfy asks your Core Lightning node for a normal BOLT11 invoice, checks that the node reports it paid, and then releases a short-lived download link. The catalog and the payment ledger live in SQLite.

## The artist keeps the wallet

The files stay on your machine. The sats are paid to your Lightning wallet. Satsfy records who is owed what. With `--pay-collaborators`, your node sends a collaborator's share on from that same wallet when their destination is a pubkey. A name with no pubkey stays a note in your ledger. Your fee stays in your wallet. On a pass, your share stays in your wallet and a pubkey collaborator is paid from that same invoice.

The art and the payment sit with the artist who runs the node. Satsfy holds no account in the middle. There is no protocol treasury and no shared funding wallet in this program. Each node is its own wallet.

The repository is public so other people can run it, review it, and send improvements. See [CONTRIBUTING.md](CONTRIBUTING.md). The license is [MIT](LICENSE).

Satsfy does not treat one Lightning invoice as a hold invoice. With `--pay-collaborators`, a destination that is a compressed secp256k1 pubkey is sent with Core Lightning `keysend`. Any other destination stays a ledger note. `inscribe --commit` runs `ord` and stores only the reveal transaction and inscription id that `ord` prints. `zap-verify` checks a NIP-57 receipt’s description hash with SHA-256 and, when NAK is installed, asks NAK to check the secp256k1 signature.

The app is a few Python modules from the standard library, plus a static buyer page served by `satsfy serve`. `satsfy.py` is the command you run. `catalog.py` holds the SQLite catalog, `lightning.py` talks to Core Lightning, `server.py` is the buyer API, and `cli.py` is the command line.

## Buyer page

The page from `satsfy serve` is the player for that node. It opens in Listen: songs, Pay to play, and a pass when this node offers one. The filters are EDM, Rock, Pop, Jazz, and Other. Include AI songs stays on that row. Run this node shows the install line, the terminal, the status hash, and the session form. The page stays dark. The mark, the primary buttons, and the waveform use Bitcoin orange.

Pay to play is one Lightning invoice for the next part of the song. The dialog shows that invoice as text and as a QR code a Lightning wallet can scan. The listen page does not offer a separate file purchase.

A pass is off unless you set a price. `--subscription-sats` and `--subscription-days` on `serve` or `node` offer one invoice for that many days of play on this node's published stems. The payment is split across the stems published at that moment, by price, and then by each stem's royalty plan. With `--pay-collaborators`, a pubkey share is sent from that same invoice. A share with no pubkey stays a note. Stems added later are not in that split, and stems on other nodes are not included. Set the price to `0` to leave the pass off.

A paid download, preview chunk, or relay file uses a short-lived bearer link. When that link expires, the buyer page can ask for a new one with the old token or the payment hash. That does not create a second invoice. A pass link can be replaced the same way while the paid window is still open. Replacing it does not add days.

`satsfy peer add` remembers another node. `satsfy peer catalog ID` lists that node's published stems. Buying one through this node creates a relay invoice: the origin price plus this node's fee. Those two amounts are stored in SQLite when the invoice is created. The fee stays here. The origin invoice is paid from this wallet after the buyer pays.

`satsfy nostr-catalog` asks NAK to publish a note of names, prices, and SHA-256. `satsfy nostr-find` reads those notes into the local directory. Neither command sends a file or a key.

Mark a stem with `--maker human`, `--maker ai`, or `--maker hybrid`. If you leave it out, a generator name stored in the file, such as Suno, Udio, or MusicGen, marks the stem AI. No name stays unstated. An unstated stem is not a claim that a person played it. Search starts with Include AI songs turned on. Turn it off and only songs marked human stay listed.

`satsfy claim STEM_ID` asks NAK to sign that file's SHA-256. The buyer page shows the key prefix. The signature is a claim by that key. It does not judge copyright, and it does not remove a copy from another node.

A failed collaborator keysend stays held in this wallet. `satsfy credits` prints the held amount. A later relay payment or refund is refused when it would spend that hold. A payment you send with lightning-cli directly is outside this check. The page listens on loopback until you put HTTPS in front of it and set `--public-url`. Before an invoice is created, a node that reports channels and cannot receive the amount refuses the invoice.

## Requirements

- Python 3.9 or newer. The core app uses only the Python standard library.
- Core Lightning (`lightningd` and `lightning-cli`) for real invoices and paid downloads. Configure the RPC socket path with `LIGHTNING_RPC` or `--rpc-file`.
- `ffmpeg` to render preview clips (optional).
- `ffplay`, `mpv`, or macOS `afplay` to play a local file from the terminal (optional).

The core app does not require `pyln-client`, `pydub`, `web3`, `snarkjs`, Flask, or a Nostr private key. MusicGen is an optional dependency for the local variation command. Dependencies in the old prototype were either unused or wired to placeholder code.

## Quick start

```sh
cd /path/to/satsfy
python3 satsfy.py --help
python3 satsfy.py add ./stems/kick.wav --price 200 --owner Fibonaughti \
  --splits 'Fibonaughti=70,Producer=20,Engineer=10'
python3 satsfy.py list
python3 satsfy.py show 1
```

The first run creates a database at `$XDG_DATA_HOME/satsfy/satsfy.sqlite3`, or `~/.local/share/satsfy/satsfy.sqlite3` if `XDG_DATA_HOME` is not set. Override it with `--db ./satsfy.sqlite3` **before** the command name. Audio files stay where they are; Satsfy stores their absolute path and SHA-256 digest.

Add a derivative and preserve its lineage:

```sh
python3 satsfy.py derive 1 ./stems/kick-alt.wav --name 'Kick alternate' --price 250 \
  --owner Fibonaughti --splits 'Fibonaughti=80,Producer=20'
```

Change or inspect a royalty plan:

```sh
python3 satsfy.py set-splits 1 'Fibonaughti=70,Producer=20,Engineer=10'
python3 satsfy.py show 1
python3 satsfy.py credits
```

Shares are specified as `Recipient=percent[@destination]`. Percentages may have up to two decimal places and must add to exactly 100.00%. A destination is sent onward only when it is a compressed secp256k1 pubkey (`02` or `03` plus 64 hex characters) and you pass `--pay-collaborators`. Other text stays a ledger note.

Say who made the stem with `--maker human`, `--maker ai`, or `--maker hybrid`. If you omit it, Satsfy reads printable text in the file for a known generator name such as Suno, Udio, or MusicGen. A match is stored as AI. No match stays unstated. An unstated stem is not a claim that a person played it. A stem this node creates with MusicGen is marked AI. When you say human and the file also names a generator, both facts are kept.

## Core Lightning

Use a test node first. Satsfy asks Core Lightning to create a **normal, single-payment BOLT11 invoice**. It then checks invoice status with `listinvoices`; when Core Lightning reports `paid`, the app records a receipt and allocates integer millisatoshi credits across the current split plan. Pass `--pay-collaborators` before `sync`, `payouts`, or `node` to keysend each pubkey credit once. The operator-fee row stays in this wallet.

```sh
export LIGHTNING_RPC="$HOME/.lightning/signet/lightning-rpc"
python3 satsfy.py --network signet invoice 1
python3 satsfy.py --network signet invoices
python3 satsfy.py --network signet sync
python3 satsfy.py credits
```

`--network` and `--rpc-file` are global options, so put them before `invoice`, `sync`, or `serve`. Invoice creation uses Core Lightning's `invoice` RPC. Relays and refunds use `pay`. Collaborator payouts use `keysend`. See the [Core Lightning JSON-RPC guide](https://docs.corelightning.org/docs/json-rpc).

## First regtest node

Bitcoin Core can run a private regtest chain on this machine. Those coins are not mainnet bitcoin. One working layout is a loopback-only datadir:

```sh
bitcoind -datadir="$HOME/satsfy-node/bitcoin" -regtest -daemon
bitcoin-cli -datadir="$HOME/satsfy-node/bitcoin" -regtest getblockchaininfo
```

Core Lightning does not publish a macOS build. When `lightning-cli` is available, point Satsfy at its regtest socket:

```sh
python3 satsfy.py --operator-fee 10 --operator-name 'Ada Node' \
  --rpc-file "$LIGHTNING_RPC" --network regtest node
```

Keep the RPC socket and `bitcoin.conf` on loopback. Do not commit either file.

## Run a node

A Satsfy node is this program, speaking to your Core Lightning node, which speaks to Bitcoin. Install [Bitcoin Core](https://bitcoincore.org/) and [Core Lightning](https://docs.corelightning.org/). Satsfy does not contain a copy of Bitcoin Core and it does not start a separate chain.

Bitcoin pays miners for blocks. It does not pay every full node. A Satsfy operator is paid differently: you set a fee, buyers pay that fee inside a normal Lightning invoice, and the sats land in your Lightning wallet.

```sh
python3 satsfy.py --operator-fee 10 --operator-name 'Ada Node' --rpc-file "$LIGHTNING_RPC" node
```

`--operator-fee` and `--rpc-file` go before `node`. A sale of a 200 sat stem then invoices 210 sats. The 10 sat fee is credited to the operator and is not keyed out. Add `--pay-collaborators` to send the remaining shares when their destinations are compressed pubkeys.

To earn a fee on someone else's stem, remember their node and let buyers buy through you. Your node creates one invoice for their price plus your fee. After your invoice is paid, your node pays their stored invoice through Core Lightning and keeps the fee. Your fee also caps the Lightning routing fee your node will spend. The buyer's payment sits in your wallet until that origin payment completes, so run this only for nodes you choose to relay. A buyer who knows the origin URL can buy there directly and skip your fee.

Remote peer URLs must be HTTPS. `http://` is accepted only for `localhost`, `127.0.0.1`, and `::1`. Peer JSON requests do not follow redirects and stop at 1 MiB.

If the origin payment fails, the sale stays `held`. The buyer has paid you and the file is not released. A later status check retries the same Lightning payment label, so an interrupted payment is not sent twice. The buyer can submit one BOLT11 invoice for the full amount they paid, and this node pays that refund once. A refund is refused after the origin payment completes. `satsfy relay list` shows the state. `satsfy fees` omits relay fees that were refunded.

```sh
python3 satsfy.py --db ./satsfy.sqlite3 peer add https://artist-node.example
python3 satsfy.py --db ./satsfy.sqlite3 peer list
python3 satsfy.py --db ./satsfy.sqlite3 fees
```

`GET /api/network` lists your catalog and the catalogs of remembered peers. `POST /api/network/peers/{id}/stems/{stem_id}/invoice` starts a relayed sale. Relaying requires `--operator-fee` of at least 1 sat.

## Buyer marketplace API

The API publishes only stems explicitly marked public. Adding a stem keeps it private by default. Publish or unpublish it like this:

```sh
python3 satsfy.py publish 1
python3 satsfy.py unpublish 1
```

Run the API on loopback while developing:

```sh
python3 satsfy.py --rpc-file "$LIGHTNING_RPC" --network signet serve
```

It listens at `http://127.0.0.1:8000` by default. Routes:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/stems` | List public stems and their prices, hashes, and license notes |
| `GET` | `/api/stems/{id}` | Read public stem metadata |
| `POST` | `/api/stems/{id}/invoice` | Create an invoice for the published stem |
| `GET` | `/api/invoices/{payment_hash}` | Check payment; when paid, receive a temporary download URL |
| `GET` | `/download/{token}` | Download the paid stem while the bearer link is valid |
| `POST` | `/api/stems/{id}/stream` | Start pay-per-chunk preview stream; returns a stream token and first invoice |
| `GET` | `/api/streams/status` | Check the current chunk invoice; after payment, returns a short-lived audio chunk URL |
| `POST` | `/api/streams/next` | After the prior chunk is paid, request the next chunk invoice |
| `GET` | `/api/stream-chunks/{token}` | Download the paid audio chunk |
| `POST` | `/api/subscribe` | Create a pass invoice when this node offers one |
| `GET` | `/api/passes/{payment_hash}` | Check the pass. When paid, receive a play token |
| `GET` | `/api/passes/play/{stem_id}/{token}` | Play one published stem on this node while the pass is valid |

Example buyer flow:

```sh
curl http://127.0.0.1:8000/api/stems
curl -X POST http://127.0.0.1:8000/api/stems/1/invoice
# Pay the returned BOLT11 invoice with the buyer's Lightning wallet.
# Poll the returned status_url until status is "paid".
# Fetch the returned download_url before its expiry.
```

The buyer page is the public player. Pick a stem, press pay to play for the next chunk, or get the whole file with a second invoice. There is no account. Turn Include AI songs off and only songs marked human stay listed. A stem with no maker name is hidden in that view.

A node can offer a pass with `--subscription-sats` and `--subscription-days` on `serve` or `node`. The buyer pays one Lightning invoice and can play that node's published stems until the pass ends. The payment is split across the stems published at that moment, by price, and then by each stem's royalty plan. With `--pay-collaborators`, a pubkey share is sent from that same invoice. A share with no pubkey stays a note. Stems added later are not in that split, and stems on other nodes are not included. The pass does not replace buying a stem. Set the price to 0 to leave the pass off. The buyer page stores the pass token in the browser. The play URL carries that token, so keep it private. A browser can save what it plays.

For value-for-value previews, the service uses a sequence of ordinary Lightning invoices, one per chunk. This is separate from hold-invoice drip streaming: each chunk is released only after its own invoice is reported paid by Core Lightning. Configure chunk length and price when starting the API:

```sh
python3 satsfy.py --rpc-file "$LIGHTNING_RPC" --network signet serve \
  --stream-chunk-seconds 10 --stream-chunk-price 10
```

Buyer flow:

```sh
# Start a stream; save stream_token and pay the returned BOLT11 invoice.
curl -X POST http://127.0.0.1:8000/api/stems/1/stream

# Poll for a paid chunk. Pass the returned stream_token as a bearer token.
curl -H 'Authorization: Bearer STREAM_TOKEN' http://127.0.0.1:8000/api/streams/status

# Download the returned chunk_url, then request the next invoice.
curl -H 'Authorization: Bearer STREAM_TOKEN' http://127.0.0.1:8000/api/streams/next -X POST
```

Repeat status → download → next until the API returns `finished`. Stream tokens and chunk URLs grant access, so keep them private. Chunk delivery requires `ffmpeg` on the server.

The download URL is a bearer credential. Do not post it publicly. By default it is valid for one hour. The API rate-limits invoice creation per client IP and exposes no local file paths. Keep the service on loopback unless you deliberately configure a reverse proxy with HTTPS, firewall rules, and appropriate operational monitoring. The built-in HTTP server is not a production TLS server.

Set a public bind explicitly only when your network and TLS proxy are configured:

```sh
python3 satsfy.py --rpc-file "$LIGHTNING_RPC" --network signet serve --host 127.0.0.1 --port 8000
```

Do not expose the Core Lightning RPC socket or Satsfy's SQLite database to buyers.

## Other local commands

```sh
python3 satsfy.py preview 1 --start 15 --seconds 20 --output ./preview.mp3
python3 satsfy.py play 1
python3 satsfy.py inscription-note 1 <64-character-transaction-id>
python3 satsfy.py nostr-draft 1 --output ./release-event.json \
  --zap-recipient '<64-hex-pubkey>,wss://relay.example,1'
```

An inscription note is an unverified transaction reference. To inscribe, install [`ord`](https://ordinals.com/) and run:

```sh
python3 satsfy.py --network regtest inscribe 1 --fee-rate 1 --commit
```

`--commit` is required because the command spends bitcoin and cannot be undone. Satsfy stores the reveal transaction id and inscription id only when both are present in what `ord` prints. It does not invent either value and it does not re-check them against a block explorer.

A Nostr draft is unsigned and unpublished. Zap tags are metadata for a NIP-57 aware signing client. Check a kind 9735 receipt with:

```sh
python3 satsfy.py zap-verify ./receipt.json
```

The description in the receipt must be a kind 9734 request, and SHA-256 of that exact description must equal tag 23 in the BOLT11 invoice. If NAK is on your `PATH`, the same command runs `nak verify` and reports the signature only when NAK exits 0. Without NAK, the hash result is printed and the signature is left unchecked. See the [NIP-57 specification](https://github.com/nostr-protocol/nips/blob/master/57.md).

To publish directly, install [NAK](https://github.com/fiatjaf/nak), set `NOSTR_SECRET_KEY` in your shell using a NAK-supported key, and explicitly run:

```sh
python3 satsfy.py nostr-publish 1 \
  --relay wss://relay.damus.io \
  --zap-recipient '<64-hex-pubkey>,wss://relay.example,1'
```

NAK signs and publishes the release event to the relays you name. The secret key is read from the environment, not passed as a command argument or saved in Satsfy's database. Zap split tags advertise recipient weights; they do not split the Lightning invoice. Each recipient's LNURL service must support NIP-57 to issue and publish valid zap receipts.

The buyer page asks `GET /api/nostr` for a status line. That call uses NAK to derive the public key from `NOSTR_SECRET_KEY` and asks each `wss://` relay in `SATSFY_NOSTR_RELAYS` for one kind-1 note. The default relays are `wss://nos.lol`, `wss://relay.damus.io`, and `wss://relay.primal.net`. The response says connected only when the public key is present and at least one relay accepts the read. It never includes the secret key. Publishing a release is still the separate `nostr-publish` command.

On a phone-width window the same page uses a bottom tab bar, a single column of stems, and full-screen invoice dialogs.

A running node also serves `STATUS.txt` and `GET /api/status`. The file is the public copy of the security notes and app upgrades for this build. The JSON repeats those lists, names the operator, fee, and network, and says whether Core Lightning answered `getinfo`. `audit.sha256` is SHA-256 of the file that node is serving, and the same bytes are at `/STATUS.txt`. The file has no separate signature. Compare the hash with a copy you already trust. `GET /api/status` does not probe relays. The Status tab calls `GET /api/nostr` for that line.

## Local production sessions

The terminal can keep a request queue while you work on a live session:

```sh
python3 satsfy.py session start 'Friday beat session'
python3 satsfy.py session request 1 --requester Listener42 'Add a brighter hi-hat pattern'
python3 satsfy.py session list --active
python3 satsfy.py session complete 1 1
python3 satsfy.py session end 1
```

This is a producer-side queue. It does not collect zaps or verify payments.

To accept listener requests over the API, start the HTTP service. It can run without Lightning for request-only sessions. `session start` prints a bearer token; share it privately over HTTPS, then listeners can submit short text requests:

```sh
python3 satsfy.py --db ./satsfy.sqlite3 serve --port 8000
python3 satsfy.py --db ./satsfy.sqlite3 session start 'Friday beat session'
curl -X POST http://127.0.0.1:8000/api/sessions/1/requests \
  -H 'Authorization: Bearer SESSION_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"requester":"Listener42","request":"Add a brighter hi-hat pattern"}'
python3 satsfy.py --db ./satsfy.sqlite3 session list --active
```

The API queues requests only. It does not collect or verify Lightning payments; the session token grants request access until you end the session.

## Optional local AI variations

Install AudioCraft and its PyTorch dependencies using the [AudioCraft setup instructions](https://github.com/facebookresearch/audiocraft). Model weights may need to download the first time. The official MusicGen guidance recommends a GPU; the medium model is listed as needing at least 16 GB of GPU memory.

```sh
python3 satsfy.py generate 1 --prompt 'A warmer analog synth bass variation' \
  --model facebook/musicgen-melody --seconds 8 --price 100
```

The command requires a melody-capable MusicGen model and uses the source stem as a melody guide. Generated audio is stored as a derivative linked to the source stem, and inherits the source's royalty split plan. MusicGen is optional and is not installed by Satsfy.

## Cryptography

Satsfy hashes file contents and access tokens with SHA-256. The program does not implement a signature scheme. Core Lightning signs invoices, and NAK signs a Nostr note if you ask it to. Both use secp256k1.

A download link is a random token from the operating system. The database stores the SHA-256 of that token. The raw token is the bearer secret.

Core Lightning has its own transport encryption. Satsfy does not reimplement that code. A test scans the Python modules and the buyer page and fails if another hash or another curve is added there.

`satsfy serve` listens on `127.0.0.1` unless you set `--host`. It refuses `0.0.0.0`. `--tls-cert` and `--tls-key` turn on HTTPS for that same bind. They do not open every interface. `--guard-operator` asks for a bearer token from `satsfy token add` before it shows `/api/fees` and `/api/status`. Catalog browsing and paying an invoice stay open, because that is the buyer page. The database stores the SHA-256 of an operator token, not the token.

## What is and is not implemented

Working in this version:

- SQLite catalog, SHA-256 file hashes, royalty plans, and derivative lineage
- Core Lightning invoices, paid downloads, and paid preview chunks
- An operator fee kept in this node's wallet
- Keysend of a collaborator credit when the destination is a compressed pubkey and `--pay-collaborators` is set
- Relayed sales, including a hold and one full refund when the origin is not paid
- A public player: pick a song, queue it, and pay one Lightning invoice per preview chunk. Genres are EDM, Rock, Pop, Jazz, and Other. Your library can replace an expired link without a new invoice. The page stays dark, with Bitcoin orange on the mark, the primary buttons, and the waveform
- Optional TLS on the address you bind, and an operator token for the fee and status routes
- An optional pass: one Lightning invoice plays this node's published stems until the pass ends. Price 0 leaves it off. The payment is split across stems published at that moment. With `--pay-collaborators`, a pubkey share is sent from that invoice
- Maker labels from an artist statement or a generator name stored in the file. No name stays unstated. Turning Include AI songs off lists only songs marked human
- `satsfy claim` asks NAK to sign a stem's SHA-256. The buyer page shows that key. The claim does not remove a copy from another node
- Nostr relay status through NAK, plus `STATUS.txt` and `GET /api/status`
- Optional NAK release notes, `zap-verify`, `ord` inscription with `--commit`, MusicGen variations, and token-gated session requests
- An install line for a coding agent. The agent follows `INSTALL.txt`, stays on loopback, and asks before Lightning

Not in this version:

- Hold-invoice drip streaming. Each preview chunk is its own invoice.
- A pass that includes stems on other nodes, or stems published after the pass was paid. Buy another node's stem through the relay. The pass stays on this node's stems.
- Payouts to a destination that is not a compressed pubkey
- LND, LNbits, Taproot Assets, ZK proofs, and Nostr direct messages
- A check that an inscription is in a block
- Uploads from the buyer page. Add a stem in the terminal.
- Zap receipts tied to live-session requests

The license field is a note. It does not create or enforce a legal license. Confirm you have rights to the file before you publish it.

## Development

Tests use a fake `lightning-cli` and do not need a node, a network, or API keys. `ffmpeg` is required for the paid-preview test.

```sh
python3 -m unittest discover -s tests -v
```

GitHub Actions runs the same suite on Python 3.11 and 3.12.
