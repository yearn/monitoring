"""Read comparable stETH sell quotes at one Ethereum block."""

from requests import RequestException
from web3.exceptions import Web3Exception

from utils.abi import load_abi
from utils.logger import get_logger
from utils.web3_wrapper import Web3Client

logger = get_logger("lido.steth.quotes")

WEI_PER_ETH = 10**18
CROSS_CHECK_SIZE = 100
EXIT_SIZE = 1_000
CURVE_SIZES = (1, CROSS_CHECK_SIZE, EXIT_SIZE)
CURVE = "Curve stETH/ETH"
CURVE_NG = "Curve stETH-ng"
UNISWAP = "Uniswap v3 wstETH/WETH"

CURVE_POOL_ADDRESS = "0xDC24316b9AE028F1497c275EB9192a3Ea0f67022"
CURVE_NG_POOL_ADDRESS = "0x21E27a5E5513D6e65C4f830167390997aA84843a"
WSTETH_ADDRESS = "0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"
WETH_ADDRESS = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"
UNISWAP_QUOTER_ADDRESS = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
UNISWAP_FEE = 100  # 0.01%, in hundredths of a basis point
UNISWAP_MIN_PRICE_LIMIT = 4_295_128_740  # TickMath.MIN_SQRT_RATIO + 1

ABI_CURVE_POOL = load_abi("common-abi/CurvePool.json")
ABI_MULTICALL3 = [
    {
        "type": "function",
        "name": "aggregate3",
        "stateMutability": "payable",
        "inputs": [
            {
                "name": "calls",
                "type": "tuple[]",
                "components": [
                    {"name": "target", "type": "address"},
                    {"name": "allowFailure", "type": "bool"},
                    {"name": "callData", "type": "bytes"},
                ],
            }
        ],
        "outputs": [
            {
                "name": "returnData",
                "type": "tuple[]",
                "components": [{"name": "success", "type": "bool"}, {"name": "returnData", "type": "bytes"}],
            }
        ],
    }
]
ABI_WSTETH = [
    {
        "type": "function",
        "name": "getWstETHByStETH",
        "stateMutability": "view",
        "inputs": [{"name": "stETHAmount", "type": "uint256"}],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]
ABI_UNISWAP_QUOTER = [
    {
        "type": "function",
        "name": "quoteExactInputSingle",
        "stateMutability": "nonpayable",
        "inputs": [
            {
                "name": "params",
                "type": "tuple",
                "components": [
                    {"name": "tokenIn", "type": "address"},
                    {"name": "tokenOut", "type": "address"},
                    {"name": "amountIn", "type": "uint256"},
                    {"name": "fee", "type": "uint24"},
                    {"name": "sqrtPriceLimitX96", "type": "uint160"},
                ],
            }
        ],
        "outputs": [
            {"name": "amountOut", "type": "uint256"},
            {"name": "sqrtPriceX96After", "type": "uint160"},
            {"name": "initializedTicksCrossed", "type": "uint32"},
            {"name": "gasEstimate", "type": "uint256"},
        ],
    }
]

type Quotes = dict[tuple[str, int], int | None]


def _read_uniswap_quote(client: Web3Client, wrapped: int, block_number: int) -> int | None:
    """Quote Uniswap for the same stETH exposure, excluding partial fills at the price limit."""
    quoter = client.get_contract(UNISWAP_QUOTER_ADDRESS, ABI_UNISWAP_QUOTER)
    try:
        out, sqrt_price, _, _ = quoter.functions.quoteExactInputSingle(
            (WSTETH_ADDRESS, WETH_ADDRESS, wrapped, UNISWAP_FEE, 0)
        ).call(block_identifier=block_number)
    except (Web3Exception, RequestException) as error:
        logger.warning("Uniswap quote unavailable at block %d: %s", block_number, error)
        return None

    # wstETH is token0 in this pool, so the price moves toward the lower limit.
    return out if out and sqrt_price > UNISWAP_MIN_PRICE_LIMIT else None


def read_quotes(client: Web3Client, block_number: int) -> Quotes:
    """Return ETH or WETH outputs in wei by venue and stETH sold."""
    curve = client.get_contract(CURVE_POOL_ADDRESS, ABI_CURVE_POOL)
    curve_ng = client.get_contract(CURVE_NG_POOL_ADDRESS, ABI_CURVE_POOL)
    wrapper = client.get_contract(WSTETH_ADDRESS, ABI_WSTETH)
    multicall = client.get_contract(MULTICALL3_ADDRESS, ABI_MULTICALL3)
    curve_quote_keys = [(CURVE, size) for size in CURVE_SIZES] + [(CURVE_NG, EXIT_SIZE)]
    calls = [
        (CURVE_POOL_ADDRESS, True, curve.encode_abi("get_dy", args=(1, 0, size * WEI_PER_ETH))) for size in CURVE_SIZES
    ]
    calls.append((CURVE_NG_POOL_ADDRESS, True, curve_ng.encode_abi("get_dy", args=(1, 0, EXIT_SIZE * WEI_PER_ETH))))
    calls.append((WSTETH_ADDRESS, True, wrapper.encode_abi("getWstETHByStETH", args=(CROSS_CHECK_SIZE * WEI_PER_ETH,))))

    # Subcall reverts stay local to their result. A transport outage goes through
    # the usual provider retries for this one eth_call, then reaches the runner.
    results = multicall.functions.aggregate3(calls).call(block_identifier=block_number)
    if len(results) != len(calls):
        raise RuntimeError(f"Expected {len(calls)} stETH multicall results at block {block_number}, got {len(results)}")
    outputs = [
        (int.from_bytes(data, "big") or None) if success and len(data) == 32 else None for success, data in results
    ]
    *curve_outputs, wrapped = outputs
    quotes: Quotes = dict(zip(curve_quote_keys, curve_outputs, strict=True))
    quotes[UNISWAP, CROSS_CHECK_SIZE] = (
        _read_uniswap_quote(client, wrapped, block_number) if wrapped is not None else None
    )
    return quotes
