# AI Transaction Explainer

Generates human-readable explanations for queued governance transactions (timelocks and Safe multisigs) by combining calldata decoding, on-chain state reads, verified-source natspec, Tenderly simulation, and LLM inference.

## Architecture

```
                       ┌─────────────────────┐
                       │  Governance Alert    │
                       │  (timelock / safe)   │
                       └──────────┬──────────┘
                                  │ calldata (hex)
                                  ▼
                       ┌─────────────────────┐
                       │  Calldata Decoder    │
                       │  (4byte + eth_abi)   │
                       └──────────┬──────────┘
                                  │ DecodedCall(s)
            ┌────────────┬────────┼────────┬────────────┐
            │            │        │        │            │
            ▼            ▼        ▼        ▼            ▼
   ┌────────────┐ ┌────────────┐ ┌────┐ ┌─────────┐ ┌──────────────┐
   │  Etherscan │ │  On-chain  │ │Prox│ │Tenderly │ │  LLM Provider │
   │   source   │ │ state read │ │detec│ │   sim   │ │  (factory)    │
   │  + natspec │ │ (getters)  │ │tion │ │         │ │               │
   └─────┬──────┘ └──────┬─────┘ └─┬──┘ └────┬────┘ └──────┬────────┘
         │               │         │        │              │
         └───────────────┴─────────┴────────┴──────────────┘
                                  │
                                  ▼
                       ┌─────────────────────┐
                       │  _build_prompt()    │
                       │  → LLM.complete()   │
                       │  → (optional)        │
                       │     refine pass     │
                       └──────────┬──────────┘
                                  │
                                  ▼
                       ┌─────────────────────┐
                       │  Telegram Alert      │
                       │  🤖 AI Summary: ... │
                       │  [Full details] ────┼──▶ Wavey Gist report
                       └─────────────────────┘      (metadata + summary +
                                                     call flow + analysis)
```

## Pipeline Steps

### 1. Calldata Decoding (`utils/calldata/decoder.py`)

Converts raw hex calldata into a structured `DecodedCall`:

