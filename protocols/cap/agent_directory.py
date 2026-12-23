"""Borrower and underwriter names of CAP agents, as Cap's app lists them.

The chain only knows a borrower by its agent address. Cap's API returns the borrower
behind it, one borrower at a time, at
``https://api.cap.app/v1/operators/1/metrics/<slug>``: the borrower name, and for
each of its agent addresses the collateral token and the underwriter
(``delegatorId``, named at ``/v1/delegators/1/metrics/<id>``). The slugs are the
links on https://cap.app/overview/borrowers. The API has no call that lists every
borrower or looks one up by address, and it is not documented, so this table is
a copy and the monitors do not call the API.

Copied on 2026-12-23: 39 of the 44 listed agents, including every agent with
debt. An agent missing here is shown by address only. Add new agents when the
agent list alert reports them.
"""

from dataclasses import dataclass

from utils.formatting import address_link

BORROWER_PAGE = "https://cap.app/overview/borrowers/"


@dataclass(frozen=True)
class AgentInfo:
    """What Cap's app shows for one agent address."""

    name: str
    slug: str
    collateral: str
    underwriter: str

    @property
    def page(self) -> str:
        """The borrower's page on Cap's app."""
        return f"{BORROWER_PAGE}{self.slug}"


# Keyed by the lowercase agent address.
AGENTS: dict[str, AgentInfo] = {
    "0x53df43d7f5de0b80d64f54648aed460eb8f74b2c": AgentInfo("Agra", "agra", "OETH", "YieldNest"),
    "0xe76f8b47db23789c08e3d761af0f74c403db8bb9": AgentInfo("Amber Group", "amber-group", "uniBTC", "Bedrock"),
    "0xbafa91d22c093e42e28d7be417e38244e4153f78": AgentInfo("Bedrock", "bedrock", "uniBTC", "Bedrock"),
    "0x10e7fea8b043d5e3bd49e5028b4651d67f8f6b9f": AgentInfo("Concrete", "concrete", "wstETH", "Renzo pzETH"),
    "0x151039298262fad60c28277d5332873f44f46151": AgentInfo("Concrete", "concrete", "WBTC", "Concrete"),
    "0x6b82ffdfbc3dc0d0e394a0930229ba98eac43a46": AgentInfo("Concrete", "concrete", "sfrxUSD", "Concrete"),
    "0x0d35d950fdb0741f11c4384dad15a07edb26e21a": AgentInfo("Flow Traders", "flow-traders", "LBTC", "Lombard"),
    "0xd32147536a86d0ff48ca6fac028180ae8f39b84d": AgentInfo("Flow Traders", "flow-traders", "OETH", "YieldNest"),
    "0xd418224ae3c510b645112fd9275ccfd50f996ee4": AgentInfo("Flowdesk", "flowdesk", "uniBTC", "Bedrock"),
    "0x9f878a84e6f55607501160b92536c6d40109ec3a": AgentInfo("Gami Labs", "gami-labs", "sfrxUSD", "Gami Labs"),
    "0x1391bcf14ec26efe3780bd787061fd932a8b4134": AgentInfo("Hyperithm", "hyperithm", "LBTC", "Hyperithm"),
    "0x8085f146525e8a20b98187eb64ad46f79f0d8ef6": AgentInfo("Hyperithm", "hyperithm", "WBTC", "Hyperithm"),
    "0x89718378c3e5e97eede85728d43fc4ce3ef18774": AgentInfo("Hyperithm", "hyperithm", "wstETH", "Hyperithm"),
    "0x8603f4d1f0c33d41a9012f22876db8e0858caec5": AgentInfo("M1 Capital", "m1-capital", "BGBTC", "Bitget"),
    "0x3fa0d4ce8c396b03beb3d8411e10b0126a1b913d": AgentInfo("M11 Credit", "m11-credit", "weETH", "Ether fi"),
    "0x616cc67ef3feea3a584ccd100a975763dc7f9f42": AgentInfo("MatrixDock", "matrixdock", "XAUM", "MatrixDock"),
    "0x76d266dfd3754f090488ae12f6bd115cd7e77ebd": AgentInfo("Odyssey", "odyssey", "wstETH", "Vesper"),
    "0x7f2165014a477f6aba532000d8088ed64dd1eba1": AgentInfo("Odyssey", "odyssey", "wstETH", "Vesper"),
    "0xfb3bd022d5dacf95ee28a6b07825d4ff9c5b3814": AgentInfo("Pareto", "pareto", "wstETH", "MEV Capital"),
    "0x2bd06ccbbf36973447bedc14149c47a13e466ca9": AgentInfo("Portofino", "portofino", "uniBTC", "Bedrock"),
    "0x6f349c02cdbfca93b315b026ecd7b0416c46d5e8": AgentInfo("Rainbow", "rainbow", "AA_FalconXUSDC", "M11 Credit"),
    "0x83355d6adbfcaa7b6e81e7ebc31393744ada0ff9": AgentInfo("Re7 Capital", "re7-capital", "wstETH", "Re7 Labs"),
    "0x88d09e8f4f889a9dca4fcb4de18b3af5856d8d4b": AgentInfo("Re7 Capital", "re7-capital", "wstETH", "P2P"),
    "0xa61f7f64f4e4b8e919dccfbe0dc5aa903e2c0cca": AgentInfo("Re7 Capital", "re7-capital", "wstETH", "Re7 Labs"),
    "0xe916c5046ac2a29db3d6442f0b6a4b7ce2d80f2c": AgentInfo("Re7 Capital", "re7-capital", "wstETH", "Re7 Labs"),
    "0xacaaf5aac016257bf305640fc7d7239648a0d34a": AgentInfo("Selini Capital", "selini-capital", "uniBTC", "Bedrock"),
    "0x624c31fdfb9ccbaf182a3c503cf245bca671b860": AgentInfo(
        "Solv Protocol", "solv-protocol", "solvBTC", "Solv Protocol"
    ),
    "0xa5c5d09a2ac3460deaa5510cbb74f85bcd1f254e": AgentInfo(
        "Solv Protocol", "solv-protocol", "solvBTC", "Solv Protocol"
    ),
    "0x4cd7c473985ca1399810536e0482df1e4e0672d6": AgentInfo("StakeStone", "stakestone", "wstETH", "StakeStone"),
    "0x6e27837dcd6bccf9484594066de2e89dea209b28": AgentInfo("StakeStone", "stakestone", "wstETH", "StakeStone"),
    "0x20a9c004de10d372ff021752083c8cc8996550c1": AgentInfo("Structured", "structured", "uniBTC", "Structured"),
    "0xdebecd97c5e91463472cd4396250efe1cb33c21e": AgentInfo(
        "Susquehanna Crypto", "susquehanna-crypto", "uniBTC", "Bedrock"
    ),
    "0xf932130fabb5a2383c054a4c8eac59cf1ced570c": AgentInfo(
        "Susquehanna Crypto", "susquehanna-crypto", "wstETH", "Renzo pzETH"
    ),
    "0x3403070f6e7266757595348f3c3df2c763cd673a": AgentInfo("Wake (2026)", "wake-2026", "cbBTC", "Legacy"),
    "0x00b6acf0fd8d742a0dbe75048dea85cbf5cb2efe": AgentInfo("YieldNest", "yield-nest", "OETH", "YieldNest"),
    "0x4d7b27e0f5d85e41870fe7e680c347bc943231af": AgentInfo("YieldNest", "yield-nest", "OETH", "YieldNest"),
    "0x5f33ff3027c4763d36e6f4f7c20ee72f700a5d34": AgentInfo("YieldNest", "yield-nest", "OETH", "YieldNest"),
    "0x69a6af78fc45f654a1b5feebc22c1fee88df8a8f": AgentInfo("YieldNest", "yield-nest", "OETH", "YieldNest"),
    "0x89ffc736225bbfaa18ac20a846203cdbe7cc67d6": AgentInfo("YieldNest", "yield-nest", "OETH", "YieldNest"),
}


def agent_info(address: str) -> AgentInfo | None:
    """Return what Cap lists for ``address``, or None for an agent not in the table."""
    return AGENTS.get(address.lower())


def agent_label(address: str) -> str:
    """Return the linked full address, led by the borrower name when it is known."""
    info = agent_info(address)
    link = address_link(address)
    return f"{info.name} {link}" if info else link
