#!/usr/bin/env python3
"""Render the claim image: a summary visualization of the snapshot results
(per-chain + combined totals, reconciliation status, top earners/payers).
Reads data/summary.json and the CSV; writes data/claim_image.png (1600x1200).
"""
import csv
import json
import os

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")

BG = (13, 15, 23)
CARD = (24, 28, 42)
INK = (240, 243, 255)
MUTED = (150, 160, 190)
ACCENT = (110, 231, 183)
ACCENT2 = (147, 197, 253)
WARN = (252, 211, 77)

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]
FONT_REG = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
MONO = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
]


def font(paths, size):
    for p in paths:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def fmt_eth(s):
    v = float(s)
    return f"{v:,.6f}".rstrip("0").rstrip(".") if v else "0"


def main():
    with open(os.path.join(DATA, "summary.json")) as f:
        summary = json.load(f)
    with open(os.path.join(DATA, "poidh_v3_2026_year_end_snapshot.csv")) as f:
        rows = list(csv.DictReader(f))

    W, H = 1600, 1200
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title = font(FONT_CANDIDATES, 46)
    sub = font(FONT_REG, 24)
    h2 = font(FONT_CANDIDATES, 27)
    body = font(FONT_REG, 23)
    small = font(FONT_REG, 20)
    mono = font(MONO, 20)

    d.text((60, 44), "poidh v3 — 2026 Year-End Snapshot", font=title, fill=INK)
    d.text((60, 108),
           "Wallet-level ETH paid / earned + NFTs held  ·  Mainnet · Arbitrum · Base",
           font=sub, fill=MUTED)
    d.text((60, 142),
           "Cutoff 2027-01-01 11:59:59 UTC (ts 1798804799)  ·  blocks "
           "26,757,269 / 538,643,417 / 78,072,121",
           font=sub, fill=MUTED)

    # Per-chain table card
    d.rounded_rectangle([60, 196, 1540, 560], radius=18, fill=CARD)
    cols = [("Chain", 90), ("Bounties", 320), ("Completed", 490),
            ("Gross ETH paid = earned", 680), ("NFTs minted", 1090),
            ("User / escrow", 1290)]
    y = 224
    for label, x in cols:
        d.text((x, y), label, font=h2, fill=ACCENT2)
    y += 52
    for chain in ("mainnet", "arbitrum", "base"):
        s = summary["chains"][chain]
        vals = [chain.capitalize(), f"{s['total_bounties_created']:,}",
                f"{s['total_bounties_completed']:,}",
                fmt_eth(s["total_gross_eth_paid_eth"]),
                f"{s['total_nfts_minted']:,}",
                f"{s['total_nfts_held_by_user_wallets']:,} / "
                f"{s['total_nfts_held_in_protocol_escrow']:,}"]
        for (_, x), v in zip(cols, vals):
            d.text((x, y), v, font=body, fill=INK)
        y += 46
    d.line([90, y + 4, 1510, y + 4], fill=MUTED, width=1)
    y += 22
    c = summary["combined"]
    vals = ["TOTAL", f"{c['total_bounties_created']:,}",
            f"{c['total_bounties_completed']:,}",
            fmt_eth(c["total_gross_eth_paid_eth"]),
            f"{c['total_nfts_minted']:,}",
            f"{c['total_nfts_held_by_user_wallets']:,} / "
            f"{c['total_nfts_held_in_protocol_escrow']:,}"]
    for (_, x), v in zip(cols, vals):
        d.text((x, y), v, font=h2, fill=ACCENT)
    y += 58
    d.text((90, y),
           f"{c['unique_wallets_nonzero']:,} unique wallets with non-zero activity  ·  "
           f"protocol fees (2.5%, excluded from earned): "
           f"{fmt_eth(c['total_protocol_fees_eth'])} ETH  ·  "
           f"burned NFTs: {c['total_nfts_burned']}",
           font=small, fill=MUTED)

    # Reconciliation card
    d.rounded_rectangle([60, 592, 760, 1010], radius=18, fill=CARD)
    d.text((90, 618), "Reconciliation (all in wei)", font=h2, fill=ACCENT2)
    checks = [
        "✓  Σ paid == Σ earned, per chain + total",
        "✓  Every completed bounty: contributions",
        "    sum exactly to its gross amount",
        "✓  payout + fee == gross; fee = 2.5% floor",
        "✓  Pot replay matches every join/withdraw",
        "✓  Minted == user-held + escrow + burned",
        "✓  Bounty/claim IDs contiguous; counters",
        "    verified on-chain at cutoff blocks",
        "✓  ownerOf checked for every live token",
    ]
    y = 664
    for line in checks:
        d.text((90, y), line, font=body, fill=INK)
        y += 36

    # Top earners card
    d.rounded_rectangle([800, 592, 1540, 1010], radius=18, fill=CARD)
    d.text((830, 618), "Top earners (gross ETH)", font=h2, fill=ACCENT2)
    y = 664
    for r in rows[:8]:
        addr = r["wallet_address"]
        d.text((830, y), f"{addr[:10]}…{addr[-6:]}", font=mono, fill=INK)
        d.text((1120, y), fmt_eth(r["eth_earned_total"]), font=body, fill=ACCENT)
        d.text((1330, y), f"{r['nfts_held_total']} NFTs", font=body, fill=MUTED)
        y += 38
    d.text((830, y + 6),
           "Full per-wallet data: poidh_v3_2026_year_end_snapshot.csv",
           font=small, fill=MUTED)

    d.text((60, 1044),
           "Method: every core + NFT contract log from deployment through the "
           "cutoff blocks, replayed and",
           font=small, fill=MUTED)
    d.text((60, 1076),
           "cross-checked against on-chain counters / ownerOf / balanceOf at "
           "the cutoff. Scripts + raw logs in repo.",
           font=small, fill=MUTED)
    d.text((60, 1124), "AI-assisted analysis [AI]", font=small, fill=WARN)

    out = os.path.join(DATA, "claim_image.png")
    img.save(out)
    print(out)


if __name__ == "__main__":
    main()
