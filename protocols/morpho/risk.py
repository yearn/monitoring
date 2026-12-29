"""Shared Morpho market-risk and liquidity policy."""

from collections.abc import Iterable
from dataclasses import dataclass

from utils.chains import Chain

MARKETS_RISK_1 = {
    Chain.MAINNET: [
        "0x3a85e619751152991742810df6ec69ce473daef99e28a64ab2340d7b7ccfee49",  # WBTC/USDC -> lltv 86%, oracle: chainlink WBTC/BTC, chainlink BTC/USD and chainlink USDC/USD
        "0xb323495f7e4148be5643a4ea4a8221eef163e4bccfdedc2a6f4696baacbc86cc",  # wstETH/USDC -> lltv 86%, oracle: compound oracle wstETH/ETH, chainlink ETH/USD and chainlink USDC/USD
        "0x7e585a933ffe8443c371b4f8cfeb4430f5f6a14c2f32a898c26662c67a1cb8b8",  # wstETH/USDC -> lltv 86%, oracle: MorphoChainlinkOracleV2 — Compound WstETHPriceFeed (Chainlink STETH/ETH feed + Lido wstETH wrapper) + Chainlink ETH/USD; no quote feed (USDC = $1).
        "0x94b823e6bd8ea533b4e33fbc307faea0b307301bc48763acc4d4aa4def7636cd",  # WETH/USDC -> lltv 86%, oracle: MorphoChainlinkOracleV2, Chainlink ETH/USD; no quote feed (USDC = $1).
        "0x64d65c9a2d91c36d56fbc42d69e979335320169b3df63bf92789e2c8883fcc64",  # cbBTC/USDC -> lltv 86%, oracle: chainlink BTC/USD and chainlink USDC/USD
        "0xb8fc70e82bc5bb53e773626fcc6a23f7eefa036918d7ef216ecfb1950a94a85e",  # wstETH/WETH -> lltv 96.5%, oracle: lido exchange rate
        "0xc54d7acf14de29e0e5527cabd7a576506870346a78a11a6762e2cca66322ec41",  # wstETH/WETH -> lltv 94.5%, oracle: compound oracle wstETH/ETH
        "0xd0e50cdac92fe2172043f5e0c36532c6369d24947e40968f34a5e8819ca9ec5d",  # wstETH/WETH -> lltv 94.5%, oracle: lido exchange rate
        "0x138eec0e4a1937eb92ebc70043ed539661dd7ed5a89fb92a720b341650288a40",  # WBTC/WETH -> lltv 91.5%, oracle: chainlink BTC/ETH
        "0x2cbfb38723a8d9a2ad1607015591a78cfe3a5949561b39bde42c242b22874ec0",  # cbBTC/WETH -> lltv 91.5%, oracle: chainlink BTC/USD and chainlink ETH/USD
        "0xa921ef34e2fc7a27ccc50ae7e4b154e16c9799d3387076c421423ef52ac4df99",  # WBTC/USDT -> lltv 86%, oracle: chainlink WBTC/BTC, chainlink BTC/USD and chainlink USDT/USD
        "0x3274643db77a064abd3bc851de77556a4ad2e2f502f4f0c80845fa8f909ecf0b",  # sUSDS/USDT -> lltv 96.5%, oracle: chainlink USDT/USD, chainlink DAI/USD and sUSDS vault
        "0x26b178d49895f80ca3c39b2745efc4cd9adcddfcc73dae93e531e86977ec4d96",  # sUSDS/USDT -> lltv 96.5%, oracle: MorphoChainlinkOracleV2 — sUSDS vault + Chainlink USDS/USD; quote CappedOracleFeed wrapping Chainlink USDT/USD.
        "0xe7e9694b754c4d4f7e21faf7223f6fa71abaeb10296a4c43a54a7977149687d2",  # wstETH/USDT -> lltv 86%, oracle: compound oracle wstETH/ETH, chainlink ETH/USD and chainlink USDT/USD
        "0x37e7484d642d90f14451f1910ba4b7b8e4c3ccdd0ec28f8b2bdb35479e472ba7",  # weETH/WETH -> lltv 94.5%, oracle: origami weETH/ETH which calls WEETH.getRate(). Alike assets.
        "0x45671fb8d5dea1c4fbca0b8548ad742f6643300eeb8dbd34ad64a658b2b05bca",  # cbBTC/USDT -> lltv 86%, oracle: chainlink BTC/USD, hardcoded USDT=USD.
        "0x4fe72543c5c95cd6b5f3cb516cd235ba882e2e705fe3424db6f99dfe5811d0d3",  # cbBTC/USDT -> lltv 86%, oracle: MetaOracleDeviationTimelock — primary MorphoChainlinkOracleV2 Chainlink BTC/USD, backup MorphoChainlinkOracleV2 Chainlink cbBTC/USD; quote feeds unset (USDT=$1).
        "0x39d6cc9211d023cc16708a2378d821d394d8cfaa3640e3a4d4638d292e10035d",  # cbBTC/WBTC -> lltv 94.5%, oracle: chainlink cbBTC/USD and chainlink WBTC/USD.
        "0xab04bdfbeef6de62e3020d44710d6461eccfb901b9659f866844805fca115f2f",  # cbBTC/WBTC -> lltv 94.5%, oracle: MetaOracleDeviationTimelock — primary fixed 1:1 cbBTC/WBTC (price 1e36); backup MorphoChainlinkOracleV2 Chainlink cbBTC/USD and Chainlink BTC/USD.
        "0x34377fc4f617c51818e92c79df31ff270c6a91bc94ad32e367fdf59b9f4ac5dd",  # weETH/USDC -> lltv 77%, oracle: weETH/ETH exchange-rate adapter (weETH.getRate()) + Chainlink ETH/USD; Morpho dummy quote feed (USDC = $1).
        "0xf6a056627a51e511ec7f48332421432ea6971fc148d8f3c451e14ea108026549",  # LBTC/WBTC -> lltv 94.5%, oracle: readstone exchange rate LBTC/BTC and chainlink WBTC/BTC
        "0xb7843fe78e7e7fd3106a1b939645367967d1f986c2e45edb8932ad1896450877",  # XAUT/USDT -> lltv 77%, oracle: Chainlink XAUT/USD and Chainlink USDT/USD. -> usdt and xaut have same issuer we trust them both
    ],
    Chain.BASE: [
        "0x7fc498ddcb7707d6f85f6dc81f61edb6dc8d7f1b47a83b55808904790564929a",  # cbETH/EURC -> lltv 86%, oracle: Chainlink cbETH/ETH and Chainlink ETH/USD and Chainlink EURC/USD.
        "0xa9b5142fa687a24c275faf731f13b52faa9873252bb4e1cb6077aa1f412edb0b",  # WETH/EURC -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink EURC/USD.
        "0x67ebd84b2fb39e3bc5a13d97e4c07abe1ea617e40654826e9abce252e95f049e",  # cbBTC/EURC -> lltv 86%, oracle: Chainlink BTC/USD and Chainlink EURC/USD.
        "0xf7e40290f8ca1d5848b3c129502599aa0f0602eb5f5235218797a34242719561",  # wstETH/EURC -> lltv 86%, oracle: Chainlink wstETH-stETH Exchange Rate and Chainlink ETH/USD and Chainlink EURC/USD.
        "0x8793cf302b8ffd655ab97bd1c695dbd967807e8367a65cb2f4edaf1380ba1bda",  # WETH/USDC -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink USDC/USD.
        "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836",  # cbBTC/USDC -> lltv 86%, oracle: Chainlink BTC/USD and Chainlink USDC/USD.
        "0x13c42741a359ac4a8aa8287d2be109dcf28344484f91185f9a79bd5a805a55ae",  # wstETH/USDC -> lltv 86%, oracle: Chainlink wstETH-stETH Exchange Rate and Chainlink ETH/USD and Chainlink USDC/USD.
        "0x1c21c59df9db44bf6f645d854ee710a8ca17b479451447e9f56758aee10a2fad",  # cbETH/USDC -> lltv 86%, oracle: Chainlink cbETH/ETH and Chainlink ETH/USD and Chainlink USDC/USD.
        "0xdb0bc9f10a174f29a345c5f30a719933f71ccea7a2a75a632a281929bba1b535",  # rETH/USDC -> lltv 86%, oracle: Chainlink rETH/ETH and Chainlink ETH/USD and Chainlink USDC/USD.
        "0x3a4048c64ba1b375330d376b1ce40e4047d03b47ab4d48af484edec9fec801ba",  # wstETH/WETH -> lltv 94.5%, oracle: Chainlink wstETH-stETH Exchange Rate
        "0x84662b4f95b85d6b082b68d32cf71bb565b3f22f216a65509cc2ede7dccdfe8c",  # cbETH/WETH -> lltv 94.5%, oracle: Chainlink cbETH-ETH Exchange Rate
        "0x5dffffc7d75dc5abfa8dbe6fad9cbdadf6680cbe1428bafe661497520c84a94c",  # cbBTC/WETH -> lltv 91.5%, oracle: Chainlink BTC/USD and Chainlink ETH/USD
        "0xa7813c754ddd6a24e1a1a29ff3ea877803ac63d09efc2f121b1cf3f0bf3af2f6",  # WETH/cbBTC -> lltv 91.5%, oracle: Chainlink ETH/USD and Chainlink BTC/USD
        "0x3b3769cfca57be2eaed03fcc5299c25691b77781a1e124e7a8d520eb9a7eabb5",  # USDC/WETH -> lltv 86.5%, oracle: Chainlink USDC/USD and Chainlink ETH/USD
        "0x1c21c59df9db44bf6f645d854ee710a8ca17b479451447e9f56758aee10a2fad",  # cbETH/USDC -> lltv 86%, oracle: Chainlink cbETH/ETH and Chainlink ETH/USD and Chainlink USDC/USD.
    ],
    Chain.KATANA: [
        "0xcd2dc555dced7422a3144a4126286675449019366f83e9717be7c2deb3daae3e",  # vbWBTC/vbUSDC -> lltv 86%, oracle: Chainlink WBTC/BTC, Chainlink BTC/USD and Chainlink USDC/USD
        "0x2fb14719030835b8e0a39a1461b384ad6a9c8392550197a7c857cf9fcbd6c534",  # vbETH/vbUSDC -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink USDC/USD
        "0x60b54e17d55b765955a20908ed5143192a48df7fd3833f7f7fe86504bf6c4c1a",  # LBTC/vbBTC -> lltv 91.5%,  oracle: RedStone Price Feed for LBTC_FUNDAMENTAL -> Katana WBTC vault bridge accepts LBTC markets as collateral, no additional risk when using LBTC on Katana chain
        "0xd3b3c992070b5a6271b11acde46cdad575e4187e499782e084d73e523153f1ed",  # wstETH/vbUSDC -> lltv 86%, oracle: Chainlink wsteth/ETH, Chainlink ETH/USD and Chainlink USDC/USD
        "0x4b7a328d4c03ea974acac4a4c5f092870afe707df88aa4c5d834f93d96894050",  # vbETH/vbUSDC -> lltv 86%, oracle: Api3 ETH/USD and Api3 USDC/USD
        "0x499a1b2827cff06de432a00b5e8c4509d4c2a7eafc638c0df6a09a8fa1c8d649",  # vbWBTC/vbUSDC -> lltv 86%, oracle: Api3 BTC/USD and Api3 USDC/USD
        "0x4bc9c84a5271f5196357c0ed18af783614851f23ac11652e78b9934e34baa5d1",  # vbETH/vbUSDT -> lltv 86%, oracle: Api3 ETH/USD and Api3 USDT/USD
        "0x9c95ce191559ba7652c7a2d74568590824c1166a2994fcef696b413c18efe7ee",  # vbWBTC/vbUSDT -> lltv 86%, oracle: Api3 BTC/USD and Api3 USDT/USD
        "0x1e74d36ffbda65b8a45d72754b349cdd5ce807c5fa814f91ba8e3cd27881c34b",  # weETH/vbETH -> lltv 91.5%, oracle: Redstone weETH/ETH fundamental price
        "0x94a3931fcbae5bd6a5ace3fc6d351097020ae4c186d6c5f64d25560f31ba4a46",  # weETH/vbETH -> lltv 91.5%, oracle: Chainlink weETH/ETH; no quote feed (vbETH = ETH).
        "0x22f9f76056c10ee3496dea6fefeaf2f98198ef597eda6f480c148c6d3aaa70db",  # wstETH/vbETH -> lltv 91.5%, oracle: Redstone wstETH/ETH fundamental price
        "0xc149387c455f7abf7a1f430ccc6639df55fcd366a2f5b055f611289ed1b8a956",  # LBTC/vbUSDT -> lltv 86%, oracle: Redstone LBTC/BTC fundamental price and Redstone BTC/USD
        "0xa0cd6b9d1fcc6baded4f7f8f93697dbe7f24f6e1fc22602a625c7a80b8e8e6ef",  # LBTC/vbUSDC -> lltv 86%, oracle: Chainlink LBTC/USD and Chainlink USDC/USD
        "0xcdaf57d98c2f75bffb8f0d3f7aa79bbacda4a479c47e316aab14af1ca6d85ffc",  # yvUSDT/vbUSDC -> lltv 86%, oracle: yvUSDT vault rate. Chainlink USDT/USD and Chainlink USDC/USD
        "0x6691cdcadd5d23ac68d2c1cf54dc97ab8242d2a888230de411094480252c2ed3",  # yvUSDC/vbUSDT -> lltv 86%, oracle: yvUSDC vault rate. Chainlink USDC/USD and Chainlink USDT/USD
        "0xd4ab732112fa9087c9c3c3566cd25bc78ee7be4f1b8bdfe20d6328debb818656",  # vbWBTC/vbUSDT -> lltv 86%, oracle: Chainlink WBTC/USD
        "0x9e03fc0dc3110daf28bc6bd23b32cb20b150a6da151856ead9540d491069db1c",  # vbETH/vbUSDT -> lltv 86%, oracle: Chainlink ETH/USD
        "0x08f67ef41398456dbc5ff72d43c8b6f7917abfd01498a9fc6c89dabe6eb78b8c",  # yvvbETH/USDC -> lltv 77%, oracle: yearn vault exchange rate. Chainlink ETH/USD and Chainlink USDC/USD.
        "0x3a22063bd258f3f75e3135cac4ec53435dfa5b47b3d5173bb8fd5278e6c1b305",  # yvvbWBTC/USDC -> lltv 77%, oracle: yearn vault exchange rate. Chainlink WBTC/BTC, Chainlink BTC/USD and Chainlink USDC/USD.
        "0xcfac40b9f06194a33d9526f73642f6849b908c2b6d8669ad9d2d4a3e7dcb017a",  # yvAUSD/USDC -> lltv 86%, oracle: yearn vault exchange rate. Chainlink AUSD/USD and Chainlink USDC/USD.
        "0xbeb2f6ad6de1a9eead3302ad57a0180f67d127a22e53fa29bc724147b96cb20d",  # WBTC/AUSD -> lltv 86%, oracle: Chainlink WBTC/BTC, Chainlink BTC/USD and Chainlink AUSD/USD.
        "0x02a77b251cb27b04b5ddab89c852bdc77ee85d359c082170389001d71571a967",  # vbWETH/AUSD -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink AUSD/USD.
        "0x0c909f9c866c4250cb2f15ef916b1eed5b1022b34ccd7ca947810011f5758c4f",  # BTCK/AUSD -> lltv 86%, oracle: RedStone Price Feed for BTC. USD=AUSD.
        "0xa6ce59291d90ae348b2fa956cc66f31df605a3304a9325e494c94e2cf5b0485a",  # weETH/vbUSDT -> lltv 77%, oracle: RedStone weETH/ETH fundamental price, Chainlink ETH/USD and Chainlink USDT/USD.
        "0x76e311d4b0e2e6ae88ad9bab18063452a6d39837d7104c430ff62457b91cb2cb",  # weETH/vbUSDC -> lltv 77%, oracle: RedStone weETH/ETH fundamental price, Chainlink ETH/USD and Chainlink USDC/USD.
        "0x9f24e1fc2d1779d1e741327e109de381321e2ed862f295221043ceac2576b76e",  # weETH/vbUSDC -> lltv 86%, oracle: RedStone weETH/ETH fundamental price, Chainlink ETH/USD and Chainlink USDC/USD. Same oracle as the 77% weETH/vbUSDC market.
        "0xe92be41d66ac51b51d60ccf46cefb2ea3abb2c64ab4f9d5864e82a3b3d582cdd",  # weETH/vbUSDC -> lltv 86%, oracle: Chainlink weETH/ETH, Chainlink ETH/USD and Chainlink USDC/USD.
        "0xbb4fb94ca819744df6a8f3932fffad47d31e8d76d3c48216878295c4cf588caf",  # weETH/vbUSDT -> lltv 86%, oracle: RedStone weETH/ETH fundamental price, Chainlink ETH/USD and Chainlink USDT/USD.
        "0x0a8f3fd0965bfa6e94339cca629bec6ddac99f697ac74d808aa2d9f2c46b5f68",  # weETH/vbUSDT -> lltv 86%, oracle: Chainlink weETH/ETH, Chainlink ETH/USD and Chainlink USDT/USD.
        "0x80e60fe453223b0f84a567724f88190bef708420d24397157067d424429783e9",  # avKAT/KAT -> llt 77%, oracle ERC4626 avKAT/KAT vault rate
    ],
}

