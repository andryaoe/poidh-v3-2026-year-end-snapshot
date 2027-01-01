#!/usr/bin/env python3
"""Fetch every log emitted by the poidh v3 core + NFT contracts, from
deployment through the 2026 year-end snapshot cutoff blocks.

Raw logs are cached chunk-by-chunk under cache/ (gitignored) so the fetch is
resumable, then merged into data/raw_logs_<chain>_<core|nft>.json.gz.

Only public, key-less RPC endpoints are used. Each chain lists several
endpoints; chunk sizes respect each provider's documented free-tier
eth_getLogs range limit (Arbitrum official 10,000,000 blocks, Base
Tenderly gateway 10,000 (3 workers; higher parallelism triggers its
rate limiter) with publicnode fallback, Mainnet
nownodes public endpoint in 250,000-block
chunks with mevblocker 10,000 / Tenderly gateway 1,500 fallbacks).

Deployment blocks are found by binary search over eth_getCode on archive
endpoints (code empty -> non-empty). Arbitrum archive getCode is not
available on the key-less endpoints we tested, so Arbitrum scanning starts
at block 400,000,000 (well before the v3 repo/deployment in Jan 2026);
completeness there is proven in build_dataset.py by bounty/claim ID
contiguity against the on-chain counters at the cutoff block.
"""
import gzip
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "cache")
DATA = os.path.join(ROOT, "data")

CUTOFF_TS = 1798804799  # 2027-01-01 11:59:59 UTC == 2026-12-31 23:59:59 UTC-12

CHAINS = {
    "mainnet": {
        "core": "0xe731dfadbff20542e10d09d26fc71445c70d4232",
        "nft": "0x9c5f45d5e1382e4058d334d93c6c01442012a4d9",
        "cutoff": 26757269,
        "search_low": 24000000,  # eth_getCode verified empty here
        "logs_rpcs": [("https://public-eth.nownodes.io", 250000),
                      ("https://rpc.mevblocker.io", 10000),
                      ("https://mainnet.gateway.tenderly.co", 1500)],
        "archive_rpcs": ["https://cloudflare-eth.com",
                         "https://eth.drpc.org",
                         "https://eth-mainnet.public.blastapi.io"],
    },
    "arbitrum": {
        "core": "0x5555fa783936c260f77385b4e153b9725fef1719",
        "nft": "0x27e117cc9a8da363442e7bd0618939e3eeeacf6a",
        "cutoff": 538643417,
        "search_low": 400000000,  # scan start; no key-less archive getCode
        "logs_rpcs": [("https://arb1.arbitrum.io/rpc", 10000000)],
        "archive_rpcs": ["https://arbitrum-one.public.blastapi.io"],
    },
    "base": {
        "core": "0x5555fa783936c260f77385b4e153b9725fef1719",
        "nft": "0x27e117cc9a8da363442e7bd0618939e3eeeacf6a",
        "cutoff": 78072121,
        "search_low": 40000000,  # eth_getCode verified empty here
        # Nodeflare's public endpoint is pruned (earliest block 64,500,000
        # when tested) but fast; it serves the tail so Tenderly only has to
        # serve the archive range. Tuple = (url, max_span, min_block).
        "logs_rpcs": [("https://rpc.nodeflare.app/base/public", 100000, 64500000),
                      # Alchemy public endpoint: 100-block getLogs limit, but
                      # accepts JSON-RPC batches; 100 sub-requests cover one
                      # 10,000-block chunk. 4th element marks batch mode.
                      ("https://base-mainnet.g.alchemy.com/public", 10000, 0, "batch"),
                      ("https://base.gateway.tenderly.co", 10000),
                      ("https://base-rpc.publicnode.com", 50000)],
        "workers": 4,
        "chunk_span": 10000,
        "archive_rpcs": ["https://base.drpc.org",
                         "https://base-mainnet.public.blastapi.io",
                         "https://mainnet.base.org"],
    },
}


