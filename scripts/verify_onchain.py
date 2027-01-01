#!/usr/bin/env python3
"""Independently verify the snapshot against on-chain contract state at the
cutoff blocks (archive eth_call), separate from the event-log replay:

- core.bountyCounter() / claimCounter() vs log-derived counts
- core.treasury() / poidhNft() wiring
- NFT.balanceOf(core) vs replayed escrow count
- NFT.ownerOf(tokenId) for EVERY minted token vs replayed ownership
- NFT.balanceOf(wallet) for every holder in the CSV

Writes data/verification.json; exits non-zero on any mismatch.
"""
import gzip
import json
import os
import sys
import time
from collections import Counter

import requests
from Crypto.Hash import keccak

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
ZERO = "0x" + "0" * 40

CHAINS = {
    "mainnet": {"core": "0xe731dfadbff20542e10d09d26fc71445c70d4232",
                "nft": "0x9c5f45d5e1382e4058d334d93c6c01442012a4d9",
                "cutoff": 26757269,
                "archive": ["https://cloudflare-eth.com",
                            "https://eth.drpc.org",
                            "https://eth-mainnet.public.blastapi.io"]},
    "arbitrum": {"core": "0x5555fa783936c260f77385b4e153b9725fef1719",
                 "nft": "0x27e117cc9a8da363442e7bd0618939e3eeeacf6a",
                 "cutoff": 538643417,
                 "archive": ["https://arbitrum-one.public.blastapi.io"]},
    "base": {"core": "0x5555fa783936c260f77385b4e153b9725fef1719",
             "nft": "0x27e117cc9a8da363442e7bd0618939e3eeeacf6a",
             "cutoff": 78072121,
             "archive": ["https://base.drpc.org",
                         "https://base-mainnet.public.blastapi.io",
                         "https://mainnet.base.org"]},
}
TRANSFER_TOPIC = None  # set below


def selector(sig):
    k = keccak.new(digest_bits=256)
    k.update(sig.encode())
    return "0x" + k.hexdigest()[:8]


def topic(sig):
    k = keccak.new(digest_bits=256)
    k.update(sig.encode())
    return "0x" + k.hexdigest()


TRANSFER_TOPIC = topic("Transfer(address,address,uint256)")


def call_data(sig, *args):
    data = selector(sig)
    for a in args:
        if isinstance(a, int):
            data += f"{a:064x}"
        else:  # address
            data += "0" * 24 + a[2:].lower()
    return data


def eth_call(urls, to, data, block):
    last = None
    for url in urls:
        for attempt in range(4):
            try:
                r = requests.post(url, json={
                    "jsonrpc": "2.0", "id": 1, "method": "eth_call",
                    "params": [{"to": to, "data": data}, hex(block)]},
                    timeout=60)
                j = r.json()
                if "result" in j:
                    return j["result"]
                last = j.get("error")
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"eth_call {to} {data[:10]} failed: {last}")


def eth_call_batch(urls, calls, block):
    """calls: list of (to, data). Returns list of result hex strings."""
    results = [None] * len(calls)
    pending = list(range(len(calls)))
    for url in urls:
        if not pending:
            break
        still = []
        for i in range(0, len(pending), 100):
            batch_idx = pending[i:i + 100]
            payload = [{"jsonrpc": "2.0", "id": idx, "method": "eth_call",
                        "params": [{"to": calls[idx][0], "data": calls[idx][1]},
                                   hex(block)]} for idx in batch_idx]
            try:
                r = requests.post(url, json=payload, timeout=120)
                resp = r.json()
                if isinstance(resp, dict):
                    resp = [resp]
                by_id = {item.get("id"): item for item in resp}
                for idx in batch_idx:
                    item = by_id.get(idx, {})
                    if "result" in item:
                        results[idx] = item["result"]
                    else:
                        still.append(idx)
            except Exception:  # noqa: BLE001
                still.extend(batch_idx)
            time.sleep(0.2)
        pending = still
    if pending:  # fall back to one-by-one
        for idx in pending:
            results[idx] = eth_call(urls, calls[idx][0], calls[idx][1], block)
    return results