MARKETS_RISK_2 = {
    Chain.MAINNET: [
        "0x85c7f4374f3a403b36d54cc284983b2b02bbd8581ee0f3c36494447b87d9fcab",  # sUSDe/USDC -> lltv 91.5%, oracle: sUSDe vault
        "0xc581c5f70bd1afa283eed57d1418c6432cbff1d862f94eaf58fdd4e46afbb67f",  # USDe / USDC -> lltv 86%, same value asset but using hardcoded oracle
        "0x5f8a138ba332398a9116910f4d5e5dcd9b207024c5290ce5bc87bc2dbd8e4a86",  # ETH+/WETH -> lltv 94.5%, oracle: ETH+ / USD exchange rate adapter and Chainlink: ETH/USD. ETH+ token has monitoring.
        "0x85ab69d50add7daa0934b5224889af0a882f2e3b4572d82c771dd0875f4eaa9b",  # pufETH/WETH -> lltv 94.5%, oracle: pufETH vault exchange rate. Alike assets.
        "0xbf02d6c6852fa0b8247d5514d0c91e6c1fbde9a168ac3fd2033028b5ee5ce6d0",  # LBTC/USDC -> lltv 86%, oracle: Redstone LBTC / BTC Redstone redemption price feed and Chainlink BTC/USD. More info on LBTC/BTC: https://docs.redstone.finance/docs/data/lombard/#how-redstone-delivers-lbtcbtc-fundamental-price
        "0xdb8938f97571aeab0deb0c34cf7e6278cff969538f49eebe6f4fc75a9a111293",  # ETH+/USDC -> lltv 86%, oracle: ETH+ / USD exchange rate adapter and Chainlink: USDC/USD. ETH+ token has monitoring.
        "0xe4cfbee9af4ad713b41bf79f009ca02b17c001a0c0e7bd2e6a89b1111b3d3f08",  # tBTC/USDC -> lltv 77%, oracle: tBTC/USD UMA oracle that captures OEV and USDC/USD UMA oracle.
        "0x550edc2e9fe71158ccfa7c478a31f4e60ef508d94ada3931dc2aee4f666f8f81",  # yvUSDC-1/USDC -> lltv 91.5%, oracle: yvUSDC-1 vault rate.
        "0x973e9dd45799efe8775417bcc420a3ab84a583587b2108985746e2fe201d0c83",  # YFI/USDC -> lltv 77%, oracle: Chainlink YFI/USD and Chainlink USDC/USD.
        "0xb8fef900b383db2dbbf4458c7f46acf5b140f26d603a6d1829963f241b82510e",  # OETH/USDC -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink USDC/USD. OETH = ETH
        "0xeb17955ea422baeddbfb0b8d8c9086c5be7a9cfdefb292119a102e981a30062e",  # stcUSD/USDC -> lltv 91.5%, oracle: Ojo Yield Risk Engine stcUSD/cUSD Exchange Rate, RedStone Price Feed for cUSD_FUNDAMENTAL and Chainlink USDC/USD.
        "0x729badf297ee9f2f6b3f717b96fd355fc6ec00422284ce1968e76647b258cf44",  # syrupUSDC/USDC -> lltv 91.5%, oracle: syrupUSDC MaplePool vault rate. Oracle is using convertToAssets() to get the price but maple pool returns different amount, it should use convertToExitAssets() instead.
        "0x61765602144e91e5ac9f9e98b8584eae308f9951596fd7f5e0f59f21cd2bf664",  # weETH/USDC -> lltv 91.5%, oracle: redstone weETH/usdc exchange rate
        "0xc3b37a18d5b15f8e5b78bcdc014ffb3f22933bde4e5f6a36dedf36db87e68585",  # WETH/RLUSD -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink RLUSD/USD.
        "0x631e64ae8498821a5605bd3c14e253ffbf207f87411e2aeffc91a32a126cc13d",  # WETH/PYUSD -> lltv 86%, oracle: Chainlink ETH/USD and Chainlink PYUSD/USD.
        "0xc0ae375fd761ff19b3f04de5534c0f1ec110f80e1c2ede27c42c1c43c3040394",  # syrupUSDC/RLUSD -> lltv 91.5%, oracle: syrupUSDC MaplePool ERC4626 to USDC, chainlink USDC/USD and Chainlink RLUSD/USD.
        "0xffd010618ed3cb39bb2c5de0e3e58d3d2ec9f52187a180f29723c31756a939bc",  # cbBTC/RLUSD -> lltv 86%, oracle: chainlink cbBTC/USD and Chainlink RLUSD/USD.
        "0xa128dddc761075df9a9a60689f3a41a989b245aad506352c509c0c3a76a9ec6b",  # WBTC/RLUSD -> lltv 86%, oracle: Chainlink WBTC/BTC, Chainlink BTC/USD and Chainlink RLUSD/USD.
        "0xea4bfb18df0ee6bffb7b3f0270899a8adb92ab6b684709634c8276128813cfd4",  # weETH/RLUSD -> lltv 86%, oracle: chainlink weETH/ETH and chainlink ETH/USD and Chainlink RLUSD/USD.
        "0x88abdf8693e663144c3544b9442e9b04520016d6ebc57aa76424c00ab1683c9d",  # wstETH/RLUSD -> lltv 86%, oracle: Compound wstETH/ETH price feed, chainlink ETH/USD and Chainlink RLUSD/USD.
        "0xd9d2fc090bdbab1804ea960dd6669b62357787e5816f575f14ca4e6d999614bf",  # USDe/RLUSD -> lltv 91.5%, oracle: MorphoChainlinkOracleV2 — Chainlink USDe/USD + Chainlink RLUSD/USD.
        "0x48a0da254e4df7b1046baa5ef11beb7916203886ce153a07a6d28c5d63cf8fad",  # sUSDe/RLUSD -> lltv 91.5%, oracle: sUSDe ERC4626 vault, chainlink USDe/USD and Chainlink RLUSD/USD.
        "0xf5c5df23559b0fb56560a7578ea17d81e245153ba64b8132df026c9358864d27",  # wstETH/PYUSD -> lltv 86%, oracle: Compound wstETH/ETH feed, chainlink ETH/USD and Chainlink PYUSD/USD.
        "0xa5beccdffd156dfe8c0871f143648c512f0a34f37c8a4ae2ff31ebfe944641d1",  # sUSDS/PYUSD -> lltv 94.5%, oracle: sUSDS ERC4626 vault, chainlink USDS/USD and Chainlink PYUSD/USD.
        "0xc9629945524f3fde56c7e8854a6c3d48e76b9d97236abbe73c750fcc7aeb8501",  # syrupUSDC/PYUSD -> lltv 91.5%, oracle: syrupUSDC MaplePool ERC4626 to USDC, chainlink USDC/USD and Chainlink PYUSD/USD.
        "0x6a7e36eb088bd501d73f7ab4c5b8671358559341a78ce521c9e499dc0bc642b9",  # LBTC/PYUSD -> lltv 86%, oracle: Redstone LBTC_FUNDAMENTAL, chainlink BTC/USD and Chainlink PYUSD/USD.
        "0x85d59152eeeab7ca024804895b358868d8dd1e134171be400d7792d5604a212c",  # weETH/PYUSD -> lltv 86%, oracle: chainlink weETH/ETH and chainlink ETH/USD and Chainlink PYUSD/USD.
        "0x90ef0c5a0dc7c4de4ad4585002d44e9d411d212d2f6258e94948beecf8b4c0d5",  # sUSDe/PYUSD -> lltv 91.5%, oracle: sUSDe ERC4626 vault, chainlink USDe/USD and Chainlink PYUSD/USD.
        "0xd8a8e6667f58aa9229e8979bd619742b1660ee856c200a93e407dbccb7222323",  # cbBTC/PYUSD -> lltv 86%, oracle: chainlink cbBTC/USD and Chainlink PYUSD/USD.
        "0x6d2fba32b8649d92432d036c16aa80779034b7469b63abc259b17678857f31c2",  # wstETH/USDC -> lltv 86%, oracle: MorphoChainlinkOracleV2 —  Api3 wstETH/USD + Api3 USDC/USD.
        "0xba3ba077d9c838696b76e29a394ae9f0d1517a372e30fd9a0fc19c516fb4c5a7",  # cbBTC/USDC -> lltv 86%, oracle: MorphoChainlinkOracleV2, Api3 cbBTC/USD + Api3 USDC/USD.
        "0x15bb2a6af0c909eed19fb1f2ceeead34ecbdcba626de752c6b09389ee14eec32",  # kBTC/RLUSD -> lltv 86%, oracle: Chainlink BTC/USD and Chainlink RLUSD/USD.
        "0xe51f9aaad25d0e755429cf77076b3c2d37cb1228ed81f8a5482f2102c220eef5",  # kBTC/PYUSD -> lltv 86%, oracle: Chainlink BTC/USD and Chainlink PYUSD/USD.
        "0xbe50eed784490d6c32f398902b55eb5e1bd5af89e1f554993ad5fea899be090b",  # WBTC/PYUSD -> lltv 86%, oracle: Chainlink WBTC/BTC, Chainlink BTC/USD and Chainlink PYUSD/USD.
        "0x17f7ae1b52670010976b3fe41324cbb2b1eb7dd8f492e51764b2828371b86b84",  # fxSAVE/USDC -> lltv 91.5%, oracle: MorphoChainlinkOracleV2 — fxSAVE nav() adapter: vault rate * Stability Pool NAV (fxUSD at Curve USDC/fxUSD EMA, USDC at Chainlink USDC/USD). No quote feed (USDC = $1). Reverts when Chainlink USDC/USD is stale. fxSAVE has monitoring.
    ],
    Chain.BASE: [
        "0x6aa81f51dfc955df598e18006deae56ce907ac02b0b5358705f1a28fcea23cc0",  # wstETH/WETH -> lltv 96.5%, oracle: Chainlink wstETH-stETH Exchange Rate
        "0x6600aae6c56d242fa6ba68bd527aff1a146e77813074413186828fd3f1cdca91",  # cbETH/WETH -> lltv 96.5%, oracle: cbETH-ETH logocbETH-ETH Exchange Rate
        "0x78d11c03944e0dc298398f0545dc8195ad201a18b0388cb8058b1bcb89440971",  # weETH/WETH -> lltv 91.5%, oracle: Chainlink weETH / eETH Exchange Rate
        "0xfd0895ba253889c243bf59bc4b96fd1e06d68631241383947b04d1c293a0cfea",  # weETH/WETH -> lltv 94.5%, oracle: Chainlink weETH / eETH Exchange Rate
        "0xdaa04f6819210b11fe4e3b65300c725c32e55755e3598671559b9ae3bac453d7",  # AERO/USDC -> lltv 62.5%, oracle: Chainlink AERO/USD and Chainlink USDC/USD
        "0x5189c48e1d333d250642a96b90dc926c53f897d8b8f9e8fea71a4b14e9053fde",  # steakSUSDS/USDC -> lltv: 96.5%, oracle: Maker's SSR oracle for sUSDS / USDS and dummy oracle for USDC returns 1. USDS = USDC
        "0xdba352d93a64b17c71104cbddc6aef85cd432322a1446b5b65163cbbc615cd0c",  # cbETH/USDC -> lltv 86.5%, oracle: Chainlink cbETH/ETH and Chainlink ETH/USD and Chainlink USDC/USD -> but low liquidity
        "0x7f90d72667171d72d10d62b5828d6a5ef7254b1e33718fe0c1f7dcf56dd1edc7",  # bsdETH/WETH -> lltv 91.5%, oracle: bsdETH total supply. bsdETH token has internal monitoring.
        "0x144bf18d6bf4c59602548a825034f73bf1d20177fc5f975fc69d5a5eba929b45",  # wsuperOETHb/WETH -> lltv 91.5%, oracle: Vault exchange rate for wsuperOETHb/superOETHb, superOETHb=ETH. wsuperOETHb token has internal monitoring.
        "0x67a66cbacb2fe48ec4326932d4528215ad11656a86135f2795f5b90e501eb538",  # superOETHb/USDC -> lltv 77%, oracle: Chainlink ETH/USD and Chainlink USDC/USD, 1ETH=1superOETHb
        "0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109",  # cbXRP/USDC -> lltv 62.5%, oracle: Chainlink XRP/USD
        "0xfdfecf85a4dd90a7637ae2aaf28b35061166f0e62bfc714c565eed9f7e959783",  # cbXRP/USDC -> lltv 77%, oracle: Chainlink XRP/USD, Higher LLTV.
        "0x9125d0fa03c3137166df68bcc72283477830de2a4a5536512374c573ad4583c3",  # cbLTC/USDC -> lltv 62.5%, oracle: Chainlink LTC/USD
        "0x30767836635facec1282e6ef4a5981406ed4e72727b3a63a3a72c74e8279a8d7",  # LBTC/cbBTC -> lltv 94.5%, oracle: RedStone Price Feed for LBTC_FUNDAMENTAL: https://app.redstone.finance/app/feeds/base/lbtc_fundamental/
        "0x0b2df036bb06b49d893a8f5578cb5a31619f46d7a79cbf11783838204cfdf9e3",  # YFI/USDC -> lltv 77%, oracle: Chainlink YFI/USD and Chainlink USDC/USD.
        "0x0ca10126f6c94cbd9cf0a48cc9516ae5e3dec5aa68303e6d988ee37c5149bf0d",  # cbETH/USDC -> lltv 77%, oracle: MorphoChainlinkOracleV2 Chainlink cbETH/USD; no quote feed (USDC = $1).
        "0x7d3f751bf7006ac705a32784935410ccd661f1c92a96b67df51107fc4ca56755",  # VVV/USDC -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink VVV/USD and Chainlink USDC/USD.
        "0x76629002c9fdb20fb2092053a4f22c5c65e04a81887218b9546f2a2d82b4c0a8",  # cbHYPE/USDC -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink HYPE/USD; no quote feed (USDC = $1), 1 cbHYPE = 1 HYPE.
    ],
    Chain.KATANA: [
        "0xfe6cb1b88d8830a884f2459962f4b96ae6e38416af086b8ae49f5d0f7f9fc0cd",  # POL/vbUSDC -> lltv 77%, oracle: Chainlink POL/USD and Chainlink USDC/USD
        "0xdf0f160d591f02931e44010763f892a51a480257a5ff21c41ebff874b0c7d258",  # BTCK/vbUSDT -> lltv 77%, oracle: Redstone BTC/USD
        "0x0e9d558490ed0cd523681a8c51d171fd5568b04311d0906fec47d668fb55f5d9",  # BTCK/vbUSDC -> lltv 77%, oracle: Redstone BTC/USD
        "0x913c787d438ca1dab5f5485c2d2d6e2aa2dfee47a5f02edd11331ad25b219dcf",  # KAT/vbUSDC -> lltv 62.5%, oracle: Chainlink KAT/USD and Chainlink USDC/USD.
        "0x24e50037bacb39950700c00851d5260e61975fb79f252ae2adbf7fdbd8db7290",  # KAT/vbUSDT -> lltv 62.5%, oracle: Chainlink KAT/USD and Chainlink USDT/USD.
        "0x95f193f8f999718f3ce043249f12bfaea07458aae5343fc8d6355792cc17fa6c",  # avKAT/vbUSDT -> lltv 62.5%, oracle: Custom oracle ERC4626 avKAT*exit-fee/KAT, Chainlink KAT/USD and Chainlink USDT/USD.
        "0xbd48214a2f12e951da20ad0b8fd83b611c693b5bbaa280b68ba4075678f2a138",  # avKAT/vbUSDC -> lltv 62.5%, oracle: Custom oracle ERC4626 avKAT*exit-fee/KAT, Chainlink KAT/USD and Chainlink USDC/USD.
        "0x071ed2047610c7b33e1540e49fcc0a6852cb783cca0dd7dc428f32fd791a020f",  # wstETH/AUSD -> lltv 86%, oracle: RedStone Price Feed for wstETH. USD=AUSD.
        "0xa7cd449cc319d65be3d0926d6b6f599a8c3434bd95ba3e91bbf1ee5e80e72b56",  # LBTC/vbUSDC -> lltv 86%, oracle: RedStone Price Feed for LBTC_FUNDAMENTAL and RedStone BTC/USD. USD=vbUSDC.
        "0x2c4f26c76b4de51d3c9260c15a796cd2a35efab17786d0aa78ca2e638b0f8ba8",  # yvvbUSDC/vbETH -> lltv 77%, oracle: yearn vault exchange rate. Chainlink ETH/USD and Chainlink USDC/USD.
        "0x61fcb4d6d1534eedeb0e0bea361745f727d73f14569d231c4a2b39232b6b7312",  # yvvbUSDT/vbWBTC -> lltv 77%, oracle: yearn vault exchange rate. Chainlink WBTC/USD and Chainlink USDT/USD.
    ],
    Chain.HYPEREVM: [
        "0xd13b1bad542045a8dc729fa0ffcc4f538b9771592c2666e1f09667dcf85804fc",  # WHYPE/USDC -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — RedStone Price Feed for HYPE; no quote feed (USDC = $1). Same oracle as 77% WHYPE/USDC.
        "0xd7d38220652d19c87099c3b23de9a70a1893620a050c635d1a94bd947c9c59a8",  # WHYPE/USDC -> lltv 77%, oracle: MorphoChainlinkOracleV2 — RedStone Price Feed for HYPE; no quote feed (USDC = $1). Same oracle as 62.5% WHYPE/USDC.
        "0xe7aa046832007a975d4619260d221229e99cc27da2e6ef162881202b4cd2349b",  # kHYPE/USDC -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — RedStone kHYPE_FUNDAMENTAL (kHYPE/HYPE) × RedStone HYPE/USD; no quote feed (USDC = $1).
        "0x96c47d3797394dd25e33f814216793a89d2e6edcc54d1dac3ab4c2b2d82a73b9",  # kHYPE/USDC -> lltv 77%, oracle: MorphoChainlinkOracleV2 — RedStone kHYPE/USD ÷ RedStone USDC/USD (spot).
    ],
    Chain.ROBINHOOD: [
        "0x50bc39b5722fb5634c436d74c6787f3c125b879e7b73cf9e9ecc01bbb57b8e55",  # SPY/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink RHSPY/USD and Chainlink USDG/USD. Broad index ETF; equity feeds only move in trading hours, so weekend gaps are absorbed by the low LLTV.
        "0xc845da65a020ddca5f132efa8fea79676d8edfdea504226a4c01e7a9e34cddd6",  # USDe/USDG -> lltv 91.5%, oracle: MetaOracleDeviationTimelock (Steakhouse) — primary MorphoChainlinkOracleV2 fixed 1 USDe = 1 USDG (no feeds); backup MorphoChainlinkOracleV2 Chainlink USDE/USD, no quote feed (USDG = $1). Deviation 0.5%, challenge timelock 16h, healing 24h. Same-value stables.
    ],
}

