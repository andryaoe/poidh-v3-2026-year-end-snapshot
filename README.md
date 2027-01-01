# poidh v3 — 2026 Year-End Snapshot

Wallet-level historical activity for the poidh v3 contracts on Ethereum
Mainnet, Arbitrum, and Base, as of **2026-12-31 23:59:59 UTC-12**
(2027-01-01 11:59:59 UTC, unix timestamp `1798804799`).

**Deliverable:** [`data/poidh_v3_2026_year_end_snapshot.csv`](data/poidh_v3_2026_year_end_snapshot.csv)
— 549 rows (one per unique wallet with non-zero activity), 13 columns in the
exact order requested. SHA-256:
`72b3a4e77536390522710cfc3701672956127a0b8e9872e467da144b7deef1eb`

AI-assisted analysis [AI]. All figures below are reproducible from the
scripts and raw logs in this repo; nothing comes from the poidh indexer or
any third-party API — only `eth_getLogs` / `eth_call` / `eth_getCode`
against public RPC endpoints.

## Snapshot definition

| Chain | Core contract | NFT contract | Cutoff block | Core deployment block |
|---|---|---|---|---|
| Ethereum Mainnet | `0xe731dfadbff20542e10d09d26fc71445c70d4232` | `0x9c5f45d5e1382e4058d334d93c6c01442012a4d9` | 26,757,269 | 25,088,349 |
| Arbitrum | `0x5555fa783936c260f77385b4e153b9725fef1719` | `0x27e117cc9a8da363442e7bd0618939e3eeeacf6a` | 538,643,417 | 423,059,298 |
| Base | `0x5555fa783936c260f77385b4e153b9725fef1719` | `0x27e117cc9a8da363442e7bd0618939e3eeeacf6a` | 78,072,121 | 41,026,079 |

Each cutoff block's on-chain timestamp was verified to be exactly
`1798804799`. Deployment blocks were found by binary search over
`eth_getCode` (empty → non-empty); log scanning starts 5,000 blocks before
core deployment (the NFT contract is deployed immediately before the core)
and includes the cutoff block. No v1/v2 or Degen activity is included.

## Summary statistics

| Metric | Mainnet | Arbitrum | Base | Combined |
|---|---:|---:|---:|---:|
| Total bounties created | 58 | 172 | 665 | **895** |
| Total bounties successfully completed | 37 | 125 | 410 | **572** |
| Total gross ETH paid | 4.771183 | 3.038751 | 6.612494525498112523 | **14.422428525498112523** |
| Total gross ETH earned | 4.771183 | 3.038751 | 6.612494525498112523 | **14.422428525498112523** |
| Total NFTs minted | 445 | 786 | 6,519 | **7,750** |
| Total NFTs held by user wallets | 37 | 125 | 410 | **572** |
| Total NFTs held in protocol escrow | 408 | 661 | 6,109 | **7,178** |
| Total unique wallets with non-zero activity | 95 | 115 | 459 | **549** |

Additional context: 7,750 claims created; 209 bounties cancelled; protocol
fees on completed bounties total 0.360560713137452812 ETH (2.5%, excluded
from `eth_earned`, which is gross); 0 NFTs burned; 0 NFTs held by the NFT
contracts themselves. Per-chain unique-wallet counts overlap (the same
wallet can be active on several chains), so they sum to more than the
combined 549. Full machine-readable stats: [`data/summary.json`](data/summary.json).

## How the data was collected and calculated

