# LRT Pegs

## Exchange rates

Checks the main liquidity pools of LRTs to detect depegging, such as ETH+/WETH and ETH+/ETH pools in Curve. The bot monitors pool balances and sends a message if they become massively unbalanced.

### Curve pools

Curve pools that are checked are:

- ETH+/WETH
- weETH-WETH
- OETH/ETH
- stETH/ETH (Lido) — canonical wstETH-vs-ETH depeg gauge; wstETH deterministically wraps stETH

### Fluid pool

The hourly weETH/ETH pool-balance check is paused until the Pegs Telegram destination is configured.

### Uniswap V3 pools - DISABLED ⚠️

Uniswap V3 pools that are checked are:

- weETH-WETH

### Lombard Finance (LBTC)

[RedStone `LBTC_FUNDAMENTAL` feed](https://etherscan.io/address/0xb415eAA355D8440ac7eCB602D3fb67ccC1f0bc81) reports the LBTC/BTC redemption rate. LBTC is yield-bearing, so a healthy value is above 1 and changes regularly. It was 1.00677 on 2026-12-21, close to `getRate()` on the [LBTC token](https://etherscan.io/address/0x8236a87084f8B84306f72007F36F2618A5634494). The [RedStone docs](https://docs.redstone.finance/docs/technical-reference/data-quality/lombard-lbtc/) still describe an upper cap of 1, which the feed no longer follows.

If the value changes between 2 blocks, we get notified by [Tenderly alert](https://dashboard.tenderly.co/yearn/sam/alerts/rules/eca272ef-979a-47b3-a7f0-2e67172889bb). A change alone does not mean LBTC is undercollateralized. Check whether the rate dropped, and by how much.

The feed does not follow the market price, so it will not show a depeg. The market price is checked by the [on-chain oracle monitor](../stables/README.md#on-chain-oracles-oraclespy-hourly).

### Origin Protocol (superOETH)

Origin monitoring runs on both Mainnet and Base and combines 3 checks:

- Wrapped share price check: reads `convertToAssets(1e18)` for wrapped OETH and alerts if it drops vs cached previous value.
- Redeem parity check: expected redeem value is `1e18` (1:1 with ETH).
- Vault backing check: computes `backing_ratio = totalValue / totalSupply` (scaled to `1e18`) and alerts if it drops below `1e18`.

This check runs hourly.

## Governance

### Ether.fi (eETH)

[eETH](https://etherscan.io/address/0x35fA164735182de50811E8e2E824cFb9B6118ac2) contract is upgradable proxy. Owner of the contract [Timelock](https://etherscan.io/address/0x35fA164735182de50811E8e2E824cFb9B6118ac2#readProxyContract#F10), address: 0x9f26d4c958fd811a1f59b01b86be7dffc9d20761. Monitored by [internal timelock monitoring](../timelock/README.md) for CallScheduled events.

### Kelp DAO (rsETH)

[rsETH](https://etherscan.io/address/0xA1290d69c65A6Fe4DF752f95823fae25cB99e5A7#code) contract is upgradable proxy. Owner of the contrat [Timelock](https://etherscan.io/address/0x49bd9989e31ad35b0a62c20be86335196a3135b1), address: 0x49bd9989e31ad35b0a62c20be86335196a3135b1 with min delay set to [10 days](https://etherscan.io/address/0x49bd9989e31ad35b0a62c20be86335196a3135b1#readContract#F6). [Tenderly alert](https://dashboard.tenderly.co/yearn/sam/alerts/rules/c8108fff-b1f4-4cb0-abd3-c37ad541e6aa) and [internal timelock monitoring](../timelock/README.md) for CallScheduled events.

### Lombard Finance (LBTC)

Monitoring [multisig of LBTC boring vault](https://etherscan.io/address/0xb7cB7131FFc18f87eEc66991BECD18f2FF70d2af) that can change all settings of Veda vault. [Tenderly alert](https://dashboard.tenderly.co/yearn/sam/alerts/rules/271040e6-85bc-4103-bf05-094a9912961a) and [internal timelock monitoring](../timelock/README.md) for CallScheduled events in [Lombard Timelock](https://etherscan.io/address/0x055e84e7fe8955e2781010b866f10ef6e1e77e59). This contract is the owner of [LBTC token](https://etherscan.io/token/0x8236a87084f8B84306f72007F36F2618A5634494#readProxyContract#F18).

### Dinero protocol (apxETH)

[apxETH](https://etherscan.io/address/0xD664b74274DfEB538d9baC494F3a4760828B02b0) contract ERC4626 wrapper for pxETH that autocompounds rewards. The admin of the contract is Redacted cartel [multisig 3/7](https://app.safe.global/transactions/history?safe=eth%3A0xA52Fd396891E7A74b641a2Cb1A6999Fcf56B077e), address: 0xA52Fd396891E7A74b641a2Cb1A6999Fcf56B077e. This multisig if monitored with [Safe script](../safe/main.py#L200).

### Origin Protocol (superOETH)

[superOETH](https://basescan.org/address/0xDBFeFD2e8460a6Ee4955A68582F85708BAEA60A3#code) contract is upgradable proxy on Base chain. The default admin role is set to the [Timelock](https://basescan.org/address/0xdbfefd2e8460a6ee4955a68582f85708baea60a3#readProxyContract#F6), address: 0xf817cb3092179083c48c014688d98b72fb61464f with min delay set to [2 days](https://basescan.org/address/0xf817cb3092179083c48c014688d98b72fb61464f#readContract#F6). Monitored by [internal timelock monitoring](../timelock/README.md) for CallScheduled events.