MARKETS_RISK_3 = {
    Chain.MAINNET: [
        "0x0cd36e6ecd9d846cffd921d011d2507bc4c2c421929cec65205b3cd72925367c",  # Curve TricryptoLLAMA LP / crvUSD -> collaterals: crvUSD, wstETH, tBTC.
        "0xba761af4134efb0855adfba638945f454f0a704af11fc93439e20c7c5ebab942",  # rsETH/WETH -> lltv 94.5%, oracle: origami rsETH/ETH which calls KELP_LRT_ORACLE.rsETHPrice(). Oracle address: https://etherscan.io/address/0x349A73444b1a310BAe67ef67973022020d70020d
        "0xa0534c78620867b7c8706e3b6df9e69a2bc67c783281b7a77e034ed75cee012e",  # ezETH/WETH -> lltv 94.5%, oracle: origami ezETH/ETH which calls renzoOracle()).calculateRedeemAmount(). It is hypothetical price, not the actual price.
        "0x8e7cc042d739a365c43d0a52d5f24160fa7ae9b7e7c9a479bd02a56041d4cf77",  # USR/USDC -> lltv 91.5%, oracle: USR/USD price aggregator which is checking reserves and defining max price as 1
        "0x97bb820669a19ba5fa6de964a466292edd67957849f9631eb8b830c382f58b7f",  # MKR/USDC -> lltv 77%, oracle: Chainlink MKR/USD and Chainlink USDC/USD.
        "0x718af3af39b183758849486340b69466e3e89b84b7884188323416621ee91cb7",  # UNI/USDC -> lltv 62%, oracle: Chainlink UNI/USD and Chainlink USDC/USD.
        "0x9c765f69d8a8e40d2174824bc5107d05d7f0d0f81181048c9403262aeb1ab457",  # LINK/USDC -> lltv 77%, oracle: Chainlink LINK/USD and Chainlink USDC/USD.
        "0xb7ad412532006bf876534ccae59900ddd9d1d1e394959065cb39b12b22f94ff5",  # agETH/WETH -> lltv 91.5%, oracle: rsETH/ETH exchange rateainlink ETH/USD. Alike assets.
        "0x1eda1b67414336cab3914316cb58339ddaef9e43f939af1fed162a989c98bc20",  # USD0++/USDC -> lltv 96.5%, oracle: Naked USD0++ price feed adapter
        "0xf9e56386e74f06af6099340525788eec624fd9c0fc0ad9a647702d3f75e3b6a9",  # clUSD/USDC -> lltv 96.5%, oracle: Chainlink clUSD/USD
        "0xd9e34b1eed46d123ac1b69b224de1881dbc88798bc7b70f504920f62f58f28cc",  # wstUSR/USDC -> lltv 91.5%, oracle: wstUSR vault rate. USR/USD price aggregator which is checking reserves and defining max price as 1
        "0x53ed197357128ed96070e20ba9f5af4250cda6c67dcac5246876beb483f51303",  # sDOLA/USDC -> lltv 91.5%, oracle: sDOLA vault rate. DOLA = USDC hardcoded oracle.
        "0x7a7018e22a8bb2d08112eae9391e09f065a8ae7ae502c1c23dc96c21411a6efd",  # EIGEN/USDC -> lltv 77%, oracle: Redstone EIGEN/USD. USD = USDC.
        "0xce68c7aa336675e42bbc8eaa8b5ecc7ebd816bf8625b5316330c6ac2dabc4cf2",  # SolvBTC/BTC -> lltv 94.5%, oracle: upgradeable MetaOracleDeviationTimelock with prime oracle morpho oracle with 1:1 hardcoded rate. same assets
        "0xbbf7ce1b40d32d3e3048f5cf27eeaa6de8cb27b80194690aab191a63381d8c99",  # siUSD/USDC -> lltv 91.5%, oracle: infinity accouting contract provides the price iUSD, vault rate siUSD to iUSD. usdc = 1 using dummy oracle.
        "0x0c93c623fd2a78a2ffa36b019f74c400c3f3d81fcb22851c88e0c96e510f9689",  # PT-siUSD-7JAN2027/USDC -> lltv 86%, oracle: MorphoChainlinkOracleV2 — wrapper over PendleSparkLinearDiscountOracle 15%/yr, no AMM TWAP. Answer = linear * min(SY.exchangeRate(), YT.pyIndexStored()) / YT.pyIndexStored(), so a siUSD loss below the saved index scales the price down and yield above the index is ignored. InfiniFi RT (baseFeedTwo) and dummy USDC (quote, $1).
        "0xe3df58f9d3011b7481ff36b939fa5f8da642f34ea5792d25d3958dbf1efa26d7",  # USD3/USDC -> lltv 91.5%, oracle: MorphoChainlinkOracleV2, USD3 ERC4626 vault rate (underlying USDC). No price feeds; USDC = $1.
        "0xd10718e2454aab539f7b128f46fd4248347bf3da0b360f5e5496709b29d3a4b3",  # USD3/USDT -> lltv 91.5%, oracle: MorphoChainlinkOracleV2 — USD3 ERC4626 vault rate (underlying USDC) + Chainlink USDC/USD; quote Chainlink USDT/USD.
        "0x58b0c70641e969cff5ff797d9d67bf0b88d7264f9f2848a66ed2f17df9f08181",  # PT-stcUSD-18MAR2027/USDC -> lltv 86%, oracle: MorphoChainlinkOracleV2 — LossAdjustedPTFeed over Pendle linear discount 26.3%/yr, no AMM TWAP. Answer = linear * min(1, SY.exchangeRate() / YT.pyIndexStored()), so a stcUSD loss below the saved index scales the price down. RedStone cUSD_FUNDAMENTAL (baseFeedTwo) and Chainlink USDC/USD (quote).
    ],
    Chain.BASE: [
        "0x4944a1169bc07b441473b830308ffe5bb535c10a9f824e33988b60738120c48e",  # LBTC/cbBTC -> lltv 91.5%, oracle: Custom moonwell oracle. Base feed is fetched from upgradeable oracle which uses 2 oracles. Primary oracle is redstone oracle, if the price changes more than 2% than it uses fallback oracle chainlink oracle. Chainlink didn't have an exchange rate feed. Redstone was the only provider for the LBTC reserves.
        "0x214c2bf3c899c913efda9c4a49adff23f77bbc2dc525af7c05be7ec93f32d561",  # wrsETH/WETH -> lltv 94.5%, oracle: Chainlink wrsETH/ETH exchange rate
        "0x6a331b22b56c9c0ee32a1a7d6f852d2c682ea8b27a1b0f99a9c484a37a951eb7",  # weETH/USDC -> lltv 77%, oracle: Chainlink weETH / eETH Exchange Rate and Chainlink ETH/USD and Chainlink USDC/USD
        "0x52a2a376586d0775e3e80621facc464f6e96d81c8cb70fd461527dde195a079f",  # LBTC/USDC -> lltv 86%, oracle: RedStone Price Feed for LBTC/BTC  and Chainlink BTC/USD
        "0xdc69cf2caae7b7d1783fb5a9576dc875888afad17ab3d1a3fc102f741441c165",  # rETH/WETH -> lltv 94.5%, oracle: Chainlink rETH/ETH, high risk oracle
        "0x0103cbcd14c690f68a91ec7c84607153311e9954c94ac6eac06c9462db3fabb6",  # rETH/EURC -> lltv 94.5%, oracle: Chainlink rETH/ETH, high risk oracle
        "0x73527ddd796e6d4f48387adaae36f6f3d49d606d7f2a15eb0c931416a58875d8",  # cbDOGE/USDC -> lltv 62.5%, oracle: Chainlink DOGE/USD
        "0x6b18063dad27c7493f47350f7c066f430e004feb78d00e9b1d46d6b5098fee92",  # VVV/USDC -> lltv 77%, oracle: MorphoChainlinkOracleV2 — Chainlink VVV/USD (OCR2); no quote feed (USDC = $1).
    ],
    Chain.KATANA: [
        "0xf7fc5cc82200ddf8f23188ddbd6727eda2c8bc41863e91fb767bbc6e4f71890e",  # siUSD/vbUSDC -> lltv 86%, oracle: MorphoChainlinkOracleV2, Chainlink SIUSD/USD; no quote feed (vbUSDC = USD).
        "0xc715b319c48d69c9b176297a1ae175d61e4facb4e9a2c00ffd00026c5a54a5da",  # PT-siUSD-7JAN2027-(ETH)/vbUSDC -> lltv 86%, oracle: MorphoChainlinkOracleV2 — linear discount feed (15%/yr to 1 at 7 Jan 2027, no AMM TWAP, no InfiniFi exchange rate). No quote feed (vbUSDC = $1). Bridged Ethereum PT. A siUSD loss does not scale this price down, unlike the mainnet PT-siUSD oracle.
        "0xea8f588be62079a1ad874bf7c7217166b323e0fe8ea3e59b584430ed1b859ace",  # stcUSD/vbUSDC -> lltv 86%, oracle: MorphoChainlinkOracleV2, Chainlink STCAPUSD/CAPUSD exchange rate, Chainlink CAPUSD/USD and Chainlink USDC/USD.
    ],
    Chain.ARBITRUM: [
        "0x71c2954e00c8f72864600c9d1d1cd70fa15202c4294cd938d80add3be2eced26",  # sUSDai/USDC -> lltv 91.5%, oracle: Chronicle sUSDai/USD and Chainlink USDC/USD.
    ],
    Chain.ROBINHOOD: [
        "0x69400cfe81f2ae381b9a9f27076a4d637338379d999e9ffdfbde52f0876312ee",  # META/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink Robinhood META/USD and Chainlink USDG/USD. Single stock, gap risk outside trading hours.
        "0x66306c087add8907752320b309934abcc354d21626de8115c79df49d9c214edc",  # NVDA/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink RHNVDA/USD and Chainlink USDG/USD. Single stock, gap risk outside trading hours.
        "0x95312f02c1dae8407b2c80468a5657a9bd19c45ac277f1a61aa52c11444c5314",  # NVDA/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink RHNVDA/USD (different proxy than the USDG-quoted NVDA market); no quote feed (USDG = $1). Single stock, gap risk outside trading hours.
        "0x21ea2a012b888120e328775c2a7bf6fb4619cf4c4c631ad1c9b6db51f8882d5a",  # SPCX/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink Robinhood SPCX/USD and Chainlink USDG/USD. Single stock, gap risk outside trading hours.
        "0x10151e2ac82a820153520d9d77d56de1c84775e23b79bdc11e2e34282d9afa10",  # SPCX/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — same Chainlink Robinhood SPCX/USD feed as the USDG-quoted market; no quote feed (USDG = $1). Single stock, gap risk outside trading hours.
        "0xe29c7d3790037800101ecbad9c45de2067698d206cbcab7c25069a9f43c9eb98",  # TSLA/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink RHTSLA/USD; no quote feed (USDG = $1). Single stock, gap risk outside trading hours.
        "0x947ae981cc823024ea00b602f6ea72d049cac05d66ef096198ceeb998651c175",  # AAPL/USDG -> lltv 62.5%, oracle: MorphoChainlinkOracleV2 — Chainlink Robinhood AAPL/USD; no quote feed (USDG = $1). Single stock, gap risk outside trading hours.
        "0xeb1739b2a69dd22a4285d366a06698a01018b37c24d2994fefe19cc72f313613",  # SPY/USDG -> lltv 77%, oracle: MorphoChainlinkOracleV2 — Chainlink RHSPY/USD; no quote feed (USDG = $1). Same SPY feed as the 62.5% market, but higher LLTV, so weekend gaps are not absorbed the same way.
    ],
}