1. Extract the 4-byte function selector (first 4 bytes after `0x`)
2. When the call's `target` + `chain_id` are known, resolve the signature from the target's **verified ABI** first (`get_function_signature_by_selector`, EIP-1967/getter proxy-aware) — more reliable than 4byte, which can't disambiguate selector collisions
3. Otherwise look up the selector in `utils/calldata/known_selectors.py` (local table)
4. If still unresolved, query the [Sourcify 4byte API](https://api.4byte.sourcify.dev)
5. Parse the function signature to extract parameter types
6. Decode parameters using `eth_abi.decode()`

Result: `DecodedCall(function_name="upgradeTo", signature="upgradeTo(address)", params=[("address", "0x...")])`

**`bytes4` arguments** are named too when the call is decoded with a chain. Selector-scoped access control (Cap's `grantAccess(bytes4 selector, address contract, address account)`) identifies a permission only by selector, so reports listed "which method `0x184aa723` is" as unverified although Delegation's verified ABI defines `registerNetwork(address)`. `_resolve_selector_params` looks each `bytes4` / `bytes4[]` value up in the verified ABI of the call's address arguments, in order, and stores the hits as `DecodedCall.selector_names`. For the `(bytes4, address contract, address account)` shape only the contract's ABI is tried, so a grantee that happens to define the selector can't name a function the contract lacks. A selector none of them defines falls back to the offline selector table, flagged as unverified (Telegram shows `(unverified)` after the name). A call with no address argument (`supportsInterface(bytes4)`) is left alone: its `bytes4` is as likely an interface id. The name appears in the Telegram call lines (`├ bytes4: 0x184aa723 → registerNetwork(address)`), the prompt's Decoded Calldata and the report's Call Flow.

**Duration arguments** say they count seconds. EVM contracts measure time by `block.timestamp`, so a delay, cooldown or period is a number of seconds. Raw, the CAP multisig's `scheduleBatch` delay `86400` was reported as "a delay of 86400 (unit unconfirmed)". `utils/llm/durations.py` recognizes a `uint` argument as seconds from a few known signatures (TimelockController `schedule` / `scheduleBatch` / `updateDelay`, Compound `setDelay`, Yearn V3 `setProfitMaxUnlockTime`), which also covers payloads decoded without parameter names. Otherwise the ABI name must contain a duration word (`delay`, `duration`, `cooldown`, `interval`, `timeout`, `period`, `heartbeat`, `staleness`) and none of the words that mark block counts or timestamps (`voting`, `block`, `epoch`, `round`, `deadline`, `finish`, …). Governor `votingDelay` / `votingPeriod` can count blocks, so they stay raw. Values above 100 years are sentinels and stay raw too. The prompt shows `uint256 delay: 86400  [duration: 86,400 seconds = 1d]` and the report's Call Flow shows `` `86,400` seconds (1d) ``. The system prompt and the summary critique treat the annotation as a verified unit.

**Wrapper payloads in the prompt** are decoded the way the report's Call Flow decodes them. A recognized wrapper (`utils/calldata/wrappers.py`: TimelockController `schedule` / `scheduleBatch` / `execute` / `executeBatch`, Compound `queueTransaction`, …) names each payload's target, so `_format_decoded_calls` decodes the payload against that target's verified ABI, which also names its `bytes4` arguments. `bytes[]` elements are decoded one by one. Any other `bytes` blob still decodes only when its selector is known offline, so a signature or hash never triggers a network lookup. The prompt used to decode only a scalar `bytes` and only from the offline selector table. The CAP multisig's `scheduleBatch` (nonce 280) therefore reached the model as five hex payloads, and it reported them as undecoded, while the gist's Call Flow showed five `grantAccess` / `revokeAccess` calls naming `setLtv`, `setLiquidationThreshold` and `modifyAgent`.

A Yearn governance Executor `execute(bytes)` call also gets `script_calls`: its `_script` is packed (a 32-byte `target | calldata size` header per call, then the calldata), not ABI-encoded, so the generic nested-`bytes` decoding can't read it. `split_packed_script` (`utils/calldata/wrappers.py`) splits it the same way `Executor.execute` does and fails on any malformed script. Each inner call is then decoded against its own target's ABI. The prompt and the report's Call Flow list each script call with its target instead of the hex. Before this, the model sliced yChad nonce 2299's script one hex digit off, reported a nonexistent selector `0x4759be10` where the script actually made six `accept_management()` calls, and rated the batch HIGH because of "unresolved downstream calls". The system prompt now forbids reading selectors or targets off raw hex.

### 2. Verified Source Context (`utils/source_context.py`)

For each `(target, function)` pair, fetches the verified source via Sourcify with Etherscan v2 as a fallback and extracts:

- The function's preceding natspec block + signature line. A bare `/// @inheritdoc IFoo` is replaced by the natspec on `IFoo`'s declaration of the same function, found in the same verified bundle — implementations routinely keep every parameter's units in the interface
- The function body, dedented, when it fits `MAX_BODY_LINES` (30) and `MAX_BODY_CHARS` (2,000). Natspec describes intent and can be stale; the body is what runs. GroveCompounder's natspec says `setMinimumAuctionPrice` records a requirement the Auction must meet, but its body also calls `Auction(auction).setMinimumPrice(...)`. A report that saw only the natspec told signers the auction's pricing was untouched. Bodiless interface declarations are skipped when locating the body. Because the body is presented as what executes, it must be the overload the call decodes to. The decoded signature selects it (source parameter types are matched against the ABI types; contracts, interfaces, enums and structs match any encoding), and contexts are deduplicated per signature. When no definition, or several different ones, match, no body is shown: overloads without a signature, or a base and an override. The verified Auction's `take(address)` uses an unlimited amount and `msg.sender`, and showing it for a `take(address,uint256,address,bytes)` call would misstate the call
- Declarations + natspec for state variables the function writes

A `/** … */` natspec block may not contain `*/`. With a lazy `[\s\S]*?` the leftmost match began at an earlier function's comment and ran to the block above the target, so the "natspec" for one setter carried every function declared before it.

Vyper sources (every Yearn V3 vault) are handled too: when no Solidity `function` matches, the extractor takes the Vyper `def` with its decorators, full signature (including default values such as `add_to_queue: bool=True`) and the docstring below it. A decorated definition wins over an undecorated `interface` stub of the same name, and CRLF line endings are normalized first. Vyper state-variable writes are not extracted.

Decoded parameters are named from the verified ABI (`fetch_function_input_names`). Entries are matched on the full canonical signature, not the bare name: a Vyper default argument compiles to one ABI entry per arity (`add_strategy(address)` and `add_strategy(address,bool)`), and taking the first entry once left the queue flag unnamed. An overloaded name without a signature returns no names rather than guessing.

If the function isn't found in the target's source (e.g., the target is an `ERC1967Proxy` / `TransparentUpgradeableProxy` / `BeaconProxy`), resolves the implementation (`utils/proxy.get_current_implementation`) and retries against the impl source. Caches per `(chain_id, address)` for the workflow run.

Sourcify lookups need no credentials. Set `ETHERSCAN_TOKEN` to enable the fallback. If neither provider supplies source, the explainer omits the source context.

Source excerpts identify the provider and its reported match quality. For a non-exact Sourcify excerpt, the explainer prefers Etherscan source for the same address when Etherscan does not identify it as a similar match. If the excerpt still comes from a non-exact match, the prompt treats comments and NatSpec as unconfirmed. Creation-only matches count as verified source and carry an explicit runtime coverage note.

#### Disk-Backed Source And Label Cache

Verified source/ABI lookups and Swiss Knife labels are cached under `CACHE_DIR` via `utils/disk_cache.py`:

- `source-cache-v2/`: Shared verified records with per-file sources, compiler settings, ABI, the compilation target and provider provenance. Verification checks, ABI lookups and Wavey diffs reuse this cache. Existing Etherscan source records remain readable.
- `sourcify-layout-v1/`: Sourcify compiler storage layouts. Misses use the negative TTL, since Sourcify coverage grows over time.
- `label-cache/`: Swiss Knife address labels.
- `label-api-backoff/`: five-minute per-chain backoff after exhausted Swiss Knife HTTP 429/5xx responses, timeouts, or connection failures. Other 4xx responses and malformed JSON affect only the requested address. Cached labels and other label sources still work during an outage; failures never become address-level negative entries.

Verified source and curated labels generally do not expire. Negative entries and creation-only Sourcify records use a short TTL so new source, runtime verification, or address labels can be picked up later. Tunables:

- `CACHE_DIR`: parent directory for cache namespaces. Empty/default means the repo working directory; systemd should set a persistent cache path.
- `CACHE_NEGATIVE_TTL_SECONDS`: TTL for negative entries, default `86400`.
- `SOURCE_CACHE_MAX_ENTRIES`: source-cache entry cap, default `5000`.
- `SOURCE_CACHE_MAX_BYTES`: source-cache size cap, default `268435456`.
- `LABEL_CACHE_MAX_ENTRIES`: label-cache entry cap, default `50000`.

Writes are atomic (`mkstemp` + `os.replace`) and same-process duplicate lookups are single-flighted per key, so a Safe batch with repeated targets does not fan out duplicate Etherscan/Swiss Knife calls. Debug logs include memory/disk hit/miss counters, which are useful after deploy for confirming the VPS cache is warm.

#### Proxy Implementation Cache

`utils.proxy.get_current_implementation` is called by several enrichment steps (source context, on-chain state, address labels, role names), and each call costs 2–4 RPC reads. Successful lookups are cached in memory per `(chain_id, address)` for a short TTL; failed lookups are not cached. The cache is never written to disk because an implementation changes on upgrade, and upgrade alerts (`format_upgrade_lines`) always read the current implementation fresh.

- `PROXY_IMPL_CACHE_TTL_SECONDS`: in-memory TTL, default `60`. Set to `0` to disable.

### 3. On-chain Before-State (`utils/on_chain_state.py`)

For setter-style calls, reads the *current* on-chain value of state variables the function will write so the LLM can quote concrete before→after deltas instead of guessing scale.

Handles:

- **Simple public state vars** (uint*/int*/address/bool/bytes*/string) via the auto-generated no-arg getter.
- **Single-key mappings** where setter args include the mapping key type (e.g., `mapping(address => uint256) public coverageCap` paired with `setCoverageCap(address, uint256)`).
- **Batch setters with an array of keys**: `set_claimable(address[] accounts, uint256[] amounts)` reads `claimable(account)` for each element. Reads stop at `MAX_ARRAY_KEY_READS` (12) elements per call; any elements past that are listed as unavailable rather than dropped.
- **Vyper storage**: writes are found through `self.<name>` (`self.claimable[a] = x`, `self.unclaimed -= x`), so a local that shares a storage name is not mistaken for storage. Declarations are read from `name: public(T)` / `public(HashMap[K, V])` (`String[N]` / `Bytes[N]` decode as `string` / `bytes`), and non-`public` storage is skipped because it has no getter. Before this, a Vyper setter produced no before-state at all: a report said "prior claimable amounts were not provided" for values that were public on-chain.
- **Diamond-storage / non-public-var setters** via a speculative getter-guess from the setter signature (last arg = value type, leading args = key types). If wrong, the eth_call reverts and is skipped gracefully.

Follows EIP-1967 proxies to locate the function source, but issues `eth_call`s against the original storage-holder address.

Distinct mapping keys are kept: two `setCap(address,uint256)` calls for different keys schedule two reads. Single-arg setters (`setMaxSlippage(uint256)`) share one scalar read — the new value is not treated as a mapping key. Equivalent getter inputs are deduplicated before any RPC. Distinct key tuples are capped at `MAX_STATE_READ_KEYS_PER_SIGNATURE` (12) per `(target, full signature)` and run through `_parallel_map` (max 8 workers). Further keys stay visible on the call but are marked unavailable, with an aggregate note such as `28 additional mapping keys skipped for setCap(address,uint256) on 0xT (limit: 12).` Missing values are never inferred from another market. The gist **Current State** section is a markdown list with explorer links; the LLM prompt keeps the compact plain-text form.

### 4. Tenderly Simulation (`utils/tenderly/simulation.py`)

Simulates the transaction against current on-chain state to get:

- **Success/failure** status and gas used
- **Token transfers** (ERC-20 balance changes). The explainer swaps each transfer's symbol for the token's own on-chain `symbol()` (`_with_onchain_symbols`): Tenderly lowercases symbols it has no curated entry for (`waethusdc` for waEthUSDC), and the model copied them into alerts verbatim. Transfer endpoints are labelled too (`_label_simulation_counterparties`, up to `MAX_SIMULATION_LABEL_LOOKUPS` distinct addresses) and added to the Address Links section. An address that appears only in the simulation, such as a fee receiver, used to reach the prompt as raw hex; a CAP harvest report then told reviewers to "confirm" a recipient that was simply cUSD's FeeAuction
- **State changes** (storage slot diffs)
- **Emitted events** (decoded log entries), each with the contract that emitted it (`— emitted by 0x… (Auction)`). Emitters are labelled and linked like transfer endpoints. Without them, an `UpdatedMinimumPrice` emitted by a strategy's Auction read as the strategy's own event

Batch prompts render the first `MAX_PROMPT_SIMULATIONS` successful calls in full. Later calls keep their token transfers and drop only state changes and events, which are what made very large batches overflow the context. Dropping those calls outright hid the last two calls of a 10-call CAP batch, so the report never saw the OndoHolder deposit route into rUSDY.

Requires `TENDERLY_API_KEY`. The explanation continues with decoded calldata and other available evidence when simulation is unavailable or reverts. The report identifies both outcomes explicitly. An informative revert reason goes into the prompt as a diagnostic about the simulated chain state. Safe simulation warnings include the chain ID, Safe sender, and Safe transaction hash when present. Revert warnings identify the target, and bundle reverts also identify the inner call index.

**Queued changes can depend on earlier transactions.** Ethereum tBTC Council Safe nonce 502 called `finalizeRedemptionTimeoutUpdate()` on BridgeGovernance. A historical `eth_call` from that Safe at block 26,358,168 reproduced `Change not initiated`. Nonce 500 initiated the update at block 26,363,726. A call at that block returned `Governance delay has not elapsed`. The call succeeded at block 26,378,637, and nonce 502 executed successfully in the next block. Separate queued Safe transactions and future delay windows are outside the state of a current-block simulation. [Incident #467](https://github.com/yearn/monitoring/issues/467) · [Initiation receipt](https://etherscan.io/tx/0x82eff68483560fa63d063ec4226079496f2f8729a44991e869b712aa25a233ca) · [Finalization receipt](https://etherscan.io/tx/0x382cac303b6f6358ab8e00804d05997e005c2bd6a51cdb2399beb06491f55eb4) · [BridgeGovernance source](https://github.com/threshold-network/tbtc-v2/blob/main/solidity/contracts/bridge/BridgeGovernanceParameters.sol#L337-L347)

**State overrides** (`state_objects`) reduce false reverts. When a call forwards ETH (`value > 0`), the executor (timelock/Safe) often doesn't hold that balance, so a faithful sim would revert with "insufficient funds" — a false negative. `_merge_balance_override` grants the sender exactly the forwarded `value`. Callers can pass additional overrides (e.g. a role/owner storage slot) to unblock access-gated setters; caller-supplied values win on conflict.

Callers can pass `skip_simulation=True` to bypass Tenderly entirely. Safe multisend batches are simulated whenever that models the real execution. The Safe DELEGATECALLs into a canonical MultiSend/MultiSendCallOnly utility, and the utility sends each inner transaction with `operation == 0` as a plain CALL from the Safe. A batch made only of those is therefore exactly an ordered sequence of calls from the Safe, and it is simulated as one bundle from the Safe address (`is_simulatable_multisend`). Only batches with an inner DELEGATECALL, or with an unknown delegate target, skip simulation, because our plain-CALL simulator would produce a spurious revert for them.

Timelock batches are simulated as one **sequential bundle** (`simulate_bundle`, Tenderly `simulate-bundle`): every call is sent from the executor in batch order, and each sees the state the earlier calls left — the way `executeBatch` runs them. Calls are **never simulated one by one**: out of batch order, a call that depends on an earlier one reverts falsely (`update_max_debt_for_strategy` before its `add_strategy`, or `OutlandFarm.setVault(vault)` before the `Accounting.setOracle` it needs), and an alert once reported exactly those false reverts after the bundle request failed and the code fell back to single-call simulations. Tenderly stops at the first revert; calls after it are marked `not reached`. When the bundle request itself fails, no call is simulated: the call flow says `Batch simulation: unavailable` and the prompt tells the model not to infer success or failure. Failed simulations stay in the call flow as diagnostics. Tenderly names `require` strings but leaves custom errors as raw output, so the explainer decodes `call_trace.output` against the target's verified ABI (`utils/revert_decoder.py`, which also handles `Error(string)` and `Panic`). The call flow then shows `reverted with InvalidOracle(_asset=0x…)` instead of a bare "reverted". A revert that names a specific cause reaches the risk prompt as an **unmet prerequisite**: governance operations execute later than the simulation, so the model is told to assess the transaction once that prerequisite is met, not to call it failing or a no-op. Access-control reverts (the simulator's sender lacks the executor's role) and unnamed reverts are still omitted, because Tenderly false-reverts governance calls that way.

### 5. Proxy Upgrade Detection & Implementation Diff (`utils/proxy.py`, `utils/impl_diff.py`)

`detect_proxy_upgrade(data_hex, target)` recognizes three patterns and returns a `ProxyUpgrade(proxy_address, new_implementation)` dataclass:

| Selector | Function | Proxy address source |
|---|---|---|
| `0x3659cfe6` | `upgradeTo(address)` | tx target |
| `0x4f1ef286` | `upgradeToAndCall(address,bytes)` | tx target |
| `0x9623609d` | `upgradeAndCall(address,address,bytes)` (OZ ProxyAdmin) | first calldata arg |

For the ProxyAdmin pattern, the tx target is the ProxyAdmin and the actual proxy is inside the calldata — the Telegram alert surfaces both. Detection short-circuits on the selector check *before* calldata decoding, so non-upgrade calls don't trigger the Sourcify 4byte lookup.

`find_proxy_upgrades(data_hex, target)` is what callers use: it returns every upgrade in a call, including ones **nested inside governance wrappers**, unwrapped by `utils/calldata/wrappers.py` (up to two levels, deduplicated by proxy + new implementation, each tagged with its path such as `executeBatch call 2`):

| Wrapper | Functions |
|---|---|
| OpenZeppelin `TimelockController` | `schedule`, `scheduleBatch`, `execute`, `executeBatch` |
| Compound-style `Timelock` | `queueTransaction`, `executeTransaction` (inner calldata = `selector(signature) ++ data` when `signature` is set) |
| Maple `GovernorTimelock` | `scheduleProposals` |
| Yearn governance `Executor` | `execute(bytes)` (packed script, see Calldata Decoding) |

Without this, a Safe tx that schedules or executes a timelock batch of upgrades (the CAP multisig calling `executeBatch` on its `TimelockController`) was explained with no implementation diff at all, since only the outer `executeBatch` was checked. Safe alerts (`protocols/safe/main.py`) also print the same `🅿️ Proxy` / `🔄 Upgrade` / `📊 Diff` lines as timelock alerts, for direct, multisend and wrapped upgrades, all rendered by `format_upgrade_lines`.

When an upgrade is detected the pipeline:

1. Reads the **current implementation** from the EIP-1967 storage slot (`0x360894a...`) of the proxy, falling back to the legacy zeppelinos slot (`0x7050c9e...`) for pre-EIP-1967 proxies like USDC's `FiatTokenProxy`, then to the EIP-1967 beacon slot (`0xa3f0ad7...`) followed by the beacon's `implementation()`, then to `implementation()` / `comptrollerImplementation()` on the proxy itself. Every proxy-follow path (source context, parameter names, labels, state reads, ABI probes) goes through this one resolver — before beacon support, a `BeaconProxy` target (3Jane's per-facility `LCCVault`s) left the model with no source, no parameter names and the label "BeaconProxy".
2. Safe and timelock alerts link to a Wavey Gist with the verified source diff of both implementations (plus any compiler, linked-library or constructor-argument changes), falling back to the explorer comparison when the gist is unavailable. The gist does not compare the linked libraries' own source and says so when one changes. The full report lists the same comparison link for each proxy.
3. Fetches the verified record of **both** implementations (`utils/verified_contract.py`), reads them from one source provider when possible (`utils/source_pair.py`, shared with the gist: Sourcify first, then Etherscan, never a creation-only match), and diffs them (`utils/impl_diff.py`) in separated categories, each line carrying the contract and file it came from:
   - **External ABI changes** (`utils/abi_surface.py`) — additions, removals and `stateMutability` changes keyed by canonical signature (`setCaps((bytes32,uint128)[])`), derived from each implementation's own ABI. Generated public getters are included naturally; interfaces, comments, and internal/private functions never are.
   - **Target-defined function changes** (`utils/solidity_text.py`) — scoped to the deployed contract's own definition in its own file: bodies that changed under an unchanged signature (with a short unified diff), plus internal/private members added or removed (added ones carry their source). ABI equality is not behavioral equality, and neither is an unchanged function list — comparing only the functions both sides share would miss behavior *moved* into a new internal helper, or a deleted transfer hook. External additions stay in the ABI section, so nothing is reported twice.
   - **Source file changes** (`utils/source_diff.py`) — every file in the implementation's verified bundle diffed by path, including inherited bases, internal libraries and interfaces. An upgrade whose change sits in a base contract (e.g. `nonReentrant` added to an inherited `mint`) leaves the target's own file untouched, so the target-scoped section alone reports "none". Moved files are paired by content or unique basename; project files get the diff budget before `node_modules/`/`lib/` dependencies, and long diffs are cut at hunk boundaries.
   - **Compiler settings and linked libraries** — compiler version, `evmVersion`, optimizer and `viaIR` changes (they change bytecode without a source change), plus relinked external libraries. Each relinked library's own verified source is fetched at both addresses and diffed, since the code that runs is whatever is deployed there. `utils/linked_libraries.py` resolves each configured address to the file declaring the library: links Sourcify observed in the bytecode win over compiler input that solc ignored, and an address with no such evidence is reported as unconfirmed instead of compared. Whenever a record configures libraries, its addresses are then checked against both runtime bytecodes, even when the two records agree, because both can be stale (`utils/link_evidence.py`). An address counts as linked only as a `PUSH20` operand that the source does not also spell out as a constant. An absent address means that the library is unused only when every other pushed address is accounted for; otherwise the library is unconfirmed. When the bytecode cannot be read, no library source is diffed and storage is `UNKNOWN`. The lookup gives each RPC provider one short attempt within the gist deadline. The source diff requires runtime-verified source on both sides, and same-named libraries that cannot be told apart are listed without one. Import remappings are ignored — they only matter through the files they resolve to, which are already diffed. The compiler version is a top-level Etherscan field and is always compared; the other settings exist only for standard-json verifications, so for single-file verifications the section says only the compiler version was comparable and lists the rest under Unvalidated items.
   - **Storage compatibility** — one verdict from two parts. Creation-only source or layout evidence makes the verdict `UNKNOWN`. With runtime evidence, a proven conflict is `INCOMPATIBLE`, coverage gaps are `UNKNOWN`, and full coverage is `COMPATIBLE`. A changed linked library is a gap unless its verified source matches the copy in the implementation's bundle, because it runs on the proxy's storage by `delegatecall`. The same applies to libraries it links in turn, and to an unchanged library in which the new implementation, or an upgraded library, reaches additional functions. The positional compiler results are always shown.
     - *Positional layout* (`utils/sourcify_layout.py`, `utils/storage_layout.py`): the compiler `storageLayout` Sourcify publishes for both implementations. Slot, byte offset and recursive type shape are compared, including a normalized type *kind* at every level — `uint256` and `bytes32` fill the same 32 bytes, but retyping one as the other changes what stored data means ("reinterpreted as"). Contract types and `address` count as one kind. Custom value types are compared by what they wrap, resolved from each side's source (`type Id is bytes32`): unwrapping `Id` to `bytes32` is compatible and reported as a retype, `Id` redeclared over `uint256` is not, and an unresolved or ambiguous declaration is a gap rather than a name match. Compiler ids and variable names are ignored, so renames are context. Reserved `__gap` space may be consumed freely.
     - *Non-positional storage* (`utils/storage_scope.py`, `utils/storage_access.py`, `utils/namespaced_storage.py`): everything a layout can't describe, found in the code that can run against the proxy's storage — the deployed contract, its whole inheritance chain, and library and free (file-level) functions actually reachable from them, read through each file's import aliases (`import {Lib as State}`) — a merely imported library contributes nothing. ERC-7201 namespaces count as unchanged only with the same id, identical elementary struct text, and every accessor resolving to the root the annotation defines (ERC-7201 leaves enforcing that to the developer). Structs are identified by their declaration (`Vault.Main` ≠ `Lib.Main`), never by bare name. A root that provably moved is a conflict; differently shaped structs sharing a root are an unresolved overlap, not a conflict. Unannotated `s.slot := ROOT` accessors, raw `sload`/`sstore` and `delegatecall` are coverage gaps. Roots resolve only from bounded forms — literals, unique constants, one never-reassigned local or getter hop, and the `keccak256`, EIP-1967 and ERC-7201 expressions — never guessed.
   - **Unvalidated items** — code reached at other addresses, missing compiler settings, unverified relinked libraries, and anything else not checked, stated explicitly so silence is never read as safety.

Function-level claims are target-scoped (the whole-bundle file diff is attributed per file path instead, and never names a function as the target's): the compilation target is resolved from `settings.compilationTarget` or the unique file declaring the contract, and if it can't be resolved unambiguously the body analysis reports itself unavailable instead of falling back to the bundle. The concatenated source survives only as an explicitly named search helper for natspec lookups (`fetch_source`), never as evidence.

Storage coverage is partial by design: Sourcify verifies a subset of what Etherscan does, and one-sided coverage, a `match: null` response, a malformed payload or a network error all produce `UNKNOWN`. `UNKNOWN` is never a soft `COMPATIBLE` — it means a reviewer still has to look. No compiler is downloaded or executed in the monitoring path.

Before rendering, a consistency gate re-derives each claim from its own source: every addition/removal must agree with the target ABI, and every changed body must belong to a function the target defines. A section that fails is withheld and logged rather than shown. Separately, if two different contracts in one process are handed the *same* set of additions — the shape of the original incident — the diff says so inline and logs a warning, but keeps the result: each set was proven against its own ABI, so two siblings genuinely gaining the same function is a real finding, not an error.

The diff is injected into the prompt under `--- Proxy Upgrade ---`. Best-effort: if either impl is unverified the whole section is omitted, but the rest of the upgrade context still renders.

### 5b. Deterministic Safety Checks (`utils/llm/ai_explainer.py`, `utils/source_context.py`)

`_collect_safety_checks()` uses cached contract records to surface findings under `--- Safety Checks ---`:

- **Unverified target** — the explainer flags targets only when both providers confirm they lack verified source. A failed lookup leaves verification status unknown.
- **ETH to a non-payable function** — forwarding `value > 0` to a `nonpayable` function reverts and can strand funds (`get_function_state_mutability`, with EIP-1967 proxy follow; overloaded functions resolve to `payable` if any overload accepts value).

The system prompt instructs the LLM to treat each item as verified and reflect it in the verdict (e.g. an unverified target is at least MEDIUM).

### 5c. Deterministic Token Flows (`utils/llm/ai_explainer.py`)

`_collect_token_flows()` normalizes ERC20 movement amounts in Python so the LLM never has to do decimal arithmetic — the source of a real bug where a Safe-batch summary reported `~50.8k` for a `~50.78`-token transfer while the detail was correct. For each call whose signature is a known movement (`transfer`, `transferFrom`, `mint`, `burn`, `approve`) on a token with discoverable decimals, it divides the raw amount by `10**decimals` using `Decimal` (exact, no float error) and emits a `--- Token Flows (computed — authoritative amounts) ---` section with per-recipient amounts and a per-token **Total moved** (`approve` is listed but not summed — it's an allowance). The system prompt marks these amounts authoritative: the model must quote them verbatim rather than re-derive from raw units.

This matters most on Safe alerts that cannot be simulated (a multisend batch with an inner DELEGATECALL), which have no Tenderly asset-change rows with pre-normalized amounts.

Normalization goes through `normalize_token_amount()` (`utils/formatting.py`), which builds the `Decimal` by shifting the exponent instead of dividing. Division is evaluated at `decimal.getcontext().prec`, and several modules set that **globally** at import time (`utils/defillama.py` uses 18) — enough to silently truncate a 25-digit 18-decimal amount depending on which modules the process happened to import.

### 5d. Related Tokens (`utils/related_tokens.py`)

Token Flows only covers calls that *move* a token. A governance call like `setEpochEmissions(uint256 epoch, uint256 emissions)` carries an amount with no address argument at all, so the LLM had no decimals and — correctly, per the anti-guessing rule — hedged: *"raw units, equal to X at 1e18 normalization; token decimals are unconfirmed."*

`resolve_related_tokens()` closes that gap generically. It reads the target's verified ABI (already disk-cached by `source_context`, so no extra HTTP via `fetch_abi_entries()`), picks out every zero-arg `view` getter returning an `address`, batch-calls them, and keeps the results that `fetch_erc20_metadata` confirms are ERC20:

```
--- Related Tokens (resolved on-chain from the target) ---
0xaC6985…64e8 (RewardsDistributor):
  jane() -> 0x33333333…3404 (JANE, 18 decimals)
```

`fetch_erc20_metadata` resolves the implementation of EIP-1967 proxies and of EIP-1167 minimal-proxy clones (every Yearn V3 vault is one) before checking for the `symbol()`/`decimals()` selectors, and also reads `name()` when the bytecode dispatches it. Address labels then lead with that on-chain name when the explorer label is only the contract type — `Yearn yETH Recovery Vault (yETH-Recovery, 18 dec) — Yearn V3 Vault` rather than a bare `Yearn V3 Vault` shared by every vault.

`asset()` is also called directly, with one plain `eth_call`, when the ABI scan didn't return it. A Yearn V3 tokenized strategy such as 3Jane's USD3 forwards `asset()` from its implementation to the shared TokenizedStrategy, so neither ABI we read lists it. A USD3 `releaseRingFence(_assets)` report had called the amount "raw USDC asset units" and listed "USDC decimal normalization" as unverified. The call is kept out of the getter batch so a revert on a contract that is not a vault cannot fail the getters that do resolve.

Tokens our monitors see constantly (USDC, USDT, DAI, USDS, WETH, WBTC, wstETH, cbBTC, USDe, per chain) are listed in `utils/known_tokens.json`, and `fetch_erc20_metadata` answers them from that table without RPC. Every entry was read from the chain when it was added; refresh it the same way.

Filtering on "is it actually an ERC20" is what makes this need no configuration — `owner()` drops out on its own, no name blocklist. The target being itself a token is reported as `getter="self"`. Capped at `MAX_GETTER_CALLS` (8) per target, memoized per `(chain_id, target)`, and best-effort: any failure yields `[]` and the alert proceeds unchanged.

The system prompt treats **exactly one** related token as verified decimals only for parameters that Token Flows or a known ERC20 movement signature identifies as token quantities. A sole related token does **not** mean every uint is a token amount — timestamps, IDs, rates, epochs, shares, and unnamed integers stay raw. Share quantities must not inherit an underlying asset's decimals. The one name-based reading is the ERC-4626 `assets` argument, normalized with the target's `asset()` token.

The Call Flow annotates a raw `uint*` with `(≈ 1,800 USDC)` only when that evidence exists: the amount index of `transfer`/`transferFrom`/`mint`/`burn`/`approve`, or an ABI name like `amount`/`assets` when the target itself is the token (`getter="self"`). An argument named exactly `assets` (or `_assets`) also takes the target's `asset()` token, even when other tokens resolve: ERC-4626 names underlying quantities `assets` and share quantities `shares`, so `releaseRingFence(_assets)` on USD3 reads `(≈ 6,738,000 USDC)`. `amount`, `value` and `shares` on a vault get no such hint. Missing or partial ABI names suppress hints except for those exact movement mappings. Nested tuple fields never inherit a parent token hint.

### 5e. Infinifi Escrow Context (`utils/llm/infinifi_context.py`)

Infinifi RWA rate-manager calls target `RWAEscrowRateManager` and pass the affected escrow as an address argument. The generic Related Tokens resolver only inspects the direct call target, so it cannot identify the farm or tokens behind that escrow.

For Infinifi mainnet alerts, the adapter:

1. Identifies candidate `RWAEscrow` contracts by their verified ABI (`assetToken()`, `owner()`, and `totalAssets()`).
2. Matches the owner address to the public Infinifi farm API and verifies that the farm's on-chain `escrow()` getter returns the candidate.
3. Reads the accounting asset, current `totalAssets`, `receiver`, `keeper` and `lastUpdatedAt`, and states the custody model. A plain `RWAEscrow` forwards deposits to an off-chain `receiver`. An `RWAEscrowRouter` (identified by `whitelist` + `externalCall`) holds the assets itself, and any `MANUAL_REBALANCER` holder can call its whitelisted targets with arbitrary calldata, with no timelock; the team multisig is one such holder. Either way, `totalAssets` is a value the keeper reports, not a token balance.
4. Reconstructs the escrow's current whitelist from `WhitelistUpdated` events. ERC20 targets are listed as tokens, and other targets (redemption vaults, swappers) are listed with their verified contract name; these used to be dropped. For `setWhitelist` calls, it reads each target's flag before the call and, for a token, the router's balance of it: once whitelisted, `externalCall` can transfer or approve that balance.
5. Decodes `RWAEscrowRateManager` calls. `setRate(escrow, rate)` is an annual accrual rate in WAD around 1e18, bounded to ±20%. The context shows the stored rate before and the proposed rate after, as signed annual percentages, plus the yearly amount on current `totalAssets`. Reports had read these as relative changes of the raw number ("raises the rate by 1.09%" for 7.51% → 8.683% a year). `governanceUpdateTotalAssets(escrow, assets)` is shown as an unbounded overwrite of `totalAssets`, with the profit or loss it books.

The result is added to the LLM prompt as verified protocol context. Semantics are read from the verified `RWAEscrow`, `RWAEscrowRouter` and `RWAEscrowRateManager` sources. Failures are best-effort and never block the governance alert.

### 5e-2. Infinifi Outland Context (`utils/llm/infinifi_outland_context.py`)

Onboarding a chain to Infinifi's cross-chain Outland spans several contracts whose calls carry no reviewable facts on their own. For Infinifi mainnet alerts, the adapter:

1. Names the `FarmRegistry.addFarms` / `removeFarms` farm type from the `FarmTypes` library (`0 PROTOCOL`, `1 LIQUID`, `2 MATURITY`). For added MATURITY farms it reads `duration()` and `perpetual()`. A perpetual farm's `maturity()` is `now + duration`, a rolling notice period rather than a lock-up date; the old note said principal was "locked until maturity".
2. For `PortalHub.setVault(vault)`, reads the vault's `chainId()` and the hub's registered chains, and says whether the call adds a chain or replaces a live vault.
3. For connector calls naming a destination chain (`enableChainAsset`, `setCctpDomain`, …), reads `chainConfig(chainId)` and states whether the route can send. An unset peer/gas limit means `sendTokens` reverts until a separate `setConfiguration` — the call that sets the destination-side recipient of bridged funds — executes.
4. Decodes `Connector.govReceive(chainId, message)` and `PortalHub.processMessage(chainId, message, connector)`. The message layout is `type | chainId | nonce | payload` (`OutlandMsgCodec`). `govReceive` queues a message as if the bridge had delivered it; it is gated by `PROTOCOL_PARAMETERS`, and its natspec asks for a 1-day timelock. The Short Timelock's delay has switched between 1h and 24h, so the adapter reads its current `getMinDelay()`. An assets-update payload is shown against the source chain's `OutlandVault.portalAssetsReport()`, because executing it mints or burns OutlandFarm shares, booking profit or loss on mainnet. The 21/09 and 22/09 alerts injected all-zero assets updates for Base, and their reports could not read them.

Contracts are identified by the functions their verified ABI exposes (`utils/llm/abi_exposure.py`, following EIP-1967), not by hard-coded addresses. Failures are best-effort and never block the governance alert.

### 5e-3. Infinifi Oracle Context (`utils/llm/infinifi_oracle_context.py`)

For `Accounting.setOracle(asset, oracle)` on Infinifi mainnet alerts, the adapter reads the oracle's `price()` and the asset's decimals. It states the whole-token value in the reference unit (`price * 10^decimals / 1e36`, the `IOracle` convention under which USDC is ~1e30). When the oracle is Infinifi's `ChainlinkOracle` wrapper (it exposes `feed()` and `heartbeat()`), it also reads:

- the feed's verified contract name and `description()`. "ChainlinkOracle" names the AggregatorV3 interface the wrapper reads, not who publishes the price: reUSD's feed is Re Protocol's own `NAVFeedProxy`, "reUSD NAV / USD".
- the feed's last update and the wrapper's heartbeat. `price()` reverts with `StalePrice` once the feed is older than the heartbeat, so `Accounting.price(asset)` reverts with it.

A report had said both were "not established" when they are one read away.

### 5e-4. Infinifi Farm Context (`utils/llm/infinifi_farm_context.py`)

Farm-configuration calls whose natspec alone was misread. Calls are resolved in batch order, so an earlier `setOracle`, `enableAssets` or `addFarms` in the same alert counts.

- **`SwapFarmV2.setPairConfig(tokenIn, tokenOut, cooldown, slippage)`.** `_slippage` is documented as the "maximum slippage tolerance (in WAD)", but the code enforces `minAmountOut = convert(in, out, amountIn) × slippage`. It is a **minimum-output ratio**: `0.9995e18` allows at most a 0.05% loss against Accounting prices. A report read it as a 99.95% loss allowance and rated the batch HIGH. The adapter states this, along with:
  - the farm-wide floor `maxSlippage`;
  - the cooldown in seconds (it is compared with `block.timestamp`, capped by `_MAX_COOLDOWN`);
  - the current pair configuration;
  - whether both tokens are supported.
- **`MultiAssetFarmV2.enableAssets(assets)`.** An asset needs an Accounting oracle, otherwise the call reverts with `InvalidOracle`. When the oracle comes from a separately scheduled `setOracle`, the adapter states the execution-order dependency, and the batch is assessed by its effect once the oracle exists, not as a failed transaction.
- **`PendleV2FarmV3.setMaturityPTDiscount(factor)`.** The adapter reads `totalReceivedPTs`, `assets()`, `maturity()`, the PT and whether the farm is registered. It states the immediate change in reported assets: none when no PTs are held, otherwise maturity value × (new − old).

### 5f. 3Jane Governance Context (`utils/llm/threejane_context.py`, `threejane_account_context.py`)

Both 3Jane timelocks schedule calls that arrive as opaque data. `ProtocolConfig.setConfig(bytes32,uint256)` names the parameter it changes only by `keccak256("<NAME>")`, `RewardsDistributor.setEpochEmissions` / `updateRoot` allocate JANE without revealing whether a claim mints new supply or moves an existing balance, and `LCCVault.bounceCommitment(user, commitment)` passes a bare integer whose unit lives in the vault's config.

For 3Jane mainnet alerts, the adapter:

1. Reverses every `bytes32` argument against a checked-in name table (`ProtocolConfig` keys plus the Jane / EmergencyController roles), so the prompt carries `keccak256("MAX_LTV")` and what that key controls instead of a bare hash. Hashes outside the table stay unresolved rather than being guessed at. Each note is read from the contract that consumes the key, because `ProtocolConfig` only stores values. It states units and what 0 does where a consumer treats 0 as a switch or a default. `DEBT_CAP` is in waUSDC, and 0 blocks all borrowing. `CYCLE_DURATION` 0 freezes the market. `TRANCHE_RATIO` 0 falls back to 15%. Keys that no deployed contract reads (`MIN_LOAN_DURATION`, `LATE_REPAYMENT_THRESHOLD`, `DEFAULT_THRESHOLD`, `USD3_COMMITMENT_TIME`) are labelled as having no on-chain effect. Keys MorphoCredit and CreditLine compare against the credit market's loan token (`DEBT_CAP`, `MAX_CREDIT_LINE`, `MIN_CREDIT_LINE`, `MAX_VV`, `MIN_BORROW`) render in waUSDC, with a USDC equivalent at the live `convertToAssets` rate. `DEBT_CAP` is also shown against MorphoCredit's `totalBorrowAssets` (market from `USD3.marketId()`), so a raise reads as headroom. Two HIGH alerts had left an 81.5M waUSDC credit line and the debt cap in "raw units". A 02/10/2026 review against the verified sources corrected several notes (`MAX_ON_CREDIT` had read as a lending limit) and added the USD3 redemption floors and `TEND_DRIFT_THRESHOLD`.
2. Reads the current stored value for resolved `ProtocolConfig` keys, following the proxy to the implementation ABI since the config sits behind a transparent proxy, and pairs it with the value each `setConfig` in the transaction writes. Role hashes get no value line — there is nothing to read.
3. Identifies a `RewardsDistributor` by its verified getters, names its owner as the only caller of `setEpochEmissions`, `updateRoot`, `setUseMint` and `sweep`, and reads `useMint`, the reward token's metadata and `totalSupply`, whether the distributor holds `MINTER_ROLE`, whether token transfers are globally enabled, `maxClaimable` / `totalClaimed`, the current `merkleRoot`, and the current epoch.
4. Reads emissions already stored for the epoch being set and the three before it, and derives how the proposed allocation compares to the epoch before it, so a new allocation is judged against recent ones rather than called "substantial in absolute terms". Three consecutive weeks of this same operation had previously scored LOW, MEDIUM, MEDIUM.
5. Renders a capping key beside the quantity it caps (`USD3_SUPPLY_CAP` next to USD3 `totalAssets`), batched into the config read together with the vault's `asset()`, so cap, proposed cap and `totalAssets` all render in USDC ("80,000,000 → 100,000,000 USDC") with the headroom against both caps derived in code. It also states how the cap is enforced — `USD3.availableDepositLimit` compares it directly to `totalAssets`, and `supplyCapExempt` accounts skip the check — after the model hedged that `totalAssets` might not be the measure the cap checks. `_USAGE_READS` holds only pairs whose denominations are known to match.
6. For `LCCVault.bounceCommitment(user, commitment)` (identified by its verified getters behind the beacon proxy), reads the vault's `assetConfig()` for the funding and margin assets, the user's `getAccount()`, `riskConfig().minDepositAssets` and vault `totals()`. It states the commitment in the funding asset, whether the bounce is full or partial, the pro-rata margin returned (`activeMargin × commitment / activeCommitment`, rounded down), the share of the vault's active commitment withdrawn, and — mirroring the function's own checks — whether it would revert against current state (a pending shortfall auction or an open capital call whose slash isn't finalized, both `InvalidPhase`, read from `syncState()` and `getEpochState(currentEpoch())`; exit in progress; pending deposit; amount above the active commitment; partial bounce below the minimum margin). A full ~$500k bounce had been summarized as "0.0000005 at 1e18".
7. For `USD3.setSupplyCapExempt(account, bool)` calls, reads — in one batch for the whole alert — each account's current `supplyCapExempt` and `ringFenceConduit` flags, its code and USD3 balance, plus `minDeposit`, USD3's own symbol/decimals (served through the TokenizedStrategy fallback, which `fetch_erc20_metadata`'s bytecode gate cannot see) and USD3's cap and `totalAssets`. All calls in the alert render as **one** context: counts by direction and account type, what the flag bypasses (cap headroom, the first-deposit minimum, the waUSDC-paused block; self-deposit only) and what still applies (borrower block, zero cap), and where supply stands against the cap — each stated once — then one line per account. Accounts are classified by their code: none is an EOA, an exact `0xef0100 ++ delegate` designator is an **EOA with an EIP-7702 delegation** (`utils/proxy.eip7702_delegate`), anything else is a contract; a code-length check had called three delegated wallets "contracts" and the model inferred "deposit integrations". It flags an account left out of step with `ringFenceConduit` only when an exemption is revoked while that flag stays set, which is the case the natspec warns about. An exemption granted without it is not flagged, because the ring fence only matters for LCC capital-call funding. A separate line states why the exemption matters: the cap controls USD3's size, the contract header reserves exemptions for protocol-controlled receivers (LCC vaults), and a wallet exemption is an unlimited per-wallet right past the cap that dilutes yield rather than adding credit exposure. The old ⚠️ on those grants led a report to call a routine re-grant "contrary to the documented pairing guidance". Each account also gets its last change from USD3's `SupplyCapExemptUpdated` log (one `get_logs` call from `EXEMPT_HISTORY_FROM_BLOCK`), so a re-grant of a recently revoked exemption is named as one, and the context states how many accounts were exempt beforehand and how many of them are conduits. If the log can't be read, those lines are left out and the rest of the context still renders. A 44-account revocation had repeated the shared text 44 times (a 92 KB report).

Distributor token amounts are truncated to whole tokens, matching the call flow's amount hints; USDC-denominated amounts render exactly. Shared ABI loading and verified-ABI probes live in `threejane_abi.py`. Failures are best-effort and never block the governance alert.

### 5f-2. Yearn V3 Vault Context (`utils/llm/yearn_v3_context.py`)

Strategy-management calls on a Yearn V3 vault arrive as `add_strategy(address,bool)` and `update_max_debt_for_strategy(address,uint256)` with raw integers. Without context the model hedged that `max_debt` had "units unconfirmed" (the vault's Related Tokens list its own shares, `asset()` and `accountant()`), called the queue flag uninterpretable, and could not size a cap.

The adapter runs for any protocol and chain: the same vault code is governed by Yearn and by third-party curators, so it keys on call shape (`add_strategy`, `revoke_strategy`, `force_revoke_strategy`, `update_max_debt_for_strategy`, `update_debt`, `set_default_queue`, `set_use_default_queue`, `set_deposit_limit`, `set_minimum_total_idle`) and confirms the target with an on-chain `apiVersion()` of `3.x`. For each vault it reads:

1. Name, symbol, API version, asset (symbol/decimals), `totalAssets` / `totalDebt` / `totalIdle`, `deposit_limit`, `use_default_queue` and shutdown state.
2. The default queue, with each strategy's name, `current_debt` and `max_debt`.
3. For each strategy the calls name: its registration (`strategies()`), `asset()` (a mismatch makes `add_strategy` revert), `totalAssets`, its ERC-4626 limits with the vault as owner (`maxDeposit(vault)` and `convertToAssets(maxRedeem(vault))`), and whether it is itself a V3 vault (an allocator) together with the strategies it allocates to and its `auto_allocate` flag. When an allocator forwards to a strategy the parent vault already funds directly, the line says debt routed through it is an extra vault layer over the same exposure, not diversification.

It then states each proposed value in the vault asset against that state, in batch order: the cap as a share or multiple of `totalAssets`, whether it matches the other queue strategies' caps and the deposit limit, and whether a strategy left out of the default queue can still be withdrawn from (it cannot while `use_default_queue` is true). It also states that funds move only through `update_debt`.

`update_debt(strategy, target_debt)` is a **target, not an amount**. `utils/llm/yearn_v3_batch.py` mirrors the vault's `_update_debt` over a running copy of the vault state, so each call's expected amount reflects what the earlier calls in the batch left. Withdrawals keep `minimum_total_idle` and are capped by what the strategy can redeem. On deposits, the target is capped by `max_debt` and the amount by the strategy's `maxDeposit` and by idle above `minimum_total_idle`. The model also covers shutdown, the "new debt equals current debt" revert and inactive strategies. Each line gives the amount moved, what limited it, and the vault's idle before → after. Previously the line printed `target − current_debt` and the pre-batch idle. A Cap batch that withdrew 26.9M USDC from two Morpho strategies and set Aave's target to 50M was then reported as "deposits 50,000,000 USDC; idle now 0 USDC", and the model flagged a funding gap that cannot exist; the vault deposits the 26.93M it holds. The default queue is tracked through the batch too: `add_strategy(…, true)` appends to it and a revoke removes from it. A later `set_default_queue` is therefore compared against the queue as the batch left it, and any strategy it drops that still holds debt is named with that debt. Yearn's yETH recovery batch (Strategist Safe nonce 3356) registered and funded Flex WETH with 100 WETH, then restored the original queue, leaving Flex funded but out of default withdrawals. The semantics line also spells out `use_default_queue`: `False` only permits custom withdrawal queues, and ordinary withdrawals still use the default queue. A report had called a queue reorder inert because the flag was false. The system prompt treats a unit the Protocol Context states as verified, so the model normalizes `max_debt` without hedging. Failures are best-effort and never block the governance alert.

**DebtAllocator calls.** Debt is usually moved through a `DebtAllocator`, so its `update_debt(vault, strategy, target_debt)` is read as the vault's own `update_debt(strategy, target_debt)`. The allocator call is keeper-gated, forwards with its `maxDebtUpdateLoss`, and runs `process_report` first for a zero target. The context states the allocator and its `maxDebtUpdateLoss`. Before this, a Strategist Safe rebalance made entirely of allocator calls (nonce 3373) got no vault context at all.

**Vaults that hold one another.** A batch can move debt between vaults where one is the other's strategy. In nonce 3373, yvWETH-2 redeemed 270 WETH from yvWETH-1 and moved it into a looper; yvWETH-1 then withdrew 270 WETH from that looper back into Yearn OG WETH. Calls are therefore walked in one global batch order across every vault (`walk_batch`), and each flow is also applied to the inner vault:
- a deposit lands in the inner vault's idle. With `auto_allocate`, the vault then runs `_update_debt(first queue strategy, max)`, as on-chain: within that strategy's `max_debt` and `maxDeposit`, and moving all idle above `minimum_total_idle`, not just the new deposit;
- a redemption is served from the inner vault's idle, then from its default queue in order, capped by what each strategy can return now (these limits are read for every queue strategy of a vault that another vault redeems from);
- before each call, a parent's limit on redeeming from an inner vault is reset to `min(current_debt, the inner vault's exit liquidity now)`. The pre-batch `maxRedeem` goes stale once an earlier call moves the inner vault's idle or queue debt. `maxRedeem` is also owner-specific: a `withdraw_limit_module` can hold one holder below the vault's liquidity, even to 0. A pre-batch limit below `min(position, liquidity)` is therefore kept as a cap (less what the batch redeems), so the refresh can't raise it. A limit the position explains is not a cap: an empty position reads 0 under any module. If the batch deposits into a vault where such a cap exists, the new limit is unknowable. A later redemption from it is then described as "would withdraw up to X", and from that call on, neither vault's later calls nor their after-batch liquidity, exposure or ratios are forecast. Crediting a guessed amount would have made every later balance a guess.

The inner vault's later calls then start from that state. In nonce 3373, yvWETH-1's stETH Accumulator could return nothing, so the redemption drew Yearn OG WETH from 677.20 to 407.20, and call 4 refilled it to 677.20, not 947.20. A held vault the batch never calls is read only for its side of the flow and gets no section of its own. Two further lines:
- A deposit into a strategy outside the default queue says the funds are off the withdrawal path.
- **Exit liquidity** before → after: idle plus what each default-queue strategy can return now. This is what ordinary withdrawals can get. In nonce 3373 it fell from 571.29 to 301.29 WETH (38.2% → 20.1%): the 270 WETH went to a strategy outside the queue, and the 924 WETH accumulator could return nothing. An outside review rated that MEDIUM; ours said LOW without mentioning it. The system prompt now treats a sharp cut (a third or more), or funds reachable only by a manual `update_debt`, as at least MEDIUM.
- **DebtAllocator config** for each pair the batch moves through an allocator (`getStrategyConfig`). A pair with no config (`added = false`) is ignored by automated debt updates. A configured pair compares its target/max ratio with the debt ratio the batch leaves, using the vault's totalAssets after any redemption.
- A vault that holds another vault shows its look-through exposure before → after. A V3 vault keeps no on-chain list of its strategies: only its default queue and the strategies the batch names are known. The rest of its totalAssets (minus idle) is therefore its own bucket ("holdings outside its default queue and this batch"), with a note that it may include strategies listed above, instead of being silently dropped: direct debt plus a pro-rata share of each held vault's strategies. The report had called nonce 3373 a shift "from indirect to direct exposure"; yvWETH-2's looper exposure actually went from 70.53 to 294.60 WETH (4.7% → 19.7%).

### 5f-3. Control Transfer Context (`utils/llm/control_transfer_context.py`)

A call such as `set_management(0xac7D…)` names the new controller by address only. Whether that address is a 6-of-9 multisig, a contract run by a 2-of-4 multisig, or a single key decides how serious the change is. A report once called moving a Funding Distributor from Yearn's 6-of-9 Safe to an Executor contract (managed by a 2-of-4 Safe, with an operator whitelist) just a "pending management handover".

For any protocol, calls that hand over control (`set_management`, `transferOwnership`, `setPendingOwner`, `setGovernance`, `setAdmin`, `set_role_manager`, and similar) and `grantRole(bytes32,address)` get these on-chain facts:

1. **The current holder**, from the target's own `management()` / `owner()` / `governance()` / `admin()` / `role_manager()`.
2. **What each side is**: an EOA, an EOA with EIP-7702 delegated code, a Safe (with its threshold and owner count), or a contract. A contract is followed one hop through its own controller getter (Executor → its `management()` Safe). A contract that exposes `operators` is flagged as acting for whitelisted addresses.
3. **Whether the transfer is two-step**, decided from the call itself, because a pending slot on the target is not enough. BoringOwnable's `transferOwnership(owner, direct, renounce)` has `pendingOwner()` but transfers immediately when `direct` is true. The rules, in order:
   - Nominate-only setters (`setPendingOwner`, …) are two-step.
   - BoringOwnable's call follows its `direct` flag.
   - Otherwise the setter's source decides. Writing only the pending slot (private names like `_pendingOwner` included) means two-step; writing only the role slot means immediate.
   - When a pending slot exists but the source doesn't settle it, the report says "could not be determined" instead of asserting either way. Without a pending slot, the transfer is immediate.
4. **The change in signing threshold** behind control when both sides resolve to a Safe (for example 6-of-9 → 2-of-4, a LOWER threshold).

Involved Safes get `Safe m-of-n` labels. These are applied with `setdefault`, so curated names win. Failures are best-effort and never block the alert.

### 5f-3a. Allowlist Scope Context (`utils/llm/permission_grant_context.py`)

`setKeeper(0x4E44…, true)` names a mapping entry, not a capability. A report on a yHaaS relayer keeper grant called the keeper scope "not shown", yet the verified source is 70 lines long. One of its keeper functions, `forwardCall(address,bytes)`, makes any call as the relayer, so a keeper holds every permission the relayer holds.

For any protocol, setter-shaped calls with an address argument (`set*`, `add*`, `remove*`, `grant*`, `revoke*`, `allow*`, `enable*`, …) are checked against the target's verified Solidity source, following an EIP-1967 proxy to its implementation:

1. **The allowlist written**: an indexed write (`keepers[a] = …`) or an `EnumerableSet` `.add` / `.remove`, followed through one internal call.
2. **The entry points it gates**: external functions that check it against `msg.sender`, whether inline, through a modifier, or through a helper (`onlyExecutor` → `isExecutor(msg.sender)` → `_executors.contains`). Bases in other files of the bundle are included. Each check's polarity is read from its `require` / `if (…) revert` / `return`, so `require(!blocked[msg.sender])` makes a **denylist**: setting the entry BLOCKS the holder and the report lists the entry points it closes. Lists whose checks disagree, or whose outcome can't be read, are skipped.
3. **Arbitrary-call entry points** are flagged when the function sends its own `bytes` argument to its own `address` argument via `.call` / `functionCall` / `delegatecall`. The holder can then use every permission the target holds. When a `require` / `if` or a modifier argument reads the target or the calldata (`require(_target == strategy)`, a selector check), the function is reported as a **restricted forward**, quoting those checks.
4. **The holder**: an EOA, a Safe, or a contract followed one hop to its controller. A contract holder's own arbitrary-call functions are listed with their modifiers, since whoever passes its checks acts with the entry.
5. **Members before → after**, when the contract exposes a no-argument `address[]` getter named after the allowlist (`getExecutors()`). Within a batch, each call starts from the membership the previous call to the same allowlist left, not from a fresh on-chain read.

Allowlists that gate no entry point (`setOwner` writing a plain `owner`) produce nothing. Vyper sources are skipped. Failures are best-effort and never block the alert.

### 5f-3b. Timelock Execution Context (`utils/llm/timelock_execution_context.py`)

A Safe that executes a timelock batch sends the real actions as payloads. Nothing in the calldata says they already sat in a public queue. A report on Yearn's `TimelockExecutor.executeBatch` described four strategy changes as if the Safe were making them directly, without saying they had waited a week in the Yearn TimelockController.

For OpenZeppelin `execute` / `executeBatch` calls, the adapter finds the timelock. That is the target itself, or the `TIMELOCK()` / `timelock()` that a forwarding executor names. It recomputes the operation ID exactly as `hashOperation` / `hashOperationBatch` does, then reads `getTimestamp` and `getMinDelay`. The status is one of: not scheduled (the call reverts), not ready until a given time, ready since a given time (so scheduled no later than ready − delay), or already executed. Only a ready operation is described as having sat in the queue for the delay. For an unscheduled or not-yet-ready one, the prompt says the delay has not been served. Reviewers can then match the operation ID against the timelock alert sent at scheduling.

### 5f-3b-2. Selector Access Context (`utils/llm/selector_access_context.py`)

A selector-scoped grant or revoke says nothing about who else holds the permission. A report on Cap revoking its multisig's `Oracle.setStaleness` warned of "potential disruption to Oracle operations" although the timelock already held it.

For any protocol, `grant*` / `revoke*` calls shaped `(bytes4 selector, address contract, address account)`, in that order as in Cap, are grouped by (access manager, selector, contract). The contract and account come from those positions, never from which address's ABI defines the selector. A selector name counts as verified only when the contract's own ABI defines it; a name from the offline selector table is marked as such. Then, on-chain:

1. **The role id** comes from the manager's own `role(bytes4,address)` getter. Without it, the adapter says nothing.
2. **Holders before** are enumerated with `getRoleMembers` (or `getRoleMemberCount` + `getRoleMember`). When the role is not enumerable, only the accounts the alert names are checked with `hasRole`, and the prompt says other holders may exist.
3. **Holders after** apply the alert's grants and revokes in batch order, including direct `grantRole` / `revokeRole` / `renounceRole` calls on the same manager for the same role id. A revocation that leaves another holder says who keeps the function callable. One that leaves no holder is flagged `NO HOLDER REMAINS`.
4. **Each holder** is described with `describe_controller` (EOA, Safe with threshold, TimelockController with delay and proposer).
5. **The permissioned function's verified source** (natspec and short body) shows what the permission lets its holder do.

### 5f-3b-3. LayerZero Delegate Context (`utils/llm/layerzero_delegate_context.py`)

An OApp's owner is not the only account that controls its messaging. EndpointV2 keeps one delegate per OApp, and the delegate changes send/receive libraries and DVN/executor config, and skips, clears, nilifies or burns inbound messages, directly on the endpoint. For `setDelegate(address)` on a contract whose `endpoint()` answers `delegates(address)`, the adapter states the current delegate, the new one and the OApp owner, each described with `describe_controller`. Several setters on one OApp are modelled in batch order: the endpoint is read once, and each call's current delegate is what the previous call left. Setting the zero address clears the delegate, leaving config changes to what the OApp's own code exposes. It also says how the delegate relates to the owner: when the delegate moves to the owner, the old delegate can act outside the owner's control until the call executes; when it moves away from the owner, the new delegate acts outside the owner's control.

### 5f-3b-4. Timelocks as Controllers, and Sibling Operations

`describe_controller` recognises an OpenZeppelin TimelockController (`getMinDelay()` + `PROPOSER_ROLE()`). It reports the minimum delay (a zero delay is flagged as adding no waiting period) and its proposers. They are enumerated when the timelock is AccessControlEnumerable; otherwise every account the timelock's `RoleGranted(PROPOSER_ROLE, …)` logs name is re-checked with `hasRole`, which is complete because the constructor emits the event too. Only when the logs can't be read are just the addresses the alert names checked, and then the prompt says other proposers may exist. The same method lists who holds `PROPOSER_ROLE`'s admin role and every role above it: `getRoleAdmin` is followed until a role repeats, since a holder of a higher role can grant itself the lower one; when it loops back to `PROPOSER_ROLE`, the proposers count too. A timelock that is the only such holder makes proposer changes wait out its delay; anyone else can add proposers at once, and the prompt says so. A link that can't be read leaves the list incomplete. The minimum delay and all of a timelock's role reads (admin chain, enumeration, log cutoff, `hasRole`) use one block number (a delay that can't be read there is reported as unknown), so a grant landing between two reads can't hide a holder; without a block number no list is marked complete. A single proposer is followed like a contract's controller, so a Safe behind the timelock keeps its threshold in comparisons. The control-transfer, permission-grant, selector-access and LayerZero-delegate adapters all use it. The system prompt tells the model that moving a capability to a timelock proposed to by the same holder adds a safeguard (LOW unless the capability is critical), but only with a non-zero delay, that holder as the complete list's only proposer, and nobody besides the timelock and that holder able to grant the proposer role, that the reverse removes one, and that an open question alone does not raise the tag.

A Safe transaction can schedule several timelock operations, and each gets its own alert. `protocols/timelock/timelock_alerts.py` groups operations by (chain, timelock, transaction) and passes the others to each operation's prompt under "Other Operations in This Transaction" (`utils/llm/sibling_operations.py`), with labelled addresses and named selectors. The model rates only its own operation but can recognise a coordinated change: one operation grants what another revokes. The report lists them in a section of that name after this operation's Call Flow, Current State and Safety Checks. They stay out of Execution Context, which says how this operation runs: there, above the analysis, a sibling's calls read as this operation's own.

### 5f-3c. Yearn Tokenized Strategy Context (`utils/llm/yearn_strategy_context.py`)

Strategy setters (`setProfitMaxUnlockTime`, `setEmergencyAdmin`, `setPerformanceFeeRecipient`, …) live in the shared `TokenizedStrategy` implementation, not in the strategy's own verified source. The generic before-state reader therefore misses most of them. A report on two Grove compounders and a Spark compounder called the Groves' earlier unlock times, admins and fee recipients "not provided". It couldn't say what the 6,279 ysUSDS burned by `setProfitMaxUnlockTime(0)` was, and it missed that every performance fee was already 0.

For calls on a target that answers `apiVersion()` 3.x, `management()`, `lastReport()` and `profitMaxUnlockTime()` (V3 vaults have no `management()`), plus `setCustomStrategyTrigger(strategy, trigger)` on a CommonReportTrigger, the adapter does three things:

1. **Reads the settings**: management, keeper, emergency admin, performance fee and its recipient, unlock time, last report, shutdown, and the deposit gate (`openDeposits()` / `open()`).
2. **Walks the batch in order** and renders each change as old → new: emergency admin, fee recipient (noting a 0% fee pays nothing), performance fee, keeper, the deposit gate, and the current → new custom trigger with the new trigger's `minReportDelay()`. A `report()` says whether its profit unlocks over time or lands at once, using the unlock time set earlier in the batch. Setters declared in the strategy's own source, such as `setAllowed`, are left to the generic before-state reader.
`report()` transfers (reward claims, auction kicks, redeposits) are explained once per section rather than once per strategy.

3. **Explains an unlock time of 0** in full. The strategy burns every share it holds for itself, split into still-locking and already-unlocked shares. The not-yet-unlocked profit is credited to holders at once, with the asset amount and the price-per-share change. From then on each report's profit lands instantly, so the adapter also states who may deposit.

### 5f-3d. Yearn Auction Context (`utils/llm/yearn_auction_context.py`)

Yearn strategies sell reward tokens through a periphery `Auction`: a Dutch auction that offers its **whole balance** of a token on each kick. A lot's total price starts at `startingPrice` and decays `stepDecayRate` bps every `stepDuration` seconds. The lot ends after `auctionLength`, or once the per-token price falls below `minimumPrice`, and whatever is unsold stays in the auction for the next kick. None of this is in the calldata. A Safe batch ran `setMinimumAuctionPrice` + `report()` on two Grove compounders, and its report got three things wrong:
- It said the auction's pricing was untouched; the strategy setter forwards to `Auction.setMinimumPrice`.
- It described a 284k GROVE lot; the auction still held 698k GROVE unsold, so the lot was 983k.
- It could not say what the 880 USDS booked as profit was; it was proceeds of an earlier lot that sold out.

The adapter handles calls on a strategy that answers `auction()` (`report`, `kickAuction`, `setMinAmountToSell`, `setAuction`, and any call with "auction" in its name), and calls on an Auction itself (`setMinimumPrice`, `setStartingPrice`, `setStepDecayRate`, `setStepDuration`, `setReceiver`, `kick`, `sweep`, `enable`, `disable`, `setGovernanceOnlyKick`). An address counts as an Auction when it answers `want()`, `startingPrice()` and `getAllEnabledAuctions()`. For each auction the adapter does three things:

1. **Reads the settings and each enabled lot**: receiver, governance, version, and the pricing settings above. Per lot, it reads the balance pending in the auction (live, or unsold from an expired lot), what the strategy holds and can claim (`claimableRewards()`, only when the auction sells a single token), `minAmountToSell`, and the strategy's idle want with its share of `totalAssets`.
2. **Prices each lot against the market**: DeFiLlama USD prices for the token and want (`utils/defillama.defillama_key`). The floor is then stated as above or below market. Takers don't buy above market, so a floor above it leaves lots unsold.
3. **Walks the batch in order**:
   - Setters render as old → new; the floor change gives its relative size and its position against the market.
   - A kick (direct, or `report()`/`kickAuction()` on the strategy) renders the lot it would offer (unsold + held + claimable), what the whole lot clears for at the floor in force at that point and at market, and how long the decay takes to reach the floor. It flags a strategy whose balance is below `minAmountToSell`.
   - A `sweep` says the tokens leave the sale; a new receiver says proceeds stop reaching the strategy.

Each lot is carried through the batch, not just the settings:
- **Liveness:** recomputed with `Auction._price` under the running settings. Lowering the floor can revive a lot whose decayed price had fallen below the old floor; a later strategy `report()` then does not kick, and its claimed rewards stay in the strategy. A pricing or receiver setter that runs while a lot is live is flagged: Auction 1.0.5 rejects it (`active auction`).
- **Gate:** `setMinAmountToSell` updates the strategy's threshold. A report whose balance after claiming does not exceed it is shown as not kicking.
- **Sweeps:** a `sweep` empties the lot, so a later direct kick of nothing reverts.
- **`disable` / `enable`:** `disable` deletes the lot's state, as `delete auctions[_from]` does on-chain. A live lot then stops blocking setters, and a later kick of that token reverts (`not enabled`). `enable` of an enabled token reverts (`already enabled`).
- **Out-of-range setter values** (Auction 1.0.5: `startingPrice ≤ 1e9`, decay outside 1–9,999 bps, step duration outside 0–auction length, zero receiver) are described as reverting and leave the settings unchanged. The timing math also guards against a zero or 100% decay on other versions.
- **Kicks:** a kick resets the lot to the kicked size. The kick's floor proceeds, opening price and time to the floor use the settings in force at that call.
- **`setAuction`:** routes the strategy's later calls to the new auction, or drops them if it is not a readable Auction. The strategy's held and claimable balances and its `minAmountToSell` thresholds are one shared state per token across all its auctions. Calls from every auction are replayed in transaction order (`walk_auctions`), so `kickAuction` → `setAuction` → `kickAuction` doesn't sell the same tokens twice, a threshold raised before the switch still gates the new auction, and A → B → A attributes each kick to the right auction.

Direct Auction calls take their subject from the first argument; `disable(address,uint256)` appends an index. The strategy's idle want is stated neutrally: a sold lot is one possible source only when the auction pays the strategy.

A strategy setter counts as an auction setter only when its verified body passes the argument straight through (`Auction(auction).setMinimumPrice(_x)`). The name alone is never trusted. Likewise, a `report()` is said to kick only when the strategy's verified `_harvestAndReport` body mentions a kick. Otherwise the line is hedged ("may kick"), because some strategies kick only through a separate keeper call. A failed DeFiLlama call drops the market lines and nothing else.

### 5f-4. PendleSwap Upgrade Context (`utils/llm/pendle_context.py`)

For Pendle alerts on Ethereum and Arbitrum, direct `upgradeTo` and `upgradeToAndCall`
calls to the published PendleSwap proxy (including calls in Safe multisend batches)
receive adapter-specific context. This identifies the optional aggregator leg separately
from markets, PT/YT and SY contracts, and cites a pinned upstream `ActionBase` integration
reference for input pre-funding, output returned to the calling router, aggregator bypass
branches and caller-supplied output constraints. The architecture reference is explicitly
separate from a live execution trace or a claim about current balances or route usage.

The adapter reads `owner()` at the proxy and includes complete, contract-scoped verified
members from both current and proposed implementations: swap dispatch, output handling,
scaling, approvals and the upgrade authorization hook. The verified swap payload/enum and
ownership guard are also included when uniquely resolved in the bundle. This exposes
semantic enum changes despite an unchanged ABI, unsupported scaling reverts, and unchanged
authorization/approval code that a diff alone omits. Missing source or owner reads remain
explicitly unavailable; a replacement with a different contract name is not assumed to
retain PendleSwap behavior. Context is rendered in the prompt and sets no
fixed risk tag or storage-safety verdict. Nested governance wrappers are not resolved by
this adapter.

The summary critique also checks functional claims against supplied code: removing a
scaling branch does not establish removal of unscaled routes, and an UNKNOWN storage
verdict is not evidence that collisions are more likely.

### 5g. Adapter Registry (`utils/llm/protocol_context.py`)

Adapters register in `_ADAPTERS`; `resolve_protocol_context()` fans one call out to all of them and merges the rendered prompt text, introduced addresses, and address labels. Each adapter guards itself, so registration order carries no meaning. An adapter that raises, while resolving or while rendering, is logged and skipped (with its addresses and labels) rather than dropping the alert. Most guard on protocol and chain. The Yearn V3 adapter guards on call shape and `apiVersion()`; the tokenized-strategy and auction adapters on call shape and their getters. The control-transfer, allowlist-scope and timelock-execution adapters guard on call shape alone.

Adapters receive the inner calls of executed governance wrappers too. `expand_executed_calls()` keeps each wrapper and splices in its decoded inner calls (`execute`, `executeBatch`, `executeTransaction`, up to two levels deep). Address labels are collected over the same list. Scheduling wrappers are not expanded, because their inner calls run in a later transaction. Before this, a Safe batch registered Flex inside a timelock `executeBatch` and then funded it in a top-level `update_debt`. The V3 adapter never saw the registration and reported the funding call as "REVERTS — inactive strategy". The model then flagged the context as contradicting the simulation. The executing address (the Safe) is labeled as well, so it no longer appears unlabeled in the reference table.

### 6. LLM Prompt & Completion (`utils/llm/ai_explainer.py`)

The prompt is split into a **system** prompt (static instructions) and a **user** prompt (per-tx context).

**Measuring cost.** API providers record the latest call's `LLMUsage`: input tokens (cached ones included), cached input, cache writes, output, and latency. The fallback chain forwards the answering provider's usage and clears its previous model and usage before every call. The explainer keeps one `StageUsage` per call on `Explanation.stages`: `summary`, `critique-N` (`pass`, `revised` with the revised TLDR, or `empty` when the critic returned nothing and the draft was kept) and `detail`. One per-alert usage line includes each stage's model, outcome and token counts, plus the total generation time, including when the summary is empty. Empty responses still count toward usage, even though their models are omitted from the gist header.

Venice applies automatic prefix caching and reports it as `prompt_tokens_details.cached_tokens`. Anthropic reports cache reads and writes separately; the provider folds them into the same fields.

Measured on two Strategist Safe batches pinned to their alert blocks (8 runs, Venice deepseek-v4-flash at $0.138/M input, $0.028/M cached, $0.275/M output):
- about **$0.003 and 48 s per alert**;
- the detail stage takes 69% of the latency;
- every critique passed in round 1.

The stages use different system prompts (JSON note, format reminder, none), so the shared context is cached only between identical prefixes.

**Keeping the context lean.** Each LLM call resends the whole context, so repetition costs on every call:
- Semantics shared by every vault or auction (V3 `update_debt` and queue rules, Dutch-auction mechanics) are stated once per Protocol Context section; each vault or auction keeps only its own numbers.
- Simulation results drop `Transfer` events when token transfers are listed, since they restate them.
- The preamble separates values read on-chain (verified) from the adapters' forecasts (amounts moved, lots, after-batch liquidity, exposure and ratios). Where the simulation differs, the simulation wins.

The auction mechanics are worded as they work: takers buy near market as the price falls, and the floor only bounds an unbid lot. A loss-framed sentence ("the gap is the most a sale can give away") tipped a routine floor change to MEDIUM in 3 of 4 samples; the baseline did so in 1 of 4. Measure changes like these on pinned historical batches (an anvil fork at the alert block, Tenderly at that block, historical prices), with several samples per side: risk tags vary from run to run. `complete(prompt, system_prompt=...)` passes the system block via the provider's native system role, which improves instruction-following and lets the Anthropic provider mark it `cache_control: ephemeral` — repeated alerts within the cache window pay for the (large) instruction prompt only once. The static block (`SYSTEM_INSTRUCTIONS`) enforces brevity:

- Starts with a verb, no "This transaction…" preamble
- Trailing risk tag in caps (LOW / MEDIUM / HIGH / CRITICAL)
- Summary is plain text (it goes to Telegram); the detail is markdown and must render **every address as a block-explorer hyperlink**, copied verbatim from the prompt's `--- Address Links ---` section so the model never assembles an explorer URL or picks the wrong chain's explorer
- Refuses to assume parameter units from function name alone; uses the Related Tokens section's decimals when exactly one token resolves, and hedges only when zero or several do. An ERC-4626 `assets` argument takes the target's `asset()` token even when several resolve. An ambiguous value is quoted raw — no assumed-scale figure such as "at 1e18" in the summary, where it read a ~500k USDC commitment as dust — with candidate decimals discussed only in the detail
- Treats token-denominated amounts in the Protocol Context as authoritative, and the self-critique pass accepts them as supported units
- Trusts source-context natspec over prior assumptions, and a shown function body over the natspec. An external call in the body changes the other contract too. A natspec claim about what other code enforces is unverified unless that code is shown
- Explains a pattern repeated across contracts once, then gives each contract's own numbers
- Takes a unit stated by a Protocol Context section as verified, even when Related Tokens lists several candidates
- Never calls a contract audited, low-fee, or safe unless a prompt section says so — a label is not evidence
- Quotes concrete before→after deltas when state reads are available
- Flags any divergence between a proposal's **stated intent** and the decoded actions

When a `description` is passed to the explainer, it renders under `--- Stated Intent (proposal description) ---` and the LLM compares stated intent against the calldata, flagging undisclosed role/ownership/upgrade or fund-movement changes.

Example assembled prompt:

```
System (sent via native system role, cached):
        You are a DeFi risk analyst writing alerts for a monitoring team...
        (brevity rules, unit-interpretation rules)

Protocol: AAVE
Contract: Aave Governance V3
Target: 0x...

--- Execution Context ---             (optional, e.g. for DELEGATECALL via MultiSendCallOnly)
Outer call is DELEGATECALL from the Safe (0x...) into ...

--- Other Operations in This Transaction ---  (optional, timelock alerts: sibling operations)
- Operation 0x...: fn(args) on 0x... (Label)

--- Stated Intent (proposal description) ---  (optional, when a description is supplied)
Upgrade the pool implementation to add an emergency pause.

--- Decoded Calldata ---
Call 1: upgradeTo(address)
  address: 0xNewImpl

--- Address Links (use these exact markdown links in the detailed report) ---
- [`0xProxy`](https://etherscan.io/address/0xProxy) (PoolAddressesProvider)
- [`0xNewImpl`](https://etherscan.io/address/0xNewImpl)

--- Shared Across Batch ---           (optional, for batch txs with uniform args)
  arg[0] (address) is identical across all 4 calls: '0x...'

--- Contract Source Context ---       (Etherscan natspec)
Contract: PoolAddressesProvider
/// @notice Updates the impl of pool...
function upgradeTo(address newImpl) external onlyAdmin { ... }

--- Current State (before this call) ---
On 0x...:
  poolImpl = 0xOldImpl  // current value, type: address

--- Proxy Upgrade ---
This is a PROXY UPGRADE on 0xProxy.
Current implementation: 0xOldImpl
New implementation: 0xNewImpl

Old: 0xOldImpl (PoolImplV1)
New: 0xNewImpl (PoolImplV2)

Functions added (2):
  + emergencyPause() external onlyOwner
  + setOracle(address) external onlyOwner

Storage layout safe (append-only). New state vars at end:
  + address public oracle

--- Safety Checks ---                 (optional, deterministic seatbelt-style checks)
- 0xNewImpl is UNVERIFIED on Etherscan — source is not published; the call cannot be inspected.

--- Simulation Results ---
Simulation: SUCCESS
Gas used: 50,000
...
```

The full prompt is logged at INFO level for debugging.

### 7. Two-Stage Generation: Summary, then Detail Derived From It

`_generate_explanation()` produces the `Explanation` dataclass (`summary` → Telegram, `detail` → wrapped into `report` → Wavey Gist) in two stages so the two artifacts the team sees can never disagree on the headline number or risk verdict:

1. **Summary (authoritative).** `_generate_summary()` produces just the `summary` + `risk_tag`.
2. **Detail (derived).** `_expand_detail()` then writes the full report *from* the confirmed summary (`DETAIL_EXPANSION_TASK`), required to stay consistent with its magnitudes and risk level.

This fixes a failure mode where the model, generating both fields jointly, did the same decimal arithmetic twice and disagreed — e.g. a `~50.8k` summary while the report correctly showed `~50.78`. With the summary fixed first and the detail expanded from it, the linked report can elaborate the reasoning but cannot contradict the headline. (The deterministic **Token Flows** section makes the number correct in the first place; this stage keeps the two outputs in sync.)

**Structured summary (preferred).** When the provider advertises `supports_structured_output`, stage 1 is requested as JSON matching `SUMMARY_SCHEMA`:

```json
{ "summary": "Upgrades AAVE pool impl 0xOld → 0xNew. Verify audited.",
  "risk_tag": "MEDIUM" }
```

`risk_tag` is `enum`-constrained to `LOW/MEDIUM/HIGH/CRITICAL`, so the Telegram tag is always valid — no regex extraction. OpenAI-compatible providers use `response_format: json_schema`; the Anthropic provider uses a forced tool call. `_explanation_from_json` maps the object to `Explanation`, appending `risk_tag` to the summary if the model didn't inline it. Stage 2 (`_expand_detail`) is a plain `complete()` call whose prompt carries the confirmed summary.

**Text fallback.** If structured output is disabled, fails, or returns an empty summary, stage 1 falls back to a single `complete()` call returning a joint `TLDR:`/`DETAIL:` block:

```
TLDR: Upgrades AAVE pool impl 0xOld → 0xNew. Verify audited. MEDIUM.

DETAIL:
Calls upgradeTo(address) on the AAVE pool proxy...
```

`_parse_explanation()` splits this with tolerant regex (handles `### DETAIL`, `**TLDR:**`, etc.); if the format isn't followed, the whole response becomes the summary (backward compatible). This degraded path keeps both fields from one completion and skips the separate expansion unless a later summary revision invalidates the detail.

If structured output is disabled and refine revises the summary, the original detail is discarded (so summary and detail cannot diverge) and **one** extra completion regenerates detail from the final summary. An immediate `PASS` keeps the original detail with no extra call. Expansion failure leaves the revised summary in place and does not resurrect stale detail.

A call or batch whose every payload failed to decode never enters this path: it produces a deterministic Telegram summary (no LLM calls, no risk tag, `detail=""`). Up to `MAX_INLINE_UNDECODED_CALLS` (3) entries name their target and native value in the summary itself, so no gist is published — it would only restate the alert, and governance calls carry no value almost always. A gist is still published when the summary cannot carry everything: more entries than the cap, or an execution `context_note`, proposer `description`, or safety note attached to the batch. Zero native values are omitted everywhere, matching the decoded path.

Structured output is controlled by `LLM_STRUCTURED_OUTPUT` (per-provider default: on for `anthropic`/`openai`/`venice` — all verified live — off for `groq`/custom, since JSON-schema support varies by backend).

### 8. Optional Refine Pass

When `refine=True` is passed to `explain_transaction` / `explain_batch_transaction`, a second LLM call (`_refine_summary`) critiques the **summary** against a checklist (verb-leading TLDR, supported units, risk-magnitude consistency) and revises only if it finds concrete issues. It runs *before* detail expansion — the summary is authoritative, so it's the artifact worth refining; the detail is then derived from the revised summary. Hard rules forbid introducing new unit assumptions, removing hedges, escalating LOW out of caution, or style-only churn. Falls back to the draft on `PASS`, on any `LLMError`, or on an empty revision. Always uses the text path.

Cost: ~1 extra LLM call per alert when enabled. Default is **off**.

### 9. Output Formatting

`format_explanation_line()` uses only the summary for the Telegram message:

```
🤖 *AI Summary:*
Upgrades AAVE pool impl 0xOld → 0xNew. Verify audited. MEDIUM.
[Full details](https://gist.wavey.info/abc123)
```

The "Full details" link points to a Wavey Gist upload of the **full report**
(`Explanation.report`, built by `utils/llm/report.py`). The gist is titled
`<contract> - <DD/MM/YYYY HH:MM> - <RISK>` (UTC, e.g.
`Infinifi Shorttimelock - 11/08/2026 10:00 - LOW`) so a list of reports is
scannable; it falls back to the protocol name, then `AI Transaction Analysis`.
When no report was built (e.g. an explanation generated without report context),
the bare detail is published under the fallback title instead.

### 10. Gist Report (`utils/llm/report.py`)

The gist is the artifact a reviewer actually opens, so it carries more than the LLM's prose:

```markdown
- **Protocol:** INFINIFI
- **Contract:** Infinifi Shorttimelock — [`0x4B17…7c32`](https://etherscan.io/address/0x4B17…)
- **Chain:** Mainnet (chain id 1)
- **Risk:** MEDIUM
- **Model:** codex-cli:gpt-6.2-sol / claude-cli:claude-opus-5-5
- **Time:** 10.0s

## Summary
Registers a new type-2 farm in FarmRegistry. …

## Analysis
<the LLM detail>

## Call Flow
**From:** [`0x4B17…7c32`](https://etherscan.io/address/0x4B17…)

1. **`addFarms(uint256,address[])`** on [`0xF5f2…6119`](https://etherscan.io/address/0xF5f2…) (FarmRegistry)
   - `uint256 _type`: `2`
   - `address[] _farms`:
     - [`0x79e1…971f`](https://etherscan.io/address/0x79e1…)
```

Safe alerts add two lines after the chain: **Nonce** (the queued Safe nonce, including 0) and **Safe URL** (a link to that Safe's queue on app.safe.global). Other reports omit both. Neither line is part of the model prompt. A gist that would not otherwise be published — a small undecoded batch with no execution context, stated intent, or safety note — stays unpublished; the Telegram message already carries the nonce and the queue link.

The header's **Model** line lists the distinct models that produced a summary, revision, passing critique or detail, in first-use order. Failed and empty responses do not add a model to that line. Model identifiers are escaped as single-line Markdown text. Claude's CLI reports its resolved model in the event stream: the provider reads the last assistant message's `model`, or the initialization event's `model` when no assistant model is available. This resolves aliases such as `opus` without another CLI call. If neither event reports a model, the label uses `LLM_CLAUDE_MODEL` or `claude-cli`.

Codex reads the resolved model slug from its `codex_otel.trace_safe` diagnostics, preferring the `codex.conversation_starts` event, and uses the destination of any reroute reported in the JSON event stream. The report shows a label such as `codex-cli:gpt-6.2-sol`, matching Claude's `claude-cli:<model>` format. If a reroute is reported but its destination cannot be parsed, the label is `codex-cli:rerouted` so the requested model is not credited with the answer. If the CLI supplies neither signal, the provider logs a warning once and the label uses `LLM_CODEX_MODEL` when set and `codex-cli` otherwise. INFO and lower trace lines are removed from stderr quoted in errors; WARN and ERROR lines are kept.

**Time** measures total LLM generation time, including retries and refinement, and excludes context gathering and gist upload. These fields are omitted for deterministic reports that do not use an LLM.

The report can end with a code-generated `## Reference` table after Call Flow. It lists only the addresses the rest of the report does not already link: the executor, alert contract, call targets, calldata arguments (nested calldata included) and addresses resolved by protocol adapters, minus any that appear in the body above it. The table is omitted when nothing is left.

```markdown
| Address | Label | Role |
|---|---|---|
| [`0xE4C72b4dE5b0F9ACcEA880Ad0b1F944F85A9dAA0`](https://etherscan.io/address/0xE4C72b4dE5b0F9ACcEA880Ad0b1F944F85A9dAA0) | New Silver Series 2 DROP | Protocol context |
```

It used to list every address with a Description column that restated the call flow ("Passed as `_asset` to `setOracle`"). That doubled the report without adding information. The DETAIL prompt likewise asks for limitations once, in a final `### Not verified` list of at most four bullets. It also asks for no standalone address lists and no tables repeating Current State. A report had spent about 40% of its text on per-paragraph caveats.

**Call Flow is built in Python, not asked of the LLM** — it comes straight from the
input calls (`CallEntry` per call: original 1-based index, target, signature or
undecoded status, ABI parameter names, ETH value, raw calldata, nested `bytes`
payloads unwrapped up to `MAX_BYTES_RECURSION_DEPTH`). Unknown selectors and empty-calldata calls stay in the flow with their original
index so they cannot disappear or renumber later calls. Empty calldata is labeled
as having no function selector; intended native value is shown but not asserted
as delivered. Single-call `explain_transaction` uses the same deterministic
summary/report path as an all-unknown batch (zero LLM calls, empty detail, no
risk tag). Arrays and tuple/struct
arguments are decomposed recursively (`array_element_type` / `tuple_component_types`),
so an address inside a `MarketParams`-style struct is still rendered as a link and
still reaches label lookup and the Address Links section — `iter_address_values()`
walks the same type structure for collection. Every address is rendered
full-length (never truncated) as a link to the chain's explorer from
`EXPLORER_URLS`, annotated with its contract label / token symbol when known;
chains with no configured explorer degrade to plain code spans.

`format_explanation_line` publishes when `report` or `detail` is nonempty, so a
deterministic report with empty LLM detail still gets a Full details link.

`format_address_links_block()` reuses the same renderer to give the LLM the exact
markdown link for each address in the transaction — that's what makes the
"always hyperlink addresses" rule reliable in the generated analysis.

The header's **Contract** line links to `ReportContext.label_address`, which
defaults to the executing timelock/Safe (`from_address`). Safe multisend batches
label the *utility* contract instead, so `_explain_safe_tx()` passes the outer
target as `label_address` in that path.

## Configuration

All configuration is via environment variables:

| Variable | Default | Description |
|---|---|---|
| `LLM_CLI_PROVIDERS` | `none` | Explicit CLI opt-in: `codex`, `claude`, or `codex,claude`; `none` uses the API only (see [Provider Order](#provider-order-cli-first-then-api)) |
| `LLM_CLI_TIMEOUT` | `300` | Seconds per CLI completion before it counts as unavailable |
| `LLM_CODEX_MODEL` | *(CLI default)* | Model passed to `codex exec --model` |
| `LLM_CLAUDE_MODEL` | *(CLI default)* | Model passed to `claude --model` |
| `LLM_PROVIDER` | `venice` | API provider name: `venice`, `groq`, `openai`, `anthropic`, or custom |
| `LLM_API_KEY` | *(required without a CLI)* | API key for the LLM provider. Optional when a CLI is available |
| `LLM_MODEL` | `deepseek-v4-flash` | Model identifier |
| `LLM_BASE_URL` | *(per provider)* | API base URL (not needed for anthropic) |
| `LLM_STRUCTURED_OUTPUT` | *(per provider)* | `true`/`false` to force JSON-schema output. Default: on for anthropic/openai/venice (all verified live), off for groq/custom |
| `LLM_CREDIT_ALERT_THRESHOLD_USD` | `1` | Venice only: alert when what the key can still spend (DIEM + bundled credits + USD) drops below this (see [Credit Alert](#credit-alert)) |
| `WAVEY_GIST_API_KEY` | *(required for Wavey links)* | API key for publishing detailed AI reports and proxy upgrade source diffs to Wavey Gist |
| `ETHERSCAN_TOKEN` | *(optional)* | Etherscan v2 multichain API key for verified-source fallback |
| `TENDERLY_API_KEY` | *(optional)* | Tenderly API key for simulation |
| `TENDERLY_ACCOUNT` | `yearn` | Tenderly account slug |
| `TENDERLY_PROJECT` | `sam` | Tenderly project slug |

### Provider Order: CLI First, Then API

`get_llm_provider()` builds a chain and tries it in order:

1. **Codex CLI** (when opted in): `codex exec --sandbox read-only --json`, prompt on stdin, `--output-schema` for structured output. Shell, browser, image, handoff, apps, plugins, hooks, web search and MCP servers are disabled.
2. **Claude Code CLI** (when opted in): `claude -p --permission-mode dontAsk --tools "" --output-format stream-json`, system prompt via `--system-prompt-file`, `--json-schema` for structured output. Built-in tools and MCP servers are disabled.
3. **API provider** from `LLM_PROVIDER` / `LLM_API_KEY` (below).

The API provider is used by default. When CLIs are explicitly enabled, they run on their own login/subscription, so the metered API key is only spent when those CLIs are out of credits or broken. Details:

- A CLI is skipped when its binary isn't on `PATH`. With nothing on `PATH` and no API key, the factory raises `LLMError` and alerts ship without an AI summary, as before.
- An API provider that fails to initialize (SDK not installed, no `LLM_BASE_URL` for a custom provider) is logged and dropped when a CLI is available, so it can't block the CLIs. With no CLI, the error is raised as before.
- The CLIs get exactly the same context as the API: the full per-transaction prompt (decoded calldata, source, before-state, simulation, protocol adapters) and the same system prompts. Only the transport differs.
- Each call runs in a fresh temp directory, so neither agent loads this repo's AGENTS.md/CLAUDE.md. Host-level agent config is stripped where the CLI supports it:
  - Claude: `--setting-sources "" --disable-slash-commands --strict-mcp-config --no-session-persistence --tools ""`. `--strict-mcp-config` with no `--mcp-config` loads no MCP servers, and `--tools ""` removes the built-in tools.
  - Codex: `--ephemeral --ignore-user-config --ignore-rules --strict-config --sandbox read-only`, feature disables, `web_search="disabled"` and `cli_auth_credentials_store="auto"`. Ignoring the user config keeps its MCP server definitions from loading; the credential store setting is passed again because ignoring the config also drops it, and the file-only default misses a login kept in the OS keyring. Keep global `~/.codex/AGENTS.md` and `~/.agents/skills` empty for the monitoring user; the CLI has no supported switch to suppress them.
- Both CLIs are text-only summarizers. The app gathers all chain data (decoded calls, source, state, simulation, protocol adapters) before the call; if a summary needs more, add the read to the context gathering rather than giving the agent a tool.
- The child receives only process basics and its CLI authentication variables. RPC, Etherscan, Telegram, Tenderly and application LLM API credentials are omitted.
- Codex JSONL and Claude stream JSON are inspected after each run. Any tool event marks that CLI unavailable and uses the next provider; Codex's `todo_list` plan items and Claude's internal `StructuredOutput` formatting event (schema-constrained responses only) are not tools. Non-JSON lines such as CLI warnings are skipped; output with no events or no final result fails only that call.
- A non-zero exit, timeout, missing binary, or Claude `is_error` result (auth, rate limit, no credits) raises `LLMUnavailableError`. `FallbackProvider` then drops that CLI **for the rest of the process**, so a dead CLI isn't retried on every stage of every alert. CLIs are always wrapped in `FallbackProvider`, even a lone one with no API key, so this tracking applies there too. A bad response (empty text, invalid JSON) only falls through for that one call.
- Each CLI runs as the leader of its own process group. The whole group is SIGKILLed on timeout and after the CLI exits, so commands the agent spawned can't outlive the call. The group sits outside the script's own, so scripts wrapped in `run_with_alert` also kill it on SIGTERM, which is how the automation runner stops a task at its timeout. Output goes to temp files, not pipes, so a backgrounded child holding stdout can't stall a finished call until the timeout.
- Codex has no system-prompt flag, so the system prompt is prepended to the stdin prompt in a `<system_instructions>` block.
- With DEBUG logging enabled, `LLM attempt: provider=… operation=…` logs each fallback attempt using the provider class, because the resolved model is only known after the call. The per-alert INFO usage line identifies each stage's answering model. The gist header lists models with useful responses, so a fallback during critique or detail cannot hide the model that wrote the summary.

**Security note.** The prompt contains attacker-influenced text (proposal descriptions, verified source, labels). With no tools, an injection can only change the summary text, not run commands or make requests. The tool restrictions are CLI flags, so a CLI update that changes their meaning would weaken them; event auditing detects unexpected tool calls after the fact and cannot undo one. Both CLIs still run as the monitoring service's Unix user. Keep `LLM_CLI_PROVIDERS=none` until tested in the target service.

**Deployment.** `deploy/systemd/monitoring.service` puts `~/.local/bin` on `PATH`, where both CLIs install. It keeps `ProtectHome=read-only` but makes the CLIs' state writable (`~/.codex`, `~/.claude`, `~/.claude.json`), since Codex refuses to start on a read-only home (`Read-only file system (os error 30)`). Those paths are optional (`-` prefix), so a host without the CLIs still starts and uses the API provider. To use a CLI on the VPS, install it and log in as the deploy user (`codex login`, `claude login`), then re-run `deploy/install.sh` or re-render the unit and run `sudo systemctl daemon-reload && sudo systemctl restart monitoring`. Set `LLM_CLI_PROVIDERS=codex` or `claude` only for an explicit trial; unset it or use `none` for API-only operation.

### Supported API Providers

| Provider | Base URL | Default Model | Package |
|---|---|---|---|
| Venice.ai | `https://api.venice.ai/api/v1` | `deepseek-v4-flash` | `openai` |
| Groq | `https://api.groq.com/openai/v1` | `openai/gpt-oss-safeguard-20b` | `openai` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` | `openai` |
| Anthropic | *(native API)* | `claude-haiku-4-5-20251001` | `anthropic` |
| Custom | Set `LLM_BASE_URL` | Set `LLM_MODEL` | `openai` |

The `openai` and `anthropic` packages are optional dependencies. Install with:

```bash
uv pip install 'monitoring-scripts-py[ai]'
```

### Credit Alert

`utils/llm/credits.py` checks the Venice balance at the start of every Safe and timelock run. When credits run out, every completion fails and alerts go out with no AI summary, and nothing else reports it.

- Reads `GET /api_keys/rate_limits`, which works with the inference key. `/billing/balance` needs an admin key.
- Venice reports what the key can still spend: the lower of the account balance and what's left of the key's daily spend limit. A low reading can mean the account is nearly empty or the daily limit is nearly used up (it resets at 00:00 UTC). The alert names both causes and shows the reset time.
- Alerts when DIEM + bundled credits + USD (all three are spendable, in that order) is below `LLM_CREDIT_ALERT_THRESHOLD_USD` (default $1), or when Venice reports `accessPermitted: false`.
- Sends to the internal errors channel via `send_error_message`, labelled `yearn`, stored under `yearn-internal`.
- Sends at most one alert every 24h while the balance stays low. A top-up clears the cooldown, so the next drop alerts right away.
- Still runs when a CLI answers first. The Venice key is the last-resort fallback, so it should stay funded.
- Does nothing for other providers or when no key is set. Never raises: a failed balance read, cooldown write or alert send is logged and the monitor carries on. A failed send retries on the next run.

## Module Structure

```
utils/llm/
├── __init__.py              # Exports: LLMProvider, get_llm_provider
├── ai_explainer.py          # Orchestrator: decode → fetch context → prompt → explain
├── anthropic_provider.py    # Anthropic (Claude) native API provider
├── base.py                  # Abstract LLMProvider base class + LLMError / LLMUnavailableError
├── cli_provider.py          # Tool-free Codex and Claude Code CLI providers
├── credits.py               # Venice low-balance alert, run at the start of Safe/timelock monitors
├── factory.py               # Provider factory: CLI-first chain from env config + singleton
├── fallback.py              # FallbackProvider: tries providers in order, drops unavailable ones
├── infinifi_context.py      # Infinifi adapter: escrow → farm, custody, setRate APR, whitelist calls
├── infinifi_oracle_context.py # Infinifi setOracle: price in reference units, wrapped feed, heartbeat
├── infinifi_farm_context.py # Infinifi farms: swap-pair min-output ratio, enableAssets oracle, PT discount
├── openai_compat.py         # OpenAI-compatible provider (Venice, OpenAI, etc.)
├── pendle_context.py        # PendleSwap upgrades: router integration, owner, complete source members
├── protocol_context.py      # Registry fanning one call out to every protocol adapter
├── report.py                # Gist report: metadata header + deterministic call flow + analysis
├── threejane_abi.py         # 3Jane checked-in ABIs + verified-ABI probes (proxy-aware)
├── threejane_account_context.py # 3Jane LCC bounces and USD3 supply-cap exemptions
├── threejane_context.py     # 3Jane adapter: hashed config keys/roles, rewards distribution mode
├── yearn_v3_context.py      # Yearn V3 adapter: vault state, queue, caps, DebtAllocator calls, look-through exposure
├── yearn_v3_batch.py        # Yearn V3 _update_debt model: expected amounts through a batch, flows into inner vaults
├── yearn_strategy_context.py # Yearn tokenized strategies: settings old → new, unlock-time burn, deposit gate
├── yearn_auction_context.py # Yearn Auctions: floor vs market, pending lots, kick size, idle proceeds
├── control_transfer_context.py # Who gains control: current vs new holder, Safe thresholds, two-step
├── permission_grant_context.py # Allowlist scope: gated entry points, arbitrary-call forwarders, holder
├── timelock_execution_context.py # Timelock execute calls: operation ID, delay, scheduled/ready status
└── README.md                # This file

utils/eth_view.py            # One raw eth_call view read, None when the getter is missing or reverts
utils/related_tokens.py      # Token discovery from a contract's own zero-arg address getters
utils/source_context.py      # Shared Sourcify and Etherscan source fetch, source extraction and proxy follow
utils/verified_contract.py   # Structured verified record: per-file sources, settings, ABI, target
utils/on_chain_state.py      # Before-state reader (auto-generated getters, mappings, diamond storage)
utils/proxy.py               # Impl resolution (EIP-1967, zeppelinos, beacon, getters), EIP-1167 clone decode, upgrade detection (direct + nested), alert lines
utils/impl_diff.py           # Old-vs-new impl diff: ABI surface, bodies, files, settings, storage, unvalidated items
utils/source_diff.py         # Whole-bundle file diff, compiler-settings diff
utils/linked_libraries.py    # Actual linked-library addresses: declaring file, confirmed against runtime bytecode
utils/link_evidence.py       # Whether runtime bytecode proves a library address linked, unused or neither
utils/library_diff.py        # Source diff and storage coverage of the deployed linked libraries
utils/source_pair.py         # Reads both sides of a comparison from one source provider
utils/abi_surface.py         # Canonical-signature external surface diff from two ABIs
utils/solidity_text.py       # Brace-aware, contract-scoped scanning of one Solidity file
utils/sourcify_layout.py     # Sourcify compiler storageLayout fetch + cache
utils/storage_layout.py      # Slot/offset/type-shape layout comparison (COMPATIBLE/INCOMPATIBLE/UNKNOWN)
utils/storage_scope.py       # Code that can touch proxy storage: inheritance chain + reachable library functions
utils/storage_access.py      # Slot accessors (with bounded root resolution), raw sload/sstore, delegatecall
utils/namespaced_storage.py  # Non-positional storage: namespaces, roots, gaps and conflicts
utils/tenderly/simulation.py # Tenderly Simulation API client
utils/revert_decoder.py      # Revert payload → Error(string) / Panic / custom error from a verified ABI
utils/calldata/              # Selector resolver + ABI decoder + governance wrapper unwrapping (wrappers.py)
safe/multisend.py            # Safe multisend inner-call extractor, simulatable check, DELEGATECALL context note
```

## Integration Points

- **Timelock alerts** (`timelock/timelock_alerts.py`): Calls `explain_transaction()` or `explain_batch_transaction()` for each scheduled operation. Empty and short payloads still reach the explainer; callers no longer drop them on `len(data) >= 10`.
- **Safe alerts** (`safe/main.py`): Routes through `_explain_safe_tx()`, which detects `operation=DELEGATECALL` multisend batches and dispatches to `explain_batch_transaction()` with a DELEGATECALL context note. The batch is bundle-simulated from the Safe unless an inner transaction is itself a DELEGATECALL. Plain CALL Safe txs use `explain_transaction()`. Empty and short targeted payloads are explained the same way as decoded calls.
- Both call sites use `format_explanation_line()` to append the AI summary to Telegram messages.
- Both call sites can opt into the refine pass per-protocol by passing `refine=True` to the explainer.

## Eval Harness

`tests/eval/` guards the prompt/pipeline against regressions with real mainnet fixtures (`fixtures.py`) and tolerant assertions — a risk tag within an acceptable band plus required/forbidden substrings, since LLM output isn't deterministic.

It makes live LLM + Etherscan + RPC calls (costs money), so it's **excluded from the default test suite**. Run it after prompt or pipeline changes:

```bash
python -m tests.eval.run_eval                          # standalone report, non-zero exit on failure
RUN_LLM_EVAL=1 python -m pytest tests/eval -v          # same cases as parametrized tests
```

Add a fixture whenever a prompt change fixes a specific failure mode (e.g. the intent-mismatch case asserts a misleading "no changes" description can't downgrade a real parameter change below MEDIUM).
