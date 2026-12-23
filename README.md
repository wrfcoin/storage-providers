# WRFCoin Storage Providers

Rust storage clients, integrity checks and data-tiering libraries for WRFCoin.

**These clients are not yet wired to the live network.** The local testnet profile supports Kubo/IPFS only; it does not establish public-network storage availability.

## Public testnet

Test status (2026-10-19): `cargo test` passed at `b8b300e4a7e7` on Linux (583 passed, 5 ignored; default features; local tests, not deployment evidence).

Public testnet launch: **2026-10-22**.

This is a test network. It may be reset without notice. Balances and tokens have no monetary value. No migration to mainnet is promised or implied. Please attach no production bridges, exchange listings or irreplaceable assets.

- [WRFCoin website](https://wrfcoin.com)
- [Public testnet quickstart](https://github.com/wrfcoin/docs/blob/main/testnet/quickstart.md)
- [Help and bug reports](https://github.com/wrfcoin/testnet-support)
- [Security reporting](SECURITY.md)

## Today and planned work

| Status | Scope |
| --- | --- |
| Available in this repository today | IPFS-only storage-node profile, health/stats endpoints and loopback integration tests. |
| Planned / not available here | Live-network integration remains future work. Filecoin has no working read/write path; Arweave writes and paid-provider signing remain unavailable. |

## Build and use

See [CONTRIBUTING.md](CONTRIBUTING.md#build-and-test) for prerequisites and build/test commands. CI results apply only to the named commit and executed checks; they do not prove deployment.

Licensed under [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.

Licensed under [MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option.

Storage clients and tiering libraries for WRFCoin. The default storage-node testnet profile enables only a self-hosted Kubo/IPFS node. Filecoin and Arweave are not in this testnet. Incomplete paid-provider writes fail closed.

## 🏗 Architecture

The storage ecosystem is designed as a modular Rust workspace, ensuring type-safe and performant data handling across multiple decentralized protocols.

### Core Modules (`crates/`)

- **`storage-common`**: The foundation of the workspace. Defines the core `StorageProvider` and `ContentAddressed` traits, shared types (EnvironmentalReport, Metadata), error handling, and cryptographic integrity verification.
- **`ipfs`**: Hot/Warm storage provider. Handles rapid ingestion and retrieval of weather data blobs using Content Identifiers (CIDs).
- **`filecoin`**: Disabled (no working read or write path) / not in this testnet. Lotus authenticated writes are not implemented.
- **`arweave`**: Incomplete client — read-only / not in this testnet. Transaction signing is not implemented.
- **`data-tiering`**: The orchestrator. Implements intelligent migration of data between tiers based on age, frequency of access, and provenance policies.

## 📡 Data Tiering Model (design targets, not measured network latency)

| Tier | Provider | Access Latency | Primary Use Case |
|------|----------|----------------|------------------|
| **Hot** | Local Cache / Redis | < 100ms | Real-time weather observations |
| **Warm** | IPFS | < 5s | Active datasets and peer-to-peer sharing |
| **Cold** | Filecoin | Unavailable | Disabled (no working read or write path) / not in this testnet |
| **Archive** | Arweave | Unavailable | Client incomplete — read-only / not in this testnet |

## 🛡 Advanced Features

- **Provenance Chain Enforcement**: Every stored artifact is validated against a cryptographic provenance chain before being accepted into the archive.
- **Circuit Breaker & Failover**: The `FailoverRouter` in `storage-common` provides resilience against individual provider outages with automatic fallback logic.
- **Quarantine Flow**: Suspicious or malformed payloads (identified via `IntegrityVerifier`) are automatically routed to a quarantine metadata flow for manual or AI-assisted audit.
- **SLA Tracking**: Monitors availability and replication counts for "Public Interest" data classes to ensure minimum replica counts are maintained across the network.

## 🛠 Getting Started

### Prerequisites
- **Rust**: use the version pinned in `rust-toolchain.toml`
- **IPFS Node**: Required for local testing of the IPFS provider.
- **Credentials**: None for the testnet profile. Tests use loopback mocks.

### Installation
```bash
git clone https://github.com/wrfcoin/storage-providers.git
cd storage-providers
./scripts/fresh-clone-build.sh
```

### Development & Testing
```bash
# Check all crates in the workspace
cargo check --workspace

# Run tests for specific provider
cargo test -p wrfcoin-ipfs

# Run all storage integrity tests
cargo test --workspace
```

## Validation

Run `bash scripts/ci-local.selftest.sh` and `bash scripts/ci-local.sh` from the
workspace root. The gate checks formatting, warnings, workspace tests and the
fresh-clone build. Each step reports its exit status; success requires nonzero
passed tests. Exit 1 means failure; exit 2 means VOID (missing Cargo or zero tests).
The selftest exercises failing tests, missing Cargo, zero tests and a passing test.

The dependent workflow gate requires successful build steps and a nonzero test
count. Queued, skipped or zero-step jobs are not validation evidence. Record the
commit, command, exit status and test count when reporting validation results.

## Keep a copy of the archive (preview)

**Not live yet:** no public archive address exists, and nobody is paid for keeping a copy. The scripts need Python 3 and nothing else.

| Script | What it does |
| --- | --- |
| `scripts/archive_station_day.py` | Builds one station's readings for one UTC day into a local file, or checks such a file by reading the same blocks again. No position or owner is in it. |
| `scripts/archive_station_job.py` | Prepares station days in the older format, one file for each station, as the trials used. It takes a private list of stations whose owners agreed and refuses any other. The default list is empty. |
| `scripts/archive_days.py` | The archive's format: one day of many stations in files of at most 1 MiB. Shows one station's readings, or checks them against the chain. |
| `scripts/archive_readme.txt` | The text that goes into the archive and explains it to somebody who has only the files. |
| `scripts/archive_mirror.py` | Our own second copy on another machine. Never deletes, and stops when an archived day is missing or changed on the server, until a person allows exactly that day. |
| `scripts/archive_remove.py` | Takes one station's days off this server and keeps its neighbours. Copies held by others stay. |
| `scripts/archive_daily.py` | The daily run on the backend's own host: makes, checks and publishes every finished day of the last 7 that is missing. Until it is told to publish, it only rehearses and archives nothing. |
| `scripts/archive_index.py` | Adds one prepared day in the older format to the public station-day archive; the daily run adds days through it too. A day in the archive never changes. |
| `scripts/archive_keeper.py` | Downloads an archive and checks every file, makes a proof that you can produce it, and checks someone else's proof. |
| `scripts/archive_publish.py` | Lays out a full copy as plain files for a read-only web server: exactly the files the index names, plus `newest.json`. A holdings file above 1 MiB is published in parts. It refuses to publish if any file holds a word from your private list, such as a machine name. |

**An archived copy is permanent and cannot be recalled.** That is why archiving station days is opt-in per station
owner. The archive job accepts only station ids in the form the apps create today; an older station needs a new id
first. A file is not anonymous: its station code can be linked to the station and its owner, and the readings match
the public station history.

A station-day check cannot notice a reading that the answering server leaves out: a check against the same server
still passes. Check against a second, independent server to find that out.

A proof answers four questions drawn from recent block hashes. It shows that its maker could produce those bytes after
that block. It does not show a separate copy or who made it, and it is not signed. A keeper that fetches the bytes
only when asked passes too. A block producer can influence the questions, so this seed is for unpaid audits only: do
not base pay or penalties on it. The scripts trust the server given with `--api` for block hashes and readings, so
point them at your own node's backend to rely on nobody else.

Tests (loopback only): `python3 -I scripts/archive_keeper_test.py`.

## Compatibility types

The repository vendors a compatibility copy of the environmental types from
`wrfcoin/meteo-types@b27a59fa8a1e8a7db589555ad697260f8a5ae36c`, so a fresh clone has no
sibling-checkout dependency. This is a neutral build mechanism, not a decision that standalone
`meteo-types` or Core4's fork is canonical; the oracle-lane decision will replace the compatibility
module when that ownership question is resolved.

---

Built with ❤️ for the global weather community.  
Part of the WRFCoin platform.

## IPFS-only testnet daemon

`STORAGE_NODE_PROFILE=testnet` is the default. It enables only `ipfs`; specifying
Filecoin or Arweave in `STORAGE_PROVIDERS` refuses startup. The testnet IPFS config
never reads API tokens; `IPFS_REMOTE_PINNING` is ignored with a warning, and remote
pinning clients are never constructed. `IPFS_IS_LOCAL=false` cannot enable paid
cost models in this profile. No wallet, remote gateway or paid pinning service is
required. Use a Kubo endpoint you operate.

`STORAGE_NODE_CONFIG=config/testnet.toml` loads the checked-in example (Kubo at
`http://ipfs:5001`, as a local compose service). For a native local Kubo, set
`IPFS_API_URL=http://127.0.0.1:5001`; this overrides the TOML IPFS endpoint.
The daemon requires successful Kubo uploads, and probes `/api/v0/id` with a
2-second timeout. `/health` returns 503 on probe failure. Kubo validates its
content-addressed blocks; the daemon preserves Kubo CIDs across reads rather
than comparing them to a different locally constructed identifier.

`/health` and `/stats` list all three provider postures. Filecoin/Arweave are
`not_in_testnet` with `healthy:null`; stats never invents probe results.
Store/retrieve requests selecting these providers return HTTP 501 with
`unavailable:true`, provider and reason. Cost endpoints include only active
providers and mark results `estimate_only:true`.

`STORAGE_NODE_PROFILE=full` is an experimental library-integration mode, not a
paid-provider readiness claim. Incomplete providers report `misconfigured` and
are excluded from cost estimates; missing analytics probes are unhealthy.

Build locally: `docker build -t storage-node:testnet .`. The multi-stage image
uses locked Cargo dependencies and a distroless non-root runtime. Building does
not deploy or push the image. Test the actual daemon without live services:
`cargo test -p wrfcoin-storage-node --test ipfs_only_profile` (seven loopback tests).
Report the environment and executed test count alongside these results.

## Deferred (needs funded wallets)

- Lotus Bearer authentication in `crates/filecoin/src/rpc_client.rs::rpc_call`.
  Setting the reserved `api_token` field does not enable writes in this build.
  Filecoin provider store/delete and administrative `Filecoin.Client*` RPC calls
  return `NotConfigured` without network traffic.
- Arweave JWK RSA-PSS signing in a future `crates/arweave/src/signer.rs`.
  Provider store and gateway submit_transaction return `NotConfigured`;
  gateway get_data, get_transaction and get_price remain available.

The storage-node API maps these errors to HTTP 501. No wallet or token is needed
for local regression tests; HTTP tests use loopback mocks only.