def rpc(url, method, params, timeout=90):
    r = requests.post(url, json={"jsonrpc": "2.0", "id": 1,
                                 "method": method, "params": params},
                      timeout=timeout)
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(f"{url} {method}: {j['error']}")
    return j["result"]


def rpc_any(urls, method, params):
    last = None
    for url in urls:
        for attempt in range(3):
            try:
                return rpc(url, method, params)
            except Exception as e:  # noqa: BLE001 - try next endpoint
                last = e
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"all RPCs failed for {method}: {last}")


def get_code_len(urls, addr, block):
    code = rpc_any(urls, "eth_getCode", [addr, hex(block)])
    return (len(code) - 2) // 2


def find_deployment(chain, cfg):
    """First block where the core contract has code, or None if the
    archive endpoints cannot answer historical getCode."""
    lo, hi = cfg["search_low"], cfg["cutoff"]
    try:
        if get_code_len(cfg["archive_rpcs"], cfg["core"], lo) > 0:
            raise RuntimeError(f"{chain}: code already present at search_low {lo}")
        if get_code_len(cfg["archive_rpcs"], cfg["core"], hi) == 0:
            raise RuntimeError(f"{chain}: no code at cutoff?!")
    except RuntimeError as e:
        if "already present" in str(e) or "no code" in str(e):
            raise
        print(f"[{chain}] deployment binary search unavailable: {e}")
        return None
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if get_code_len(cfg["archive_rpcs"], cfg["core"], mid) > 0:
            hi = mid
        else:
            lo = mid
    print(f"[{chain}] core deployment block: {hi}")
    return hi


def fetch_chunk_batch(url, addr, start, end, sub_span=100):
    """Fetch a chunk via JSON-RPC batch of sub_span-sized eth_getLogs
    sub-requests (for endpoints with a tiny per-request range limit that
    accept batches). Retries only the sub-ranges that error."""
    pending = [(s, min(s + sub_span - 1, end))
               for s in range(start, end + 1, sub_span)]
    logs = []
    for attempt in range(10):
        if not pending:
            return logs
        payload = [{"jsonrpc": "2.0", "id": i, "method": "eth_getLogs",
                    "params": [{"address": addr, "fromBlock": hex(s),
                                "toBlock": hex(e)}]}
                   for i, (s, e) in enumerate(pending)]
        r = requests.post(url, json=payload, timeout=120)
        r.raise_for_status()
        resp = r.json()
        if isinstance(resp, dict):
            resp = [resp]
        by_id = {item.get("id"): item for item in resp}
        still = []
        for i, rng in enumerate(pending):
            item = by_id.get(i, {})
            if "result" in item:
                logs.extend(item["result"])
            else:
                still.append(rng)
        pending = still
        if pending:
            time.sleep(min(20, 2 * (attempt + 1)))
    raise RuntimeError(f"batch fetch {start}-{end}: {len(pending)} sub-ranges failed")


