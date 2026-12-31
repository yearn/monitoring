"""The wallets that run Yearn's keeper actions, shared by every monitor that needs them.

The bots call ``TKSRelayerMulticall``, which calls the relayers and strategies. The
contract has no keeper list to read, so a new or replaced bot must be entered here.
"""

from utils.chains import Chain

# Same address on every chain.
TKS_RELAYER_MULTICALL = "0x4E440bbC8D0a63fb53791fCb0375DF8E58f41567"

# Bot wallet -> chains where its gas and keeper role are checked. Arbitrum is left out on purpose.
KEEPER_BOTS: dict[str, tuple[Chain, ...]] = {
    "0x3a3a4d8fAEE61FdefEeab64Dc63e79b4E257A7Ca": (Chain.MAINNET, Chain.BASE, Chain.KATANA),
    "0x55F24693f3faeE7de9b8e0ee425A28f54E1a08F9": (Chain.MAINNET, Chain.KATANA),
}

# Lowercase, to match a transaction sender.
KEEPER_BOT_ADDRESSES = frozenset(address.lower() for address in KEEPER_BOTS)