MARKETS_RISK_4 = {
    Chain.MAINNET: [
        "0x3c83f77bde9541f8d3d82533b19bbc1f97eb2f1098bb991728acbfbede09cc5d",  # rETH/WETH -> lltv 94.5%, oracle: gravita rETH/ETH. Can change owner and aggregator.
        "0xe95187ba4e7668ab4434bbb17d1dfd7b87e878242eee3e73dac9fdb79a4d0d99",  # EIGEN/USDC -> lltv 77%, oracle: Redstone EIGEN/USD. USD = USDC.
        "0x444327b909aa41043cc4f20209eefb2fbb37f1c38ff9ca312374a4ecc3f0a871",  # SolvBTC/USDC -> lltv 86%, oracle: chainlink BTC/USD and chainlink USDC/USD
        "0x2287407f0f42ad5ad224f70e4d9da37f02770f79959df703d6cfee8afc548e0d",  # STONE/WETH -> lltv 94.5%, centralization risk
        "0xf78b7d3a62437f78097745a5e3117a50c56a02ec5f072cba8d988a129c6d4fb6",  # beraSTONE/WETH -> lltv 91.5%, centralization risk. chainlink ETH/USD
        "0xcacd4c39af872ddecd48b650557ff5bcc7d3338194c0f5b2038e0d4dec5dc022",  # rswETH/WETH -> lltv 94.5%, unknown asset
        "0x0eed5a89c7d397d02fd0b9b8e42811ca67e50ed5aeaa4f22e506516c716cfbbf",  # pufETH/WETH -> lltv 86%, oracle: pufETH vault exchange rate. Low liquidity market.
        "0x7e9c708876fa3816c46aeb08937b51aa0461c2af3865ecb306433db8a80b1d1b",  # pufETH/USDC -> lltv 77%, oracle: pufETH vault exchange rate. Low liquidity market.
        "0x514efda728a646dcafe4fdc9afe4ea214709e110ac1b2b78185ae00c1782cc82",  # swBTC/WBTC -> lltv 94.5%, same asset, check swBTC liquidity before moving up
        "0x20c488469064c8e2f892dab33e8c7a631260817f0db57f7425d4ef1d126efccb",  # Re7wstETH/WETH -> lltv 91.5%, unknown asset
        "0xd925961ad5df1d12f677ff14cf20bac37ea5ef3b325d64d5a9f4c0cc013a1d47",  # stUSD/USDC -> lltv 96.5%, oracle: stUSD vault rate. Angle transmuter handles USDA -> USDC conversion.
        "0xbf6687cb042a09451e66ebc11d7716c49fb8ccc75f484f7fab0eed6624bd5838",  # mMEV/USDC -> lltv 91.5%, oracle: Midas price oracle mMEV/USD. More info at: https://docs.midas.app/defi-integration/price-oracle
        "0x83b7ad16905809ea36482f4fbf6cfee9c9f316d128de9a5da1952607d5e4df5e",  # csUSDL/USDC -> lltv 96.5%, oracle: wUSDL / USDL vault rate.
        "0xe1b65304edd8ceaea9b629df4c3c926a37d1216e27900505c04f14b2ed279f33",  # RLP/USDC -> lltv 86%, oracle: RLP oracle where the price is set manually, but must be in bounds. Owner of the proxy is multisig.
        "0x8b1bc4d682b04a16309a8adf77b35de0c42063a7944016cfc37a79ccac0007b6",  # slvlUSD/USDC -> lltv 91.5%, oracle: slvlUSD vault rate. lvlUSD = USDC
        "0x95c28d447950ca6c8bbfd25fc05b80b1fd7a1cdd17a3610b4b3f1ffc8dc2e2ed",  # mHYPER/USDC -> lltv 86%, oracle: MHyperCustomAggregatorFeed
        "0xe83d72fa5b00dcd46d9e0e860d95aa540d5ec106da5833108a9f826f21f36f52",  # AA_FalconXUSDC/USDC -> lltv 77%, oracle: TranchesChainlinkOracle virtual price of current tranches.
        "0x4fa31e3f8ba345227d44e1cf48559eea53a90dd5311dc006984c060f2f311d96",  # FXRP/RLUSD -> lltv 77%, oracle: RedStone Price Feed for XRP and Chainlink RLUSD/USD. FXRP priced as XRP.
    ],
    Chain.BASE: [
        "0xff0f2bd52ca786a4f8149f96622885e880222d8bed12bbbf5950296be8d03f89",  # USR/USDC -> lltv 91.5%, oracle: pyth USR/USD and pyth USDC/USD
    ],
    Chain.KATANA: [],
    Chain.ROBINHOOD: [
        "0x7408b08b03e05ffd2d21c797489a0e77a28e4bb36acb4e827c69e805d06272b4",  # GOOGL/USDG -> lltv 77%, oracle: MorphoChainlinkOracleV2 — Chainlink Robinhood GOOGL/USD; no quote feed (USDG = $1). Single stock at a higher LLTV; the equity feed is stale outside trading hours, so a gap can clear the 23% buffer before the oracle moves.
    ],
}

