#!/usr/bin/env python3
"""Build the poidh v3 2026 year-end snapshot CSV from raw contract logs.

Definitions (per the bounty brief):
- eth_paid: for bounties completed (ClaimAccepted) at/before the cutoff
  block, each contributor's net contribution still in the pot at acceptance
  = creator's BountyCreated.amount + BountyJoined amounts
    - WithdrawFromOpenBounty amounts (all before acceptance).
  Refunded/cancelled/unfinished bounties contribute nothing.
- eth_earned: ClaimAccepted.bountyAmount (gross, before the 2.5% fee)
  credited to claimIssuer at acceptance.
- nfts_held: ERC721 ownership replayed from Transfer events through the
  cutoff block. NFTs still in the core contract (escrow) are reported
  separately and excluded from the user CSV.

All arithmetic is in wei (Python int). Every reconciliation in the brief is
asserted; the script exits non-zero if any check fails.
"""
import csv
import gzip
import json
import os
import sys
from collections import Counter, defaultdict

from Crypto.Hash import keccak

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
ZERO = "0x" + "0" * 40

CHAINS = {
    "mainnet": {"core": "0xe731dfadbff20542e10d09d26fc71445c70d4232",
                "nft": "0x9c5f45d5e1382e4058d334d93c6c01442012a4d9",
                "cutoff": 26757269},
    "arbitrum": {"core": "0x5555fa783936c260f77385b4e153b9725fef1719",
                 "nft": "0x27e117cc9a8da363442e7bd0618939e3eeeacf6a",
                 "cutoff": 538643417},
    "base": {"core": "0x5555fa783936c260f77385b4e153b9725fef1719",
             "nft": "0x27e117cc9a8da363442e7bd0618939e3eeeacf6a",
             "cutoff": 78072121},
}
CHAIN_ORDER = ["mainnet", "arbitrum", "base"]

SIGNATURES = {
    "BountyCreated": "BountyCreated(uint256,address,string,string,uint256,uint256,bool,uint256)",
    "ClaimCreated": "ClaimCreated(uint256,address,uint256,address,string,string,uint256,string,uint256)",
    "ClaimAccepted": "ClaimAccepted(uint256,uint256,address,address,uint256,uint256,uint256,uint256)",
    "BountyJoined": "BountyJoined(uint256,address,uint256,uint256,uint256)",
    "BountyCancelled": "BountyCancelled(uint256,address,uint256,uint256)",
    "WithdrawFromOpenBounty": "WithdrawFromOpenBounty(uint256,address,uint256,uint256,uint256)",
    "RefundClaimed": "RefundClaimed(uint256,address,uint256,uint256)",
    "VotingStarted": "VotingStarted(uint256,uint256,uint256,uint256,uint256)",
    "VoteCast": "VoteCast(address,uint256,uint256,bool,uint256,uint256)",
    "VotingResolved": "VotingResolved(uint256,uint256,bool,uint256,uint256,uint256)",
    "Withdrawal": "Withdrawal(address,uint256)",
    "WithdrawalTo": "WithdrawalTo(address,address,uint256)",
    "Transfer": "Transfer(address,address,uint256)",
    "Approval": "Approval(address,address,uint256)",
    "ApprovalForAll": "ApprovalForAll(address,address,bool)",
    "MetadataUpdate": "MetadataUpdate(uint256)",
}


def topic(sig):
    k = keccak.new(digest_bits=256)
    k.update(sig.encode())
    return "0x" + k.hexdigest()


TOPICS = {topic(sig): name for name, sig in SIGNATURES.items()}


def words(data):
    h = data[2:] if data.startswith("0x") else data
    return [int(h[i:i + 64] or "0", 16) for i in range(0, len(h), 64)]


def addr_from_topic(t):
    return "0x" + t[-40:].lower()


def load_logs(chain, kind):
    path = os.path.join(DATA, f"raw_logs_{chain}_{kind}.json.gz")
    if os.path.exists(path):
        with gzip.open(path, "rt") as f:
            return json.load(f)
    # Repo copies are base64-encoded (text-only push); decode transparently.
    # The largest file is split into .b64.partNN chunks.
    import base64
    import glob
    import io
    if os.path.exists(path + ".b64"):
        with open(path + ".b64", "rb") as f:
            encoded = f.read()
    else:
        encoded = b"".join(open(p, "rb").read()
                            for p in sorted(glob.glob(path + ".b64.part*")))
    raw = base64.b64decode(encoded)
    with gzip.open(io.BytesIO(raw), "rt") as f:
        return json.load(f)


