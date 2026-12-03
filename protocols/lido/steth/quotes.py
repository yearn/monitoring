"""Read comparable stETH sell quotes at one Ethereum block."""

from requests import RequestException
from web3.contract.contract import ContractFunction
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
UNISWAP_QUOTER_ADDRESS = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"
UNISWAP_FEE = 100  # 0.01%, in hundredths of a basis point
UNISWAP_MIN_PRICE_LIMIT = 4_295_128_740  # TickMath.MIN_SQRT_RATIO + 1

ABI_CURVE_POOL = load_abi("common-abi/CurvePool.json")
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


def _read_curve_quote(call: ContractFunction, venue: str, size: int, block_number: int) -> int | None:
    """Return one Curve output in wei, or None if the quote is unavailable."""
    try:
        return call.call(block_identifier=block_number) or None
    except (Web3Exception, RequestException) as error:
        logger.warning("%s quote for %d stETH unavailable at block %d: %s", venue, size, block_number, error)
        return None


def _read_uniswap_quote(client: Web3Client, block_number: int) -> int | None:
    """Quote Uniswap for the same stETH exposure, excluding partial fills at the price limit."""
    wrapper = client.get_contract(WSTETH_ADDRESS, ABI_WSTETH)
    quoter = client.get_contract(UNISWAP_QUOTER_ADDRESS, ABI_UNISWAP_QUOTER)
    try:
        wrapped = wrapper.functions.getWstETHByStETH(CROSS_CHECK_SIZE * WEI_PER_ETH).call(block_identifier=block_number)
        if not wrapped:
            return None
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
    calls = [curve.functions.get_dy(1, 0, size * WEI_PER_ETH) for size in CURVE_SIZES]
    try:
        with client.batch_requests() as batch:
            for call in calls:
                batch.add(call.call(block_identifier=block_number))
            outputs = client.execute_batch(batch)
        if len(outputs) != len(calls):
            raise ValueError(f"Expected {len(calls)} Curve quotes, got {len(outputs)}")
    except (Web3Exception, RequestException, ValueError) as error:
        logger.warning("Curve quote batch failed at block %d, retrying individually: %s", block_number, error)
        outputs = [
            _read_curve_quote(call, CURVE, size, block_number) for size, call in zip(CURVE_SIZES, calls, strict=True)
        ]

    quotes: Quotes = {(CURVE, size): out or None for size, out in zip(CURVE_SIZES, outputs, strict=True)}
    curve_ng = client.get_contract(CURVE_NG_POOL_ADDRESS, ABI_CURVE_POOL)
    quotes[CURVE_NG, EXIT_SIZE] = _read_curve_quote(
        curve_ng.functions.get_dy(1, 0, EXIT_SIZE * WEI_PER_ETH), CURVE_NG, EXIT_SIZE, block_number
    )
    quotes[UNISWAP, CROSS_CHECK_SIZE] = _read_uniswap_quote(client, block_number)
    return quotes
