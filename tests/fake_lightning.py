#!/usr/bin/env python3
"""Stand-in for lightning-cli used by the test suite.

State is a JSON file at the --rpc-file path. Tests mark an invoice paid by
editing that file. This script never talks to a real Lightning node.
"""
from __future__ import annotations

import json
import secrets
import sys
import time
from pathlib import Path


def parse_amount(text: str) -> int:
    raw = text.strip().lower()
    if raw.endswith("msat"):
        return int(raw[:-4])
    if raw.endswith("sat"):
        return int(raw[:-3]) * 1000
    return int(raw)


def tokens(argv: list[str]) -> tuple[Path, str, dict[str, str]]:
    rpc = Path(argv[argv.index("--rpc-file") + 1])
    positional: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--rpc-file":
            index += 2
            continue
        if item.startswith("--"):
            index += 1
            continue
        positional.append(item)
        index += 1
    method, params = positional[0], positional[1:]
    values: dict[str, str] = {}
    for param in params:
        key, separator, value = param.partition("=")
        if separator:
            values[key] = value
    return rpc, method, values


def load(path: Path) -> dict:
    if path.is_file() and path.stat().st_size:
        return json.loads(path.read_text(encoding="utf-8"))
    return {"invoices": []}


def save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    temporary.replace(path)


def bolt11_for(amount_msat: int, payment_hash: str) -> str:
    # Same BOLT11 amount encoding Satsfy checks before it pays an invoice.
    if amount_msat % 100:
        amount = f"{amount_msat * 10}p"
    else:
        amount = f"{amount_msat // 100}n"
    return f"lnbcrt{amount}1{payment_hash}"


def settle(state: dict, bolt11: str) -> dict | None:
    for invoice in state.get("invoices", []):
        if invoice.get("bolt11") == bolt11:
            if invoice.get("status") != "paid":
                invoice["status"] = "paid"
                invoice["amount_received_msat"] = invoice["amount_msat"]
                invoice["paid_at"] = int(time.time())
            return invoice
    return None


def main() -> int:
    path, method, values = tokens(sys.argv[1:])
    state = load(path)
    if method == "invoice":
        payment_hash = secrets.token_hex(32)
        amount_msat = parse_amount(values["amount_msat"])
        invoice = {
            "label": values["label"],
            "bolt11": bolt11_for(amount_msat, payment_hash),
            "payment_hash": payment_hash,
            "status": "unpaid",
            "amount_msat": amount_msat,
            "amount_received_msat": 0,
            "paid_at": 0,
        }
        state.setdefault("invoices", []).append(invoice)
        save(path, state)
        json.dump({"bolt11": invoice["bolt11"], "payment_hash": payment_hash}, sys.stdout)
        return 0
    if method == "listinvoices":
        label = values.get("label")
        matches = [row for row in state.get("invoices", []) if row["label"] == label]
        json.dump({"invoices": matches}, sys.stdout)
        return 0
    if method == "pay":
        bolt11 = values.get("bolt11", "")
        label = values.get("label", "")
        pays = state.setdefault("pays", [])
        previous = next((row for row in pays if row["label"] == label), None)
        if previous and previous["status"] == "complete":
            json.dump({"status": "complete", "amount_msat": previous["amount_msat"]}, sys.stdout)
            return 0
        paid = settle(state, bolt11)
        paid_path = path
        if paid is None:
            for candidate in path.parent.glob("*.json"):
                if candidate.resolve() == path.resolve():
                    continue
                other = load(candidate)
                paid = settle(other, bolt11)
                if paid is not None:
                    save(candidate, other)
                    paid_path = candidate
                    break
        if paid is None:
            print("unknown bolt11 invoice", file=sys.stderr)
            return 1
        pays.append({"label": label, "bolt11": bolt11, "status": "complete", "amount_msat": paid["amount_msat"], "settled_in": str(paid_path)})
        save(path, state)
        json.dump({"status": "complete", "amount_msat": paid["amount_msat"]}, sys.stdout)
        return 0
    print(f"unsupported lightning method: {method}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