def process_chain(chain):
    cfg = CHAINS[chain]
    core_logs = load_logs(chain, "core")
    nft_logs = load_logs(chain, "nft")
    checks = []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            raise AssertionError(f"[{chain}] CHECK FAILED: {name} {detail}")

    event_counts = Counter(TOPICS.get(l["topics"][0], "UNKNOWN:" + l["topics"][0])
                           for l in core_logs)
    nft_event_counts = Counter(TOPICS.get(l["topics"][0], "UNKNOWN:" + l["topics"][0])
                               for l in nft_logs)
    check("all core log topics recognised",
          not any(k.startswith("UNKNOWN") for k in event_counts),
          str(dict(event_counts)))
    check("all NFT log topics recognised",
          not any(k.startswith("UNKNOWN") for k in nft_event_counts),
          str(dict(nft_event_counts)))

    bounties = {}          # id -> dict(issuer, amount, is_open, cancelled, completed)
    claims = {}            # id -> dict(issuer, bounty_id)
    contributions = defaultdict(lambda: defaultdict(int))  # bounty -> wallet -> wei net
    pot = defaultdict(int)  # bounty -> current pot wei (replay)
    paid = defaultdict(int)     # wallet -> wei
    earned = defaultdict(int)   # wallet -> wei
    completed = {}              # bounty_id -> acceptance info
    total_fees = 0

    for log in core_logs:
        name = TOPICS[log["topics"][0]]
        t = log["topics"]
        w = words(log["data"])
        block = int(log["blockNumber"], 16)
        assert block <= cfg["cutoff"]
        if name == "BountyCreated":
            bid, issuer = int(t[1], 16), addr_from_topic(t[2])
            amount, is_open = w[2], bool(w[4])
            check(f"bounty {bid} created once", bid not in bounties)
            bounties[bid] = {"issuer": issuer, "amount": amount,
                             "is_open": is_open, "cancelled": False,
                             "created_block": block}
            contributions[bid][issuer] += amount
            pot[bid] += amount
        elif name == "BountyJoined":
            bid, who, amount, latest = int(t[1], 16), addr_from_topic(t[2]), w[0], w[1]
            check(f"join bounty {bid} exists & not issuer",
                  bid in bounties and who != bounties[bid]["issuer"])
            contributions[bid][who] += amount
            pot[bid] += amount
            check(f"join pot replay bounty {bid}", pot[bid] == latest,
                  f"replay {pot[bid]} != event latestBountyBalance {latest}")
        elif name == "WithdrawFromOpenBounty":
            bid, who, amount, latest = int(t[1], 16), addr_from_topic(t[2]), w[0], w[1]
            check(f"withdraw <= contribution bounty {bid}",
                  contributions[bid][who] >= amount)
            contributions[bid][who] -= amount
            pot[bid] -= amount
            check(f"withdraw pot replay bounty {bid}", pot[bid] == latest,
                  f"replay {pot[bid]} != event latestBountyAmount {latest}")
        elif name == "ClaimCreated":
            cid, issuer, bid = int(t[1], 16), addr_from_topic(t[2]), int(t[3], 16)
            check(f"claim {cid} created once, bounty exists",
                  cid not in claims and bid in bounties)
            claims[cid] = {"issuer": issuer, "bounty_id": bid,
                           "created_block": block}
        elif name == "ClaimAccepted":
            bid, cid, winner = int(t[1], 16), int(t[2], 16), addr_from_topic(t[3])
            gross, payout, fee = w[1], w[2], w[3]
            check(f"bounty {bid} completed once, not cancelled",
                  bid in bounties and bid not in completed
                  and not bounties[bid]["cancelled"])
            check(f"accepted claim {cid} belongs to bounty {bid} & winner",
                  cid in claims and claims[cid]["bounty_id"] == bid
                  and claims[cid]["issuer"] == winner)
            check(f"bounty {bid} payout+fee == gross", payout + fee == gross)
            check(f"bounty {bid} fee == floor(2.5% gross)",
                  fee == gross * 250 // 10000, f"fee {fee} gross {gross}")
            check(f"bounty {bid} gross == replayed pot", pot[bid] == gross,
                  f"pot {pot[bid]} != gross {gross}")
            contrib = {a: v for a, v in contributions[bid].items() if v > 0}
            check(f"bounty {bid} contributions sum to gross",
                  sum(contrib.values()) == gross)
            check(f"bounty {bid} no negative contributions",
                  all(v >= 0 for v in contributions[bid].values()))
            for wallet, wei in contrib.items():
                paid[wallet] += wei
            earned[winner] += gross
            total_fees += fee
            completed[bid] = {"claim_id": cid, "winner": winner,
                              "gross_wei": gross, "payout_wei": payout,
                              "fee_wei": fee, "block": block,
                              "contributors": {a: v for a, v in
                                               sorted(contrib.items())}}
            pot[bid] = 0
        elif name == "BountyCancelled":
            bid = int(t[1], 16)
            check(f"cancel bounty {bid} exists, not completed",
                  bid in bounties and bid not in completed)
            bounties[bid]["cancelled"] = True
        # VotingStarted/VoteCast/VotingResolved/RefundClaimed/Withdrawal*:
        # no effect on paid/earned definitions; counted above.

    # --- NFT ownership replay ---
    owner = {}       # token_id -> owner
    minted = []
    burned = 0
    for log in nft_logs:
        if TOPICS[log["topics"][0]] != "Transfer":
            continue
        frm, to = addr_from_topic(log["topics"][1]), addr_from_topic(log["topics"][2])
        token = int(log["topics"][3], 16)
        if frm == ZERO:
            check(f"token {token} minted once", token not in owner)
            minted.append(token)
        else:
            check(f"token {token} transfer from current owner",
                  owner.get(token) == frm,
                  f"owner {owner.get(token)} != from {frm}")
        if to == ZERO:
            burned += 1
            del owner[token]
        else:
            owner[token] = to

    check("minted token ids == claim ids", sorted(minted) == sorted(claims),
          f"minted {len(minted)} claims {len(claims)}")
    if claims:
        cids = sorted(claims)
        check("claim ids contiguous",
              cids == list(range(cids[0], cids[-1] + 1)),
              f"first {cids[0]} last {cids[-1]} count {len(cids)}")
    if bounties:
        bids = sorted(bounties)
        check("bounty ids contiguous from 0",
              bids == list(range(0, bids[-1] + 1)),
              f"last {bids[-1]} count {len(bids)}")

    escrow = sum(1 for o in owner.values() if o == cfg["core"])
    nft_contract_held = sum(1 for o in owner.values() if o == cfg["nft"])
    held = Counter(o for o in owner.values()
                   if o not in (cfg["core"], cfg["nft"]))
    check("minted == user-held + escrow + nft-contract-held + burned",
          len(minted) == sum(held.values()) + escrow + nft_contract_held + burned,
          f"{len(minted)} vs {sum(held.values())}+{escrow}+{nft_contract_held}+{burned}")
    check("total paid == total earned (wei)",
          sum(paid.values()) == sum(earned.values()),
          f"{sum(paid.values())} vs {sum(earned.values())}")

    wallets = set(paid) | set(earned) | set(held)
    summary = {
        "chain": chain,
        "core": cfg["core"], "nft": cfg["nft"], "cutoff_block": cfg["cutoff"],
        "core_logs": len(core_logs), "nft_logs": len(nft_logs),
        "core_event_counts": dict(sorted(event_counts.items())),
        "nft_event_counts": dict(sorted(nft_event_counts.items())),
        "total_bounties_created": len(bounties),
        "total_bounties_completed": len(completed),
        "total_bounties_cancelled": sum(1 for b in bounties.values() if b["cancelled"]),
        "total_claims_created": len(claims),
        "first_claim_id": min(claims) if claims else None,
        "last_claim_id": max(claims) if claims else None,
        "total_gross_eth_paid_wei": str(sum(paid.values())),
        "total_gross_eth_earned_wei": str(sum(earned.values())),
        "total_protocol_fees_wei": str(total_fees),
        "total_nfts_minted": len(minted),
        "total_nfts_held_by_user_wallets": sum(held.values()),
        "total_nfts_held_in_protocol_escrow": escrow,
        "total_nfts_held_by_nft_contract": nft_contract_held,
        "total_nfts_burned": burned,
        "unique_wallets_nonzero": len(wallets),
        "checks_passed": len(checks),
    }
    return {"paid": dict(paid), "earned": dict(earned),
            "held": dict(held), "summary": summary,
            "completed": completed, "owner": owner}


def wei_to_eth(wei):
    """Exact decimal ETH string, full precision, no exponent."""
    if wei == 0:
        return "0"
    whole, frac = divmod(wei, 10 ** 18)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:018d}".rstrip("0")