def fetch_chunk(chain, kind, addr, start, end, rpcs):
    """Fetch one chunk with retries across endpoints; cache to disk."""
    path = os.path.join(CACHE, chain, kind, f"{start}-{end}.json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    last = None
    for attempt in range(12):
        entry = rpcs[attempt % len(rpcs)]
        url, max_span = entry[0], entry[1]
        min_block = entry[2] if len(entry) > 2 else 0
        if start < min_block:
            continue  # pruned endpoint cannot serve this range
        if end - start + 1 > max_span and len(rpcs) > 1:
            continue  # this endpoint cannot serve a chunk this large
        try:
            if len(entry) > 3 and entry[3] == "batch":
                logs = fetch_chunk_batch(url, addr, start, end)
            else:
                logs = rpc(url, "eth_getLogs",
                           [{"address": addr, "fromBlock": hex(start),
                             "toBlock": hex(end)}])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(logs, f)
            return logs
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(min(30, 2 ** attempt))
    raise RuntimeError(f"{chain}/{kind} chunk {start}-{end} failed: {last}")


def fetch_contract(chain, cfg, kind, start):
    addr, cutoff = cfg[kind], cfg["cutoff"]
    span = cfg.get("chunk_span", cfg["logs_rpcs"][0][1])
    chunks = [(s, min(s + span - 1, cutoff))
              for s in range(start, cutoff + 1, span)]
    # If a pruned-but-fast endpoint serves only the tail (min_block set),
    # interleave tail chunks with archive chunks so both providers work
    # concurrently instead of the tail queueing behind the archive range.
    min_blocks = [e[2] for e in cfg["logs_rpcs"] if len(e) > 2]
    if min_blocks:
        threshold = min(min_blocks)
        head = [c for c in chunks if c[0] < threshold]
        tail = [c for c in chunks if c[0] >= threshold]
        merged, hi, ti = [], 0, 0
        while hi < len(head) or ti < len(tail):
            merged.extend(head[hi:hi + 2])
            hi += 2
            if ti < len(tail):
                merged.append(tail[ti])
                ti += 1
        chunks = merged
    print(f"[{chain}/{kind}] {addr} blocks {start}..{cutoff} "
          f"in {len(chunks)} chunks of <={span}")
    all_logs = []
    done = 0
    with ThreadPoolExecutor(max_workers=cfg.get("workers", 6)) as ex:
        futs = {ex.submit(fetch_chunk, chain, kind, addr, s, e,
                          cfg["logs_rpcs"]): (s, e) for s, e in chunks}
        for fut in as_completed(futs):
            all_logs.extend(fut.result())
            done += 1
            if done % 50 == 0 or done == len(chunks):
                print(f"[{chain}/{kind}] {done}/{len(chunks)} chunks, "
                      f"{len(all_logs)} logs so far", flush=True)
    # Dedupe + sort by (block, tx index, log index)
    seen, logs = set(), []
    for log in all_logs:
        key = (log["blockNumber"], log["transactionHash"], log["logIndex"])
        if key not in seen:
            seen.add(key)
            logs.append(log)
    logs.sort(key=lambda l: (int(l["blockNumber"], 16),
                             int(l["transactionIndex"], 16),
                             int(l["logIndex"], 16)))
    assert all(int(l["blockNumber"], 16) <= cutoff for l in logs)
    assert all(l["address"].lower() == addr for l in logs)
    assert not any(l.get("removed") for l in logs)
    os.makedirs(DATA, exist_ok=True)
    out = os.path.join(DATA, f"raw_logs_{chain}_{kind}.json.gz")
    with gzip.open(out, "wt") as f:
        json.dump(logs, f)
    print(f"[{chain}/{kind}] {len(logs)} logs -> {out}")
    return logs


def main():
    meta = {"cutoff_timestamp": CUTOFF_TS, "chains": {}}
    for chain, cfg in CHAINS.items():
        # Verify the cutoff block timestamp on-chain.
        blk = rpc_any(cfg["archive_rpcs"] + [e[0] for e in cfg["logs_rpcs"]],
                      "eth_getBlockByNumber", [hex(cfg["cutoff"]), False])
        ts = int(blk["timestamp"], 16)
        assert ts == CUTOFF_TS, f"{chain} cutoff ts {ts} != {CUTOFF_TS}"
        deploy = find_deployment(chain, cfg)
        # NFT is deployed immediately before the core (predicted address),
        # so start a little before core deployment to cover both.
        start = max(cfg["search_low"], deploy - 5000) if deploy \
            else cfg["search_low"]
        meta["chains"][chain] = {
            "core": cfg["core"], "nft": cfg["nft"],
            "cutoff_block": cfg["cutoff"], "cutoff_timestamp": ts,
            "core_deployment_block": deploy, "scan_start_block": start,
        }
        for kind in ("core", "nft"):
            fetch_contract(chain, cfg, kind, start)
    with open(os.path.join(DATA, "snapshot_meta.json"), "w") as f:
        json.dump(meta, f, indent=2)
    print(json.dumps(meta, indent=2))


if __name__ == "__main__":
    sys.exit(main())