MARKETS_RISK_5 = {
    Chain.MAINNET: [
        "0xbfed072faee09b963949defcdb91094465c34c6c62d798b906274ef3563c9cac",  # srUSD/USDC -> lltv 91.5%, oracle: saving rate module price. rUSD(USD) is underlying asset. rUSD = USDC hardcoded oracle.
        "0x0f9563442d64ab3bd3bcb27058db0b0d4046a4c46f0acd811dacae9551d2b129",  # sdeUSD/USDC -> lltv 91.5%, oracle: sdeUSD vault rate. Redstone oracle deusd/usd price, 24hour heartbeat, deviation 0.2%: https://app.redstone.finance/app/feeds/ethereum-mainnet/deusd_fundamental/
    ],
    Chain.BASE: [],
    Chain.KATANA: [
        "0x16ded80178992b02f7c467c373cfc9f4eee7f0356df672f6a768ec92b2ffdeff",  # yUSD/vbUSDC -> lltv 86%, oracle: yUSD vault rate. yUSD = vbUSDC hardcoded oracle.
    ],
}

# Midnight (fixed-rate) credit takes the tier of the variable-rate market with the same
# loan token and collateral: (loan token, collateral token), lowercase -> that Morpho
# Blue market. Credit against a collateral that is not listed here is tier 5.
MIDNIGHT_REFERENCE_MARKETS: dict[Chain, dict[tuple[str, str], str]] = {
    Chain.BASE: {
        # USDC loans; each Midnight family uses the LLTV of its reference market.
        (
            "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
            "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",
        ): "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836",  # cbBTC/USDC, lltv 86%
        (
            "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
            "0x4200000000000000000000000000000000000006",
        ): "0x8793cf302b8ffd655ab97bd1c695dbd967807e8367a65cb2f4edaf1380ba1bda",  # WETH/USDC, lltv 86%
        (
            "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
            "0xcb585250f852c6c6bf90434ab21a00f02833a4af",
        ): "0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109",  # cbXRP/USDC, lltv 62.5%
    },
}