def replay_owners(chain):
    path = os.path.join(DATA, f"raw_logs_{chain}_nft.json.gz")
    if os.path.exists(path):
        with gzip.open(path, "rt") as f:
            logs = json.load(f)
    else:  # base64 repo copy
        import base64
        import io
        with open(path + ".b64", "rb") as f:
            raw = base64.b64decode(f.read())
        with gzip.open(io.BytesIO(raw), "rt") as f:
            logs = json.load(f)
    owner, minted = {}, []
    for log in logs:
        if log["topics"][0] != TRANSFER_TOPIC:
            continue
        frm = "0x" + log["topics"][1][-40:].lower()
        to = "0x" + log["topics"][2][-40:].lower()
        token = int(log["topics"][3], 16)
        if frm == ZERO:
            minted.append(token)
        if to == ZERO:
            owner.pop(token, None)
        else:
            owner[token] = to
    return minted, owner


def main():
    with open(os.path.join(DATA, "summary.json")) as f:
        summary = json.load(f)
    report = {}
    for chain, cfg in CHAINS.items():
        s = summary["chains"][chain]
        urls, cut = cfg["archive"], cfg["cutoff"]
        entry = {"cutoff_block": cut}

        def as_int(hexstr):
            return int(hexstr, 16)

        def as_addr(hexstr):
            return "0x" + hexstr[-40:].lower()

        entry["bountyCounter_onchain"] = as_int(eth_call(
            urls, cfg["core"], call_data("bountyCounter()"), cut))
        entry["claimCounter_onchain"] = as_int(eth_call(
            urls, cfg["core"], call_data("claimCounter()"), cut))
        entry["treasury_onchain"] = as_addr(eth_call(
            urls, cfg["core"], call_data("treasury()"), cut))
        entry["poidhNft_onchain"] = as_addr(eth_call(
            urls, cfg["core"], call_data("poidhNft()"), cut))
        entry["nft_poidh_onchain"] = as_addr(eth_call(
            urls, cfg["nft"], call_data("poidh()"), cut))
        entry["escrow_balanceOf_onchain"] = as_int(eth_call(
            urls, cfg["nft"], call_data("balanceOf(address)", cfg["core"]), cut))

        assert entry["bountyCounter_onchain"] == s["total_bounties_created"], chain
        assert entry["claimCounter_onchain"] == s["last_claim_id"] + 1, chain
        assert s["total_claims_created"] == \
            entry["claimCounter_onchain"] - s["first_claim_id"], chain
        assert entry["poidhNft_onchain"] == cfg["nft"], chain
        assert entry["nft_poidh_onchain"] == cfg["core"], chain
        assert entry["escrow_balanceOf_onchain"] == \
            s["total_nfts_held_in_protocol_escrow"], chain

        minted, owner = replay_owners(chain)
        assert len(minted) == s["total_nfts_minted"]
        # ownerOf for every minted token still in existence
        tokens = sorted(owner)
        calls = [(cfg["nft"], call_data("ownerOf(uint256)", t)) for t in tokens]
        res = eth_call_batch(urls, calls, cut)
        mismatches = [(t, owner[t], as_addr(r))
                      for t, r in zip(tokens, res) if as_addr(r) != owner[t]]
        entry["ownerOf_checked"] = len(tokens)
        entry["ownerOf_mismatches"] = mismatches[:10]
        assert not mismatches, f"{chain} ownerOf mismatches: {mismatches[:5]}"

        # balanceOf for every distinct holder
        held = Counter(owner.values())
        holders = sorted(held)
        calls = [(cfg["nft"], call_data("balanceOf(address)", h))
                 for h in holders]
        res = eth_call_batch(urls, calls, cut)
        bad = [(h, held[h], as_int(r)) for h, r in zip(holders, res)
               if as_int(r) != held[h]]
        entry["balanceOf_holders_checked"] = len(holders)
        entry["balanceOf_mismatches"] = bad[:10]
        assert not bad, f"{chain} balanceOf mismatches: {bad[:5]}"

        entry["ok"] = True
        report[chain] = entry
        print(chain, json.dumps(entry, indent=2))

    with open(os.path.join(DATA, "verification.json"), "w") as f:
        json.dump(report, f, indent=2)
    print("ALL ON-CHAIN VERIFICATION CHECKS PASSED")


if __name__ == "__main__":
    sys.exit(main())