def main():
    results = {c: process_chain(c) for c in CHAIN_ORDER}

    rows = {}
    for chain in CHAIN_ORDER:
        r = results[chain]
        for wallet in set(r["paid"]) | set(r["earned"]) | set(r["held"]):
            row = rows.setdefault(wallet, {c: [0, 0, 0] for c in CHAIN_ORDER})
            row[chain] = [r["paid"].get(wallet, 0), r["earned"].get(wallet, 0),
                          r["held"].get(wallet, 0)]

    def sort_key(item):
        wallet, per = item
        return (-sum(per[c][1] for c in CHAIN_ORDER),
                -sum(per[c][0] for c in CHAIN_ORDER),
                -sum(per[c][2] for c in CHAIN_ORDER), wallet)

    ordered = sorted(rows.items(), key=sort_key)
    csv_path = os.path.join(DATA, "poidh_v3_2026_year_end_snapshot.csv")
    with open(csv_path, "w", newline="") as f:
        wr = csv.writer(f, lineterminator="\n")
        wr.writerow(["wallet_address",
                     "eth_paid_mainnet", "eth_paid_arbitrum", "eth_paid_base",
                     "eth_paid_total",
                     "eth_earned_mainnet", "eth_earned_arbitrum",
                     "eth_earned_base", "eth_earned_total",
                     "nfts_held_mainnet", "nfts_held_arbitrum",
                     "nfts_held_base", "nfts_held_total"])
        for wallet, per in ordered:
            paid = [per[c][0] for c in CHAIN_ORDER]
            earned = [per[c][1] for c in CHAIN_ORDER]
            held = [per[c][2] for c in CHAIN_ORDER]
            wr.writerow([wallet]
                        + [wei_to_eth(v) for v in paid + [sum(paid)]]
                        + [wei_to_eth(v) for v in earned + [sum(earned)]]
                        + held + [sum(held)])

    combined = {
        "total_bounties_created": sum(results[c]["summary"]["total_bounties_created"] for c in CHAIN_ORDER),
        "total_bounties_completed": sum(results[c]["summary"]["total_bounties_completed"] for c in CHAIN_ORDER),
        "total_claims_created": sum(results[c]["summary"]["total_claims_created"] for c in CHAIN_ORDER),
        "total_gross_eth_paid_wei": str(sum(int(results[c]["summary"]["total_gross_eth_paid_wei"]) for c in CHAIN_ORDER)),
        "total_gross_eth_earned_wei": str(sum(int(results[c]["summary"]["total_gross_eth_earned_wei"]) for c in CHAIN_ORDER)),
        "total_protocol_fees_wei": str(sum(int(results[c]["summary"]["total_protocol_fees_wei"]) for c in CHAIN_ORDER)),
        "total_nfts_minted": sum(results[c]["summary"]["total_nfts_minted"] for c in CHAIN_ORDER),
        "total_nfts_held_by_user_wallets": sum(results[c]["summary"]["total_nfts_held_by_user_wallets"] for c in CHAIN_ORDER),
        "total_nfts_held_in_protocol_escrow": sum(results[c]["summary"]["total_nfts_held_in_protocol_escrow"] for c in CHAIN_ORDER),
        "total_nfts_burned": sum(results[c]["summary"]["total_nfts_burned"] for c in CHAIN_ORDER),
        "unique_wallets_nonzero": len(rows),
        "csv_rows": len(ordered),
    }
    for k in ("total_gross_eth_paid_wei", "total_gross_eth_earned_wei",
              "total_protocol_fees_wei"):
        combined[k.replace("_wei", "_eth")] = wei_to_eth(int(combined[k]))
    assert combined["total_gross_eth_paid_wei"] == combined["total_gross_eth_earned_wei"]

    summary = {"chains": {c: results[c]["summary"] for c in CHAIN_ORDER},
               "combined": combined}
    for c in CHAIN_ORDER:
        s = summary["chains"][c]
        for k in ("total_gross_eth_paid_wei", "total_gross_eth_earned_wei",
                  "total_protocol_fees_wei"):
            s[k.replace("_wei", "_eth")] = wei_to_eth(int(s[k]))
    with open(os.path.join(DATA, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)

    # Per-bounty audit trail for completed bounties.
    with open(os.path.join(DATA, "completed_bounties.json"), "w") as f:
        json.dump({c: results[c]["completed"] for c in CHAIN_ORDER}, f,
                  indent=2, sort_keys=True)

    print(json.dumps(summary, indent=2))
    print(f"\nCSV: {csv_path} ({len(ordered)} rows)")


if __name__ == "__main__":
    sys.exit(main())