# Define base allocation tiers
ALLOCATION_TIERS = {
    1: 1.01,  # Risk tier 1 max allocation # TODO: think about lowering this to 0.80 but some vaults use 100% allocation to one market
    2: 0.30,  # Risk tier 2 max allocation
    3: 0.10,  # Risk tier 3 max allocation
    4: 0.05,  # Risk tier 4 max allocation
    5: 0.01,  # Unknown market max allocation
}

# Risk-1 vaults allow 70% risk-1 + 30% risk-2 exposure.
MAX_RISK_THRESHOLDS = {
    1: 1.30,  # Risk tier 1 max total risk
    2: 2.30,  # Risk tier 2 max total risk
    3: 3.50,  # Risk tier 3 max total risk
    4: 4.60,  # Risk tier 4 max total risk
    5: 5.00,  # Risk tier 5 max total risk
}


@dataclass(frozen=True)
class ExposureAssessment:
    """Shared risk-policy result for one vault market exposure."""

    allocation_ratio: float
    market_risk_level: int
    allocation_threshold: float
    risk_score: float
    bad_debt_ratio: float

    @property
    def allocation_exceeded(self) -> bool:
        """Return whether the allocation exceeds its configured tier limit."""
        return self.allocation_ratio > self.allocation_threshold

    @property
    def bad_debt_exceeded(self) -> bool:
        """Return whether market bad debt exceeds the alert threshold."""
        return self.bad_debt_ratio > BAD_DEBT_RATIO