Event semantics were taken from the official
[picsoritdidnthappen/poidh-v3](https://github.com/picsoritdidnthappen/poidh-v3)
source (`src/PoidhV3.sol`, `src/PoidhClaimNFT.sol`).

1. **Fetch** (`scripts/fetch_logs.py`): every log emitted by the six
   contracts above, from scan start through the cutoff block, via chunked
   `eth_getLogs` on key-less public RPCs (chunk sizes respect each
   provider's free-tier range limit; Base additionally uses a JSON-RPC
   batch mode for Alchemy's public endpoint and a pruned-but-fast endpoint
   for the ≥64.5M tail). Raw logs are committed base64-encoded as
   `data/raw_logs_<chain>_<core|nft>.json.gz.b64` — Base core is split
   into `.b64.partNN` chunks (the build/verify scripts decode them
   transparently; `cat …part* | base64 -d` recovers the `.gz`)
   (Mainnet 830 core + 928 NFT, Arbitrum 1,455 + 1,711, Base 9,557 + 13,532).
2. **ETH paid** (`scripts/build_dataset.py`): for each bounty completed by
   the cutoff (`ClaimAccepted` at/before the cutoff block), each
   contributor is credited their net contribution still in the pot at
   acceptance: creator's `BountyCreated.amount` + `BountyJoined` amounts −
   `WithdrawFromOpenBounty` amounts. Solo and open bounties are handled by
   the same rule (a solo bounty's only contributor is its creator).
   Cancelled, unfinished, refunded, and completed-after-cutoff bounties
   contribute nothing.
3. **ETH earned**: `ClaimAccepted.bountyAmount` (gross, before the 2.5%
   fee) credited to `claimIssuer` at acceptance, regardless of later
   withdrawal.
4. **NFTs held**: ERC721 `Transfer` events replayed through the cutoff
   block; the owner at the cutoff is credited. NFTs still held by the core
   contract (escrow for unaccepted claims) are excluded from the CSV and
   reported separately above. Secondary transfers are attributed to the
   holder at the snapshot.
5. **CSV**: wallets deduplicated across chains (lowercase addresses),
   smart-contract wallets included, ETH amounts are exact decimal strings
   converted from wei with full precision (no rounding, no exponent),
   empty values are `0`. Rows are wallets with non-zero paid, earned, or
   NFTs held on at least one chain, sorted by total earned desc, then
   total paid desc, then address.

## Verification

`build_dataset.py` asserts 22,812 reconciliation checks while replaying,
including:

- Σ ETH paid == Σ ETH earned exactly (wei), per chain and combined.
- Every completed bounty: individual net contributions sum exactly to its
  gross amount; `payout + fee == gross`; `fee == floor(gross × 250 / 10000)`.
- Pot replay: after every `BountyJoined` / `WithdrawFromOpenBounty`, the
  replayed pot equals the event's `latestBountyBalance` /
  `latestBountyAmount`.
- Bounty IDs are contiguous from 0; claim IDs contiguous from 1; minted
  token IDs exactly equal claim IDs.
- Minted == user-held + protocol escrow + NFT-contract-held + burned.
- Every NFT transfer's `from` equals the replayed current owner.

`scripts/verify_onchain.py` then independently checks the result against
contract state **at the cutoff blocks** via archive `eth_call`
([`data/verification.json`](data/verification.json)):

- `bountyCounter()` = 58 / 172 / 665 and `claimCounter()` = 446 / 787 /
  6,520 match the log-derived counts.
- `poidhNft()` / NFT `poidh()` wiring and treasuries match.
- `balanceOf(core)` = 408 / 661 / 6,109 matches replayed escrow.
- `ownerOf(tokenId)` checked for **every** live token (7,750) and
  `balanceOf(wallet)` for every holder — zero mismatches.

A per-bounty audit trail (gross, payout, fee, winner, and each
contributor's wei) for all 572 completed bounties is in
[`data/completed_bounties.json`](data/completed_bounties.json).

## Reproduce

```bash
pip install -r requirements.txt
python scripts/fetch_logs.py      # re-fetch raw logs (resumable cache)
python scripts/build_dataset.py   # CSV + summary + reconciliation asserts
python scripts/verify_onchain.py  # archive eth_call checks at cutoff
python scripts/make_claim_image.py
```

Note: public RPC endpoints rate-limit; `fetch_logs.py` caches chunks and
retries across several providers, so re-running it resumes rather than
restarts. The committed raw logs let anyone rebuild the CSV offline with
only `build_dataset.py`.

## Limitations and edge cases

- **Row definition:** the CSV includes every wallet with non-zero paid,
  earned, or NFTs held. Wallets whose only activity was creating an
  unfinished/cancelled bounty, submitting a losing claim, or contributing
  and fully withdrawing/refunding have all-zero values under the brief's
  definitions and are not listed.
- **Protocol escrow** is the core contract address per chain; those 7,178
  NFTs are reported separately and never attributed to a user row.
- **Fees:** `eth_earned` is gross as requested; the 2.5% treasury fee is
  reported in the summary but not credited to any wallet's earned column
  (treasury wallets appear only if they also paid/earned/held as users).
- **Withdrawals** (`Withdrawal`/`WithdrawalTo`) do not affect paid/earned:
  earnings are credited at acceptance, contributions at completion.
- No burned NFTs and no NFTs held by the NFT contracts exist at the
  cutoff, so those reconciliation terms are zero.
- A small number of secondary NFT transfers exist (89 beyond mint +
  acceptance transfers); ownership is attributed at the snapshot, per the
  brief.
