
# Lido

## Governance

Tenderly alerts will send telegram message when there are transactions made by:

- [Lido DAO voting](https://dashboard.tenderly.co/yearn/sam/alerts/rules/8e577a18-92b2-4cab-86b8-53c7c3025a00) which start the voting process. The alert is triggered on event emitted `StartVote` to cover both `newVote()` functions for starting the voting process. Voted transactions(script) can be forwarded to [Lido DAO Aragon Agent](https://etherscan.io/address/0x3e40D73EB977Dc6a537aF587D48316feE66E9C8c) for execution. Aragon Agent contract can update the following proxies:
  - [Locator proxy](https://etherscan.io/address/0xC1d0b3DE6792Bf6b4b37EccdcC24e45978Cfd2Eb#readContract#F1) - is the universal address book for the Lido protocol. All addresses are embedded into the implementation's bytecode as immutables for gas efficiency, allowing one to update them along with a proxy implementation. [Docs](https://docs.lido.fi/contracts/lido-locator)
  - [Staking router proxy](https://etherscan.io/address/0xFdDf38947aFB03C621C71b06C9C70bce73f12999#readContract#F1) - is a top-level controller contract for staking modules. Used to maintain a registry of staking modules, allocating stake to modules, and distribute protocol fees. [Docs](https://docs.lido.fi/contracts/staking-router)
  - [Withdrawal queue ERC721 proxy](https://etherscan.io/address/0x889edC2eDab5f40e902b864aD4d7AdE8E412F9B1#readContract#F1) - A FIFO queue for stETH withdrawal requests and an unstETH NFT implementation representing the position in the queue. [Docs](https://docs.lido.fi/contracts/withdrawal-queue-erc721/).

Monitor the Safe multisig for [Emergency Brakes functions](https://docs.lido.fi/multisigs/emergency-brakes/):

- Emergency Brakes: Ethereum used to disable deposits & withdrawals for wstETH bridging to other chains (Arbitrum, Optimism, Base, Scroll, Mantle, ZKSync, Binance Smart Chain, Mode) in case of an emergency on Ethereum mainnet or the counterpart chain, and can pause Easy Track pipeline.

[Internal timelock monitoring](../timelock/README.md) runs hourly for `StartVote` events on the [Lido voting contract](https://etherscan.io/address/0x2e59a20f205bb85a89c53f1936454680651e618e) on Mainnet. Alerts use the heading "New Governance Vote" and include a direct [governance vote link](https://dao.lido.fi/vote/206), the vote ID, creator, metadata, and transaction link. Metadata is escaped as literal text and shortened to a preview when necessary. The vote ID and governance link remain visible, and both are omitted if the ID is missing.

Not monitoring [Easy track voting](https://docs.lido.fi/guides/easy-track-guide/) because it cannot trigger crucial changes. Responsible only for:

- Node Operators increasing staking limits
- Funds being allocated to LEGO program
- Funds being allocated to reward programs

## stETH exit liquidity

The hourly monitor compares immediate sell quotes with 1 ETH per stETH. Quotes include pool fees and price impact and exclude gas. The monitor batches both Curve pools and the wstETH conversion with Multicall3, then uses that conversion for the Uniswap quote at the same Ethereum block.

- The [Curve stETH/ETH pool](https://etherscan.io/address/0xDC24316b9AE028F1497c275EB9192a3Ea0f67022) is quoted at 1, 100, and 1,000 stETH. The [Curve stETH-ng pool](https://etherscan.io/address/0x21E27a5E5513D6e65C4f830167390997aA84843a) supplies a second 1,000 stETH exit quote.
- The [Uniswap v3 wstETH/WETH 0.01% pool](https://etherscan.io/address/0x109830a1aaad605bbf02a9dfa7b0b92ec2fb7daa) is quoted at the equivalent of 100 stETH using Lido’s on-chain wrapper rate. A discount of at least 10 basis points on both the legacy Curve and Uniswap quotes sends one silent alert per episode.
- A loud alert fires when both 1,000 stETH Curve quotes exceed `LIDO_EXIT_LOSS_BUDGET_BPS`, then every 24 hours until recovery. The default is 50 basis points, equal to 5 ETH at that size. The recovery threshold is the budget minus 5 basis points or 10% of the budget, whichever reduction is smaller. One quote at or below that threshold sends a silent recovery and re-arms the alert. If both exit quotes are unavailable, the run reports an operational error and retains the alert state.

[Python script](steth/main.py)