BAD_DEBT_RATIO = 0.005
LIQUIDITY_THRESHOLD = 0.02
# Vault V2 withdrawals are served only from idle assets plus the single liquidity adapter
# market, so it cannot walk the whole withdraw queue like V1.
V2_LIQUIDITY_THRESHOLD = 0.02
MIN_VAULT_ASSETS_USD = 10_000
# Bad debt is only calculated for markets where a vault's own position is worth at
# least this much, since each market costs API requests. The vault cannot lose more
# than its position, whatever the size of the market.
MIN_BAD_DEBT_POSITION_USD = 100


def get_market_allocation_threshold(market_risk_level: int, vault_risk_level: int) -> float:
    """Return the maximum allocation for a market/vault risk-tier pair with small buffer."""
    adjusted_risk = max(1, market_risk_level - (vault_risk_level - 1))
    return ALLOCATION_TIERS[adjusted_risk] * 1.0001


def _build_market_risk_levels() -> dict[tuple[Chain, str], int]:
    """Index every configured market by (chain, lowercase id); the lowest tier wins on duplicates."""
    levels: dict[tuple[Chain, str], int] = {}
    for risk_level, markets_by_chain in (
        (1, MARKETS_RISK_1),
        (2, MARKETS_RISK_2),
        (3, MARKETS_RISK_3),
        (4, MARKETS_RISK_4),
        (5, MARKETS_RISK_5),
    ):
        for chain, market_ids in markets_by_chain.items():
            for market_id in market_ids:
                levels.setdefault((chain, market_id.lower()), risk_level)
    return levels


_MARKET_RISK_LEVELS = _build_market_risk_levels()


def get_market_risk_level(market_id: str, chain: Chain) -> int:
    """Return the configured 1-5 risk tier for a Morpho market, or 5 if unlisted."""
    return _MARKET_RISK_LEVELS.get((chain, market_id.lower()), 5)


def get_midnight_risk_level(chain: Chain, loan_token: str, collateral_tokens: Iterable[str]) -> int:
    """Return the 1-5 risk tier of Midnight credit in markets with the given collaterals.

    A Midnight market accepts several collaterals, and a borrower can post any of them,
    so the riskiest one sets the tier. Each collateral has the tier of its reference
    Morpho Blue market in ``MIDNIGHT_REFERENCE_MARKETS``, or 5 without one. The loan
    token itself as collateral adds no risk.

    Args:
        chain: Chain of the markets.
        loan_token: Token the credit is denominated in.
        collateral_tokens: Tokens the markets accept as collateral.

    Returns:
        The highest tier among the collaterals, or 1 when the loan token is the only one.
    """
    references = MIDNIGHT_REFERENCE_MARKETS.get(chain, {})
    loan = loan_token.lower()
    level = 1
    for token in collateral_tokens:
        collateral = token.lower()
        if collateral == loan:
            continue
        reference = references.get((loan, collateral))
        level = max(level, get_market_risk_level(reference, chain) if reference else 5)
    return level


def assess_exposure(
    allocation_ratio: float,
    market_risk_level: int,
    vault_risk_level: int,
    *,
    bad_debt: float = 0,
    borrow_assets: float = 0,
) -> ExposureAssessment:
    """Apply common allocation, weighted-risk, and bad-debt policy.

    ``bad_debt`` and ``borrow_assets`` only need to share a unit.
    """
    allocation_ratio = min(max(allocation_ratio, 0), 1.0)
    bad_debt_ratio = calculate_bad_debt_ratio(bad_debt, borrow_assets)
    return ExposureAssessment(
        allocation_ratio=allocation_ratio,
        market_risk_level=market_risk_level,
        allocation_threshold=get_market_allocation_threshold(market_risk_level, vault_risk_level),
        risk_score=market_risk_level * allocation_ratio,
        bad_debt_ratio=bad_debt_ratio,
    )


def calculate_bad_debt_ratio(bad_debt: float, borrow_assets: float) -> float:
    """Return bad debt as a share of borrowed assets, or zero without borrows."""
    return bad_debt / borrow_assets if borrow_assets > 0 else 0


def is_bad_debt_excessive(bad_debt: float, borrow_assets: float) -> bool:
    """Return whether a market exceeds the common bad-debt alert threshold."""
    return calculate_bad_debt_ratio(bad_debt, borrow_assets) > BAD_DEBT_RATIO


def is_low_liquidity(
    total_assets_usd: float,
    liquidity_usd: float,
    threshold: float = LIQUIDITY_THRESHOLD,
) -> bool:
    """Return whether a material vault has less than ``threshold`` of its assets liquid."""
    if total_assets_usd < MIN_VAULT_ASSETS_USD:
        return False
    return liquidity_usd / total_assets_usd < threshold
