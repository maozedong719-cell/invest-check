#!/usr/bin/env python3
"""USDC 四池盯链机器人（另外盯 USDe 脱锚、Aave 上的 USDe 抵押规模、USDC/USDT 脱锚、Compound 新的链上提案、
Aave/Compound 利用率越过利率拐点、存款利率突变，标普 500 / QQQ / 比特币跌到买入档位，
以及椭圆曲线密码的"量子金丝雀"：公钥公开的比特币谜题地址、2009–2010 年老币有没有被转走，以太坊上没人有私钥的地址有没有发出交易；
还有 NIST 有没有发布新的密码淘汰时间表，以太坊上的 USDC 合约有没有被暂停、升级或换管理员，
Aave USDC 池里两个大户的存款有没有大幅减少，Morpho 金库有没有把钱放进 Midnight 定期借贷，
以及 Sky 的 sUSDS：USDS 价格、兑换池里的 USDC、兑换有没有暂停或被冻结、储蓄利率、盈余账户，
还有那两个大户在 sUSDS 的存款）。

由 GitHub Actions 每 10 分钟运行一次，读取以太坊主网上 4 个 USDC 池子的链上数据和行情，
发现异常时通过 Bark 推送到手机。只用 Python 标准库。

推送密钥从环境变量 BARK_KEY 读取（GitHub Secrets），代码和日志里都不会出现。
"""
import argparse
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

# ---------- 监控对象 ----------
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
AAVE_ATOKEN = "0x98C23E9d8f34FEFb1B7BD6a91B7FF122F4e16F5c"  # Aave V3 aEthUSDC
AAVE_POOL = "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"    # Aave V3 主池（读利率和利率策略）
# Aave USDC 池里的两个大户（2026-12-15 合计约占存款 27%，是池里现金的 2.7 倍，都没有借款、随时能走）
AAVE_WHALES = {"A": "0x176f3dab24a159341c0509bb36b833e7fdd0a132",   # 12/15 存款约 3.97 亿
               "B": "0xd00e0079b8cab524f3fa20ea879a7736e512a5fc"}   # 12/15 取走 3 亿换去 Sky 后还剩约 3.28 亿
COMET = "0xc3d688B66703497DAA19211EEdff47f25384cdc3"        # Compound V3 cUSDCv3
MORPHO_VAULTS = {
    "steak": ("Morpho Steakhouse Prime", "0xbeef088055857739C12CD3765F20b7679Def0f51"),
    "gaunt": ("Morpho Gauntlet Prime", "0x8c106EEDAd96553e64287A5A6839c3Cc78afA3D0"),
}
POOL_NAMES = {"aave": "Aave V3", "comp": "Compound V3", **{k: v[0] for k, v in MORPHO_VAULTS.items()}}
# Morpho V2 金库自己不放现金，钱都借在 Morpho Blue 的各个市场里。平时取款只会从"取款市场"
# （liquidityAdapter + liquidityData 指定的那一个市场）拿钱，那里不够就报 insufficient liquidity；
# 想从其他市场取，要先调用强制取款（forceDeallocate），按适配器设定的比例付罚金。
MORPHO_BLUE = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"

# USDe：Aave 上最大的一类稳定币抵押品（循环借贷借走的是 USDC），脱锚时 Aave USDC 池可能出坏账
USDE_CURVE = "0x02950460E2b9529D0E00284A5fA2d7bDF3fA4d72"   # Curve USDe/USDC 池（coin0=USDe, coin1=USDC）
A_USDE = "0x4F5923Fc5FD4a93352581b38B7cD26943012DECF"       # Aave V3 aEthUSDe
A_SUSDE = "0x4579a27aF00A62C0EB156349f31B345c08386419"      # Aave V3 aEthsUSDe
SUSDE = "0x9D39A5DE30e57443BfF2A8307A4256c8797A3497"
# USDC / USDT 自己的美元价格：Chainlink 报价，偏离 0.25% 以上就会更新，最晚 24 小时更新一次
STABLE_FEEDS = {"usdc": ("USDC", "0x8fFfFfd4AfB6115b954Bd326cbe7B4BA576818f6"),
                "usdt": ("USDT", "0x3E7d1eAB13ad0104d2750B8863b489D65364e32D")}
EXTRA_NAMES = {"usde": "USDe", "usdc": "USDC", "usdt": "USDT", "stable": "USDC/USDT 报价",
               "voo": "标普 500 行情", "qqq": "QQQ 行情", "btc": "比特币行情", "morpho_api": "Morpho 接口",
               "canary": "量子金丝雀", "canary_eth": "以太坊金丝雀", "nist": "NIST 监视",
               "usdcadmin": "USDC 合约", "usdcmint": "USDC 铸币监视", "whale": "Aave 大户监视",
               "term": "Morpho 定期借贷监视", "sky": "Sky sUSDS",
               "skywhale": "sUSDS 大户监视"}
COMP_GOV = "0x309a862bbC1A00e45506cB8A802D1ff10004c8C0"     # Compound 链上治理（Governor），改池子参数都要经过它

RPCS = [   # 2026-12-03 实测可用；原来的 llamarpc、cloudflare-eth、ankr（要密钥）都已读不到
    "https://ethereum-rpc.publicnode.com",
    "https://eth.drpc.org",
    "https://1rpc.io/eth",
    "https://eth-mainnet.public.blastapi.io",
]
MORPHO_API = "https://api.morpho.org/graphql"
PAGE = "https://maozedong719-cell.github.io/invest-check/#usdc"

# ---------- 阈值 ----------
LIQ_WARN, LIQ_CRIT = 0.05, 0.02          # 可取现金 / 总存款
CASH_FLOOR = {"steak": 1e7}              # 平时可取现金低于这个金额就提醒核对（比上面的 5% 更早）
CASH_CLEAR = 1.2                         # 回到复查线的 1.2 倍以上才算恢复，免得贴着线反复推送
OUT_1H_WARN, OUT_1H_CRIT = 0.08, 0.15    # 1 小时内存款从高点流出比例
OUT_24H_WARN = 0.20                      # 24 小时内存款从高点流出比例
SHARE_DROP = 0.0005                      # Morpho 份额价格下跌 0.05% 以上 = 坏账落地
SAFE_COLLATERAL = {"cbBTC", "WBTC", "wstETH", "weETH", "WETH"}
UNSAFE_MIN_USD = 50_000                  # 白名单外抵押品市场分到这么多钱才报警
USDE_WARN, USDE_CRIT = 0.99, 0.97       # Curve 上卖 10 万 USDe 换到的 USDC 单价
PEG_WARN, PEG_CRIT = 0.995, 0.99         # USDC / USDT 的美元价格
FEED_STALE = 27 * 3600                   # Chainlink 报价超过 27 小时没更新就当读取失败
USDE_COLL_GROW = 0.15                    # Aave 的 USDe 系抵押品 24 小时增长 15% 以上
USDE_COLL_STEP = 2.5e8                   # 抵押品规模每跨过一个 2.5 亿台阶（从 15 亿起）提醒一次
USDE_COLL_FLOOR = 1.5e9
# Morpho 金库原有的借贷渠道（适配器），只借给 Blue 活期市场；多出来的就是新渠道。
# Gauntlet 2026-12-16 提交接入 Midnight 定期借贷（0x122bf5fc26e13a90df5182e1c3e29fd24cc656d0），最早 12-23 生效
MORPHO_ADAPTERS = {"steak": {"0x2b9681015a1fa2225d1fc8ae40538d3d64c58290"},
                   "gaunt": {"0xdf62f57ea333a842db200d4892c90f98204fa22f"}}
# Sky 的 sUSDS：USDS 能不能 1:1 换回 USDC，全靠兑换池（LitePSM）里的 USDC
SUSDS = "0xa3931d71877C0E7a3148CB7Eb4463524FEc27fbD"
USDS = "0xdC035D45d973E3EC169d2276DDab16f1e407384F"
DAI = "0x6B175474E89094C44Da98b954EedeAC495271d0F"
SKY_PSM = "0xf6e72Db5454dd049d0788e411b06CfAF16853042"
SKY_POCKET = "0x37305B1cD40574E4C5Ce33f8e8306Be057fD7341"    # 存放兑换用 USDC 的地址
SKY_VAT = "0x35D1b3F3D7966A1DFe207aa4514C12a259A0492B"
SKY_VOW = "0xA950524441892A31ebddF91d3cEEFa04Bf454466"       # 盈余账户；坏账会记到这里
USDS_FEED = "0xfF30586cD0F29eD462364C7e81375FC0C71219b1"     # Chainlink USDS / USD
USDS_CRIT = 0.995                        # 跌破就按"本金风险"处理
PSM_WARN, PSM_CRIT = 0.25, 0.20          # 兑换池 USDC / (USDS + DAI 流通量)，2026-12-16 是 40%
PSM_OUT_1H = 0.25                        # 兑换池 1 小时内流出 25% 以上
VOW_DROP = 3e7                           # 盈余账户 24 小时内减少 3,000 万以上，可能是坏账
SSR_GAP, SSR_GAP_HOURS = 0.005, 24       # sUSDS 利率比 Aave 低 0.5 个百分点以上、持续 24 小时才提醒
TERM_MIN = 0.001                         # 新渠道里的钱占金库 0.1% 以上才算开始放款
TERM_STEP = 0.10                         # 之后占比每多 10 个百分点提醒一次
TERM_LONG = 60 * 86400                   # 离到期 60 天以上算长期
TERM_REVIEW, TERM_REARM = 0.25, 0.20     # 定期占比到 25% 就拿利率和 Aave 比一次；回落到 20% 以下后重新计
TERM_EDGE = 0.005                        # 比 Aave 高不到 0.5 个百分点 = 没有明显优势
TERM_FAIL_LIMIT = 36                     # 连续 6 小时读不到才提醒
WHALE_STEP = 1e8                         # 大户存款比上次记录的高点少 1 亿以上才提醒（平时的小额进出不报）
WHALE_FAIL_LIMIT = 36                    # 大户存款连续 6 小时读不到才提醒
FAIL_LIMIT = 3                           # 连续读取失败几次才报警
# 用户 2026-12-03 定的原则：只是挤兑就不动（利率会把钱拉回来，通常几小时恢复，等的时候利息更高）；
# 挤兑再加上"本金有风险"的信号（坏账、非主流抵押品、稳定币脱锚、被黑）才马上取。推送标题和结论按这两类写。
SQUEEZE_WARN = ("按你的原则：这只是挤兑，不用动。利率会把钱拉回来，通常几小时恢复，这段时间利息反而更高。"
                "只有同时收到「本金风险」推送（坏账、非主流抵押品、稳定币脱锚），或者看到被黑的消息，才要取。")
SQUEEZE_CRIT = ("流出很猛，大概率仍只是挤兑，但先花 1 分钟确认：有没有被黑、坏账、抵押品崩盘的消息，"
                "有没有同时收到「本金风险」推送。都没有就不用动，利率会把钱拉回来。")
PRINCIPAL = "按你的原则：这类是本金可能受损，先取先走，不要等它自己恢复。"
REMIND = {"warn": 6 * 3600, "crit": 2 * 3600}  # 异常持续时多久再提醒一次
LEVEL_RANK = {"warn": 1, "crit": 2}
HEARTBEAT_HOUR_HK = 9                    # 每天香港时间 9 点后发一条"运行正常"
# 利用率拐点（Aave / Compound 的 USDC 拐点都是 90%，每次从链上读，治理改了也能跟上）
KINK_CLEAR = 0.005                       # 越过拐点后，要回落到拐点以下 0.5 个百分点才算恢复（免得贴着拐点晃时反复推送）
RATE_JUMP_X, RATE_JUMP_PP = 1.5, 0.015   # 存款利率比 1 小时内最低点高 50% 以上、且至少多 1.5 个百分点
RATE_JUMP_COOLDOWN = 6 * 3600            # 同一个池子的利率突变 6 小时内只推一次

# ---------- 买入档位 ----------
# 和检查页（index.html）里的默认规则保持一致；在手机上改了档位，这里也要同步改。
# dd = 从前高的回撤（%），pct = 这一档投入弹药的比例（%），fear_n = 前几档需要恐慌确认
BUY_TIERS = {
    "voo": {"name": "标普 500 / VOO", "unit": "标普 500", "peak": 7818.93, "peak_date": "2026-10-06",
            "voo_peak": 716.20, "dd": [15, 20, 25, 30, 40], "pct": [20, 20, 20, 20, 20], "fear_n": 1},
    "qqq": {"name": "QQQ", "unit": "QQQ", "peak": 759.66, "peak_date": "2026-10-06",
            "dd": [30, 35, 40, 45, 55], "pct": [20, 20, 20, 20, 20], "fear_n": 1},
    "btc": {"name": "比特币", "unit": "BTC", "peak": 126198, "peak_date": "2025-10-06",
            "dd": [65, 70, 75, 80, 85], "pct": [20, 20, 20, 20, 20], "fear_n": 2},   # 2026-12-03 从 60% 起改成 65% 起
}
US_FEAR_VIX, US_FEAR_FG = 30, 25         # 美股恐慌确认：VIX ≥ 30 或 CNN 恐惧贪婪 ≤ 25
BTC_FEAR_MAX = 20                        # 比特币前两档：加密恐惧贪婪 ≤ 20
# 比特币买入的"根基开关"（2026-12-04 用户确认按节点分批恢复），和检查页 index.html 的 GATE 保持一致。
# frac = 每档按原计划的几成买：0 = 暂停；1/3、2/3、1 = 分批恢复。节点发生时手动改这里并提交。
# 节点：官方或论文说清受影响的算法、比特币签名不在其中 → 1；2027-01 底抗量子草案按时出、选哈希签名、
#       开发者/矿池/交易所公开支持、没分裂 → 1/3；激活高度锁定 → 2/3；
#       新地址类型上线、自己的 BTC 迁移完、公钥已暴露老币的处理方案已定（冻结/分阶段/限速）且没严重分叉 → 1（2026-12-05 加）；
#       链上红灯 → 0；到 2027-01 底既没澄清也没草案 → 重新评估，不自动恢复。
BTC_GATE = {"frac": 0, "since": "2026-12-04",
            "why": "椭圆曲线（secp256k1）有没有受影响还没说清楚",
            "next": "官方或论文说清受影响的算法、里面没有比特币签名 → 恢复原档位；"
                    "或 2027 年 1 月底抗量子草案按时出来、选哈希签名、没有分裂 → 每档先买原计划的 1/3"}


def gate_txt(f):
    return "暂停" if f <= 0 else "原计划" if f >= 1 else f"原计划的 {round(f * 3)}/3"
APPROACH_PP = 5                          # 离下一档还差 5 个百分点时先提醒（准备资金）
REARM_PP = 5                             # 回撤收窄到档位以下 5 个百分点后，再跌到会重新提醒
MARKET_FAIL_LIMIT = 36                   # 行情连续 6 小时读不到才提醒（买入提醒不急）
CNN_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CNN_HEADERS = {"user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
               "origin": "https://edition.cnn.com", "referer": "https://edition.cnn.com/",
               "accept": "application/json, text/plain, */*"}

# ---------- 量子金丝雀：有人能从公钥算出私钥时，最先会动的币和地址 ----------
BTC_APIS = ["https://mempool.space/api", "https://blockstream.info/api"]
# 2015 年"比特币谜题"：创建者 2019 年故意公开了这些地址的公钥，私钥位数 = 编号（比特币正常是 256 位），只差算力。
# #135 在 2026-07-28 被暴力破解取走 13.5 BTC；#140 只难约 6 倍，被取走算黄灯；#145 起靠公开算力算不出来，被取走算红灯。
CANARY_PUZZLES = {
    140: ("1QKBaU6WAeycb3DbKbLBkX7vJiaS8r42Xo", "warn"),
    145: ("19GpszRNUej5yYqxXoLnbZWKew3KdVLkXg", "crit"),
    150: ("1MUJSJYtGPVGkBCTqGspnxyHahpt5Te8jy", "crit"),
    155: ("1AoeP37TmHdFh8uN72fu9AqgtLrUwcv2wJ", "crit"),
    160: ("1NBC8uXJy1GiJ6drkiZa1WuKn51ps7EPTv", "crit"),
}
# 以太坊上用"Nick 方法"部署系统合约的地址：先随手挑一个签名，再从签名反推出发送地址，所以全世界没有人有这些地址的私钥。
# 2026-12-03 核实：每个都只发过部署那 1 笔交易（nonce = 1）。它们再发出任何交易，就等于有人从公钥算出了 256 位私钥。
CANARY_NICK = {
    "EIP-1820": "0xa990077c3205cbdf861e17fa532eeb069ce9ff96",
    "确定性部署代理": "0x3fab184622dc19b6109349b94811493bf2a45362",
    "ERC-2470": "0xbb6e024b9cffacb947a71991e386681b1cd1477d",
    "EIP-4788": "0x0b799c86a49deeb90402691f1041aa3af2d3c875",
    "EIP-2935": "0x3462413af4609098e1e27a490f554f260213d685",
    "EIP-7002": "0x8646861a7cf453ddd086874d622b0696de5b9674",
    "EIP-7251": "0x13d1913d623e6a9d8811736359e50fd31fe54fca",
}
CANARY_NICK_NONCE = 1
CANARY_GONE_BTC = 1.0          # 余额掉到 1 BTC 以下 = 已被取走（地址偶尔会收到零钱）
# 2009–2010 年区块的挖矿奖励（P2PK，公钥一直公开在链上），2026-12-03 核实全部没动过；第 20 块以内基本是中本聪的
CANARY_OLD = [
    (1, "0e3e2357e806b6cdb1f70b54c3a3a17b6714ee1f0e68bebb44a74b1efd512098"),
    (2, "9b0fc92260312ce44e74ef369f5c66bbb85848f2eddd5a7a1cde251e54ccfdd5"),
    (3, "999e1c837c76a1b7fbb7e57baf87b309960f5ffefbf2a9b95dd890602272f644"),
    (4, "df2b060fa2e5e9c8ed5eaf6a45c13753ec8c63282b2688322eba40cd98ea067a"),
    (5, "63522845d294ee9b0188ae5cac91bf389a0c3723f084ca1025e7d9cdfe481ce1"),
    (6, "20251a76e64e920e58291a30d4b212939aae976baca40e70818ceaa596fb9d37"),
    (7, "8aa673bc752f2851fd645d6a0a92917e967083007d9c1684f9423b100540673f"),
    (8, "a6f7f1c0dad0f2eb6b13c4f33de664b1b0e9f22efad5994a6d5b6086d85e85e3"),
    (10, "d3ad39fa52a89997ac7381c95eeffeaf40b66af7a57e9eba144be0a175a12b11"),
    (11, "f8325d8f7fa5d658ea143629288d0530d2710dc9193ddc067439de803c37066e"),
    (12, "3b96bb7e197ef276b85131afd4a09c059cc368133a26ca04ebffb0ab4f75c8b8"),
    (13, "9962d5c704ec27243364cbe9d384808feeac1c15c35ac790dffd1e929829b271"),
    (14, "e1afd89295b68bc5247fe0ca2885dd4b8818d7ce430faa615067d7bab8640156"),
    (15, "50748b7a193a0b23f1e9494b51131d2f954cc6cf4792bacc69d207d16002080d"),
    (16, "e79fc1dad370e628614702f048edc8e98829cf8ea8f6615db19f992b1be92e44"),
    (17, "a3e0b7558e67f5cadd4a3166912cbf6f930044124358ef3a9afd885ac391625d"),
    (18, "f925f26deb2dc4696be8782ab7ad9493d04721b28ee69a09d7dfca51b863ca23"),
    (19, "9b9e461221e5284f3bfe5656efdc8c7cc633b2f1beef54a86316bf2ae3a3e230"),
    (20, "ee1afca2d1130676503a6db5d6a77075b2bf71382cfdf99231f89717b5257b5b"),
    (100, "2d05f0c9c3e1c226e63b5fac240137687544cf631cd616fd34fd188fc9020866"),
    (500, "04857418393e77f8060291bc2faaac30facefbfcd50f1f64df4e2dc2b5f57ecf"),
    (1000, "fe28050b93faea61fa88c4c630f0e1f0a1c24d0082dd0e10d369e13212128f33"),
    (2000, "10f072e631081ad6bcddeabb90bc34d787fe7d7116fe0298ff26c50c5e21bfea"),
    (3000, "1ab497c1cd367e115bf7a7c22c7f7ac870841d6c44a90214af12aed2258df97f"),
    (5000, "b0e585927e1737d07bd8157a2ba9f7615ef8ecd2af6d03523e51b4d23e134b6a"),
    (10000, "9c397f783042029888ec02f0a461cfa2cc8e3c7897f476e338720a2a86731c60"),
    (15000, "e8a78e321bdec35d7eab84706eb0fb07f55f89e424a9bf4e6723f2fae8ef7431"),
    (20000, "01f8255cad4f0060170f5cca22a5e0ca99fa62b3d26b89a34ac3100d876d14a4"),
    (30000, "37be054a52112c5f8d2c06d965813a63cc8bd1598133836aec883914c5cf14a7"),
    (40000, "5337f888d7ad3760933c5766186188bdcf6c6dec0270a352f23451afda835ecd"),
    (45000, "456c8415a423176b0c3f537b80cc88f655b3000a35aaf4d3e0dad5e6d0ab0928"),
    (54000, "683baee6f74b0e7d936e50901bf416d14b3dfc40985f2375f5e06546ebca3ca8"),
]
CANARY_SATOSHI_MAX = 20        # 第 20 块以内的老币一动就算红灯
CANARY_OLD_PER_RUN = 8         # 每轮轮流查 8 个老币（32 个 40 分钟查一遍），少占公共接口
CANARY_OLD_MANY = 3            # 抽查的老币累计有 3 个被转走就算红灯
CANARY_FAIL_LIMIT = 36         # 比特币接口连续 6 小时读不到才提醒
CANARY_URL = "https://maozedong719-cell.github.io/invest-check/#btc"

# ---------- NIST：新的密码淘汰时间表 ----------
# 2026-12-03 NIST 声明"即将发布更激进的淘汰时间表"。每小时看一次下面几个页面，出现新文件、新版本或新的规划说明就推送。
NIST_EVERY = 3600                # 每小时查一次，少占 NIST 的网站
NIST_FAIL_HOURS = 24             # 某个页面连续 24 次（约 1 天）读不到才提醒
NIST_NEWS_KW = re.compile(r"post-quantum|cryptograph|encryption|deprecat|8547|elliptic|ecdsa|\bpqc\b|"
                          r"quantum-(?:vulnerable|resistant|safe)", re.I)
NIST_SOURCES = {   # 名字, 网址, 要盯的链接（None = RSS，只看和密码有关的新闻）
    "pqc": ("NIST 抗量子专页", "https://www.nist.gov/pqc", r"/pqc/[^\"#?]+"),
    "news": ("NIST 新闻", "https://www.nist.gov/news-events/news/rss.xml", None),
    "ir8547": ("IR 8547（现行的淘汰时间表）", "https://csrc.nist.gov/pubs/ir/8547/final", r"/pubs/ir/8547/[^\"#?]+"),
    "sp131a": ("SP 800-131A 第 3 版（算法过渡规定）", "https://csrc.nist.gov/pubs/sp/800/131/a/r3/ipd",
               r"/pubs/sp/800/131/a/[^\"#?]+"),
}

# ---------- USDC 合约的管理权限 ----------
# 2026-12-05 加：以太坊上 453.6 亿 USDC 的升级权限在一个公钥已公开的普通账户里，椭圆曲线被攻破时它是最值钱的目标。
# 每轮读暂停状态、实现合约、升级权限和各管理角色，和下面 12/05 链上读到的基线比，换了就推送。两个节点结果一致才算数。
USDC_ROLE_SEL = {"owner": "0x8da5cb5b", "pauser": "0x9fd0506d", "masterMinter": "0x35d99f35",
                 "blacklister": "0xbd102430"}
USDC_SLOTS = {   # USDC 用的 ZeppelinOS 代理把升级权限和实现合约地址存在这两个固定位置
    "admin": "0x10d6a54a4754c8869d6886b5f5d7fbfa5b4522237ea5c60d11bc4e7a1ff9390b",
    "impl": "0x7050c9e0f4ca769c69bd3a8ef740bc37934f8e2c036e5a723fd8ee048ed3f8c3",
}
USDC_KNOWN = {   # 2026-12-05 链上读到的（公钥已公开 = 这个账户发过交易）
    "impl": "0x43506849d7c04f9138d1a2050bbf3a0c054402dd",
    "admin": "0x807a96288a1a408dbc13de2b1d087d10356395d2",         # 普通账户，发过 3 笔，公钥已公开
    "owner": "0xfcb19e6a322b27c06842a71e8c725399f049ae3a",         # 普通账户，发过 6 笔
    "masterMinter": "0xe982615d461dd5cd06575bbea87624fda4e3de17",  # 合约
    "mmOwner": "0xc1d9fe41d19dd52cb3ae5d1d3b0030b5d498c704",       # 普通账户，发过 57 笔
    "pauser": "0x4914f61d25e5c567143774b76edbf4d5109a8566",        # 普通账户，从没发过交易，公钥没公开
    "blacklister": "0x0a06be16275b95a7d2567fbdae118b36c7da78f9",   # 普通账户，发过 788 笔
}
USDC_PAUSER_NONCE = 0
USDC_ROLE_NAMES = {"impl": "合约代码", "admin": "升级权限（代理管理员）", "owner": "总管理员（owner，能换掉其他角色）",
                   "masterMinter": "铸币管理合约", "mmOwner": "铸币管理合约的管理员", "pauser": "暂停键",
                   "blacklister": "黑名单管理员"}
USDC_ADMIN_FAIL_LIMIT = 36       # 连续 6 小时读不到才提醒

# ---------- USDC 铸币权 ----------
# 2026-12-05 加：谁能凭空印出 USDC。铸币额度由铸币管理合约分配，它的管理员是公钥已公开的普通账户；
# Circle 主铸币账户本身也是公钥已公开的普通账户。椭圆曲线被攻破时，攻击者最直接的路子是给自己加铸币地址、
# 调高额度，或者冒用主铸币账户把币铸给自己再砸盘。每轮读上一轮之后的铸币和铸币权变动（两个节点一致才算数），
# 和下面 12/05 链上读到的基线比。
USDC_MINT_TOPICS = {   # 事件签名的 keccak 哈希 → 类型
    "0xab8530f87dc9b59234c4623bf917212bb2536d647574c8e7e5da92c2ede0c9f8": "mint",   # Mint(minter, to, amount)
    "0x46980fca912ef9bcdbd36877427b6b90e860769f604e89c0e67720cece530d20": "conf",   # MinterConfigured(minter, allowance)
    "0xe94479a9f7e1952cc78f2d6baab678adc1b772d936c6583def489e524cb66692": "rem",    # MinterRemoved(minter)
}
USDC_MINTERS = {   # 12/05 有铸币额度的 6 个地址：名字, 单笔铸币超过多少就报（None = 不看）, 额度调到多少以上就报（约为历史最高的 1.5 倍）
    "0x5b6122c109b78c6755486966148c1d70a50a47d7": ("Circle 主铸币账户", None, 15e9),     # 普通账户，发过 15 万笔，公钥已公开
    "0xfd78ee919681417d192449715b2594ab58f5d002": ("CCTP 跨链合约 V2", 20e6, 2.2e9),     # 每条跨链消息上限 1000 万
    "0xc4922d64a24675e16e1586e3e3aa56c06fabe907": ("CCTP 跨链合约 V1", 20e6, 8e8),
    "0x2222222d7164433c4c09b0b0d809a9b52c04c205": ("Circle Gateway 铸币合约", 50e6, 1.5e8),
    "0xa669f564133a1612dbd6f5e579863aa0a34448bd": ("Circle 罚没登记合约", 10e6, 10e6),
    "0x19a932fc5a8320939c3575302a8705147a7f27d8": ("Circle 小额铸币账户", 1e6, 1e6),     # 普通账户，额度只有 2 万多
}
USDC_MAIN_MINTER = "0x5b6122c109b78c6755486966148c1d70a50a47d7"
USDC_BURNERS = {   # 有铸币资格但额度一直是 0 的 26 个地址，Circle 用来收币和销毁；抽查过去一年，主铸币账户只把币铸给这几个地址
    "0x0057f169b9e1e57dd25cab68a23ae79c7b3f6ba5", "0x08966c2561ef3ac77ac479df4590886b4bfe869a",
    "0x119cc12cb823eb6ee1d2da2b5e5de645af8f3e90", "0x1375c5ff3785850314f5a612a7837cc295075ef1",
    "0x1971773285a553c2100c97a3a3ad04519f4e2186", "0x2322e81db282f22849c2eb0b749c688ea3611946",
    "0x24bdd8771b08c2ea6fe0e898126e65bd49021be3", "0x2b52e60c844d7946b6d910d3296940dc889cc785",
    "0x3005a4c0efe7e66f3f60ef8704983247a5c6ca61", "0x425a4093405dcc888ec7931d57574e0dfe0726c5",
    "0x46544d6a546ef97d43a6aaa783db8cefcdd6c202", "0x55fe002aeff02f77364de339a1292923a15844b8",
    "0x77777777dcc4d5a8b6e418fd04d8997ef11000ee", "0x77c923526ec8b93fb8c645cc49a623ade521377e",
    "0x7bddba3607517a3a06b75c1fad1744d571de9a2d", "0x895f07957b863f4ab6086035a6990d8366bc3266",
    "0x89661a593106ff15b24b8dd25ab8efad63cfeea7", "0x8967a7ce20043f876e42f8ad696b06bb632f0ca7",
    "0x911cb2323c6fb580e39f92a6f58d1cb019e940cd", "0x93cb3290185be000afaead63c47c40ebce86bf7e",
    "0xa1ef798a09cea66625a1b0b0ed28fb2732743609", "0xa5827f373aa4d1a8d3cfb92d29963ee97133d5c7",
    "0xe400d09e98a5806bf501e93ed8e7623b78b4646f", "0xe898a5c06c1166178495e0faf27dae8dd4c97096",
    "0xec72b99254d5a407b6caed24c1e771377e8eb70b", "0xf0f3ef1340530a3983e1c510e49319d9bfa8a74f",
}
USDC_MINT_CHUNK = 50        # 每次最多查 50 个区块（有的公共节点只允许 50）
USDC_MINT_BACKLOG = 900     # 机器人停了很久时最多往回补约 3 小时，更早的跳过
USDC_MINT_CONFIRM = 3       # 只看 3 个区块之前的，避开刚出块时节点之间不同步
USDC_MINT_BIG = 1e9         # 已知地址单笔铸 10 亿以上，发一条普通提醒
USDC_MINT_CRIT = 1e8        # 来路不明的铸币累计 1 亿以上，升级成重要警告

HK = dt.timezone(dt.timedelta(hours=8))


# ---------- 网络 ----------
def post_json(url, payload, timeout=20):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"content-type": "application/json", "user-agent": "chain-watch/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def eth_call(to, data):
    last = None
    for rpc in RPCS:
        try:
            r = post_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                "params": [{"to": to, "data": data}, "latest"]})
            if "result" in r and r["result"] not in (None, "0x"):
                return int(r["result"], 16)
            last = r.get("error")
        except Exception as e:  # 换下一个节点
            last = e
    raise RuntimeError(f"所有 RPC 都失败：{last}")


def eth_call_raw(to, data):
    last = None
    for rpc in RPCS:
        try:
            r = post_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                "params": [{"to": to, "data": data}, "latest"]})
            if r.get("result") not in (None, "0x"):
                return r["result"]
            last = r.get("error")
        except Exception as e:
            last = e
    raise RuntimeError(f"所有 RPC 都失败：{last}")


def get_json(url, headers=None, timeout=12):
    req = urllib.request.Request(url, headers=headers or {"user-agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def get_text(url, timeout=15):
    req = urllib.request.Request(url, headers={"user-agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def strip_tags(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def first_ok(*fns):
    """依次尝试几个数据来源，返回第一个读到正数的结果。"""
    last = None
    for fn in fns:
        try:
            v = float(fn())
            if v > 0:
                return v
        except Exception as e:
            last = e
    raise RuntimeError(f"所有来源都读不到：{str(last)[:120]}")


def words(hexstr):
    return [int(hexstr[2 + i * 64: 2 + (i + 1) * 64], 16) for i in range(len(hexstr[2:]) // 64)]


def pad(addr):
    return addr[2:].lower().rjust(64, "0")


def balance_of(token, holder):
    return eth_call(token, "0x70a08231" + holder[2:].lower().rjust(64, "0"))


def total_supply(token):
    return eth_call(token, "0x18160ddd")


def gql(query):
    r = post_json(MORPHO_API, {"query": query})
    if r.get("errors"):
        raise RuntimeError(r["errors"][0].get("message"))
    return r["data"]


# ---------- 读取四个池子 ----------
def read_aave():
    cash = balance_of(USDC, AAVE_ATOKEN) / 1e6
    tvl = total_supply(AAVE_ATOKEN) / 1e6
    out = {"tvl": tvl, "liq": cash, "util": 1 - cash / tvl if tvl else 0}
    try:   # 利率和拐点读不到不影响可取现金的判断
        w = words(eth_call_raw(AAVE_POOL, "0x35ea6a75" + pad(USDC)))      # getReserveData(USDC)
        out["apy"] = math.expm1(w[2] / 1e27)                               # 存款利率（年化，复利）
        out["borrow"] = math.expm1(w[4] / 1e27)
        strategy = "0x" + hex(w[11])[2:].rjust(40, "0")
        out["kink"] = words(eth_call_raw(strategy, "0x131e889c" + pad(USDC)))[0] / 1e27   # getInterestRateData → 最优利用率
    except Exception as e:
        print("Aave 利率读取失败：", str(e)[:120])
    return out


def read_comp():
    cash = balance_of(USDC, COMET) / 1e6
    tvl = total_supply(COMET) / 1e6
    out = {"tvl": tvl, "liq": min(cash, tvl)}
    try:
        util = eth_call(COMET, "0x7eb71131")                               # getUtilization()
        out["util"] = util / 1e18
        rate = eth_call(COMET, "0xd955759d" + hex(util)[2:].rjust(64, "0"))   # getSupplyRate(util)，每秒利率
        out["apy"] = math.expm1(rate * 31_536_000 / 1e18)
        out["kink"] = eth_call(COMET, "0xa5b4ff79") / 1e18                 # supplyKink()
    except Exception as e:
        print("Compound 利率读取失败：", str(e)[:120])
    return out


def read_morpho_chain(vault):
    """链上读 Morpho V2 金库：总额、份额价格、平时能取多少、强制取款最多能取多少。
    （Morpho 接口的 liquidityUsd 和链上对不上：2026-12-03 接口说 Steakhouse 能取 1,048 万，
    链上模拟取 140 万就报 insufficient liquidity。）"""
    tvl = eth_call(vault, "0x01e1d114") / 1e6                                  # totalAssets()
    share = eth_call(vault, "0x07a2d13a" + hex(10**18)[2:].rjust(64, "0")) / 1e6   # convertToAssets(1 份)
    idle = balance_of(USDC, vault) / 1e6                                       # 金库里闲置的 USDC
    adapter = "0x" + hex(eth_call(vault, "0xad468d11"))[2:].rjust(40, "0")     # liquidityAdapter()
    ld = words(eth_call_raw(vault, "0x2e029228"))                              # liquidityData()：offset, 长度, 市场参数
    liq_params = ld[2:7] if len(ld) >= 7 and ld[1] >= 160 else None
    normal = force = 0.0
    penalty = None
    if int(adapter, 16):
        penalty = eth_call(vault, "0x99e99183" + pad(adapter)) / 1e18          # forceDeallocatePenalty(adapter)
        n = eth_call(adapter, "0xace48b45")                                    # marketIdsLength()
        for i in range(n):
            mid = eth_call_raw(adapter, "0x779a9683" + hex(i)[2:].rjust(64, "0"))[2:66]   # marketIds(i)
            m = words(eth_call_raw(MORPHO_BLUE, "0x5c60e39a" + mid))           # market(id)
            sup_assets, sup_shares, bor_assets = m[0], m[1], m[2]
            if not sup_shares:
                continue
            pos_shares = words(eth_call_raw(MORPHO_BLUE, "0x93c52062" + mid + pad(adapter)))[0]   # position(id, adapter)
            take = min(pos_shares * sup_assets // sup_shares, sup_assets - bor_assets) / 1e6
            force += take
            if liq_params and words(eth_call_raw(MORPHO_BLUE, "0x2c3c9157" + mid))[:5] == liq_params:   # idToMarketParams
                normal = take
    return {"tvl": tvl, "share": share, "liq": idle + normal, "liq_force": idle + force, "penalty": penalty}


def read_sky():
    """Sky 的 sUSDS：USDS 价格、兑换池 USDC、兑换费、是否被 Circle 冻结、储蓄利率、盈余账户。"""
    w = words(eth_call_raw(USDS_FEED, "0xfeaf968c"))                               # latestRoundData()
    if time.time() - w[3] > FEED_STALE:
        raise RuntimeError("USDS 报价超过 27 小时没有更新")
    supply = (total_supply(USDS) + total_supply(DAI)) / 1e18
    vow = (eth_call(SKY_VAT, "0x6c25b346" + pad(SKY_VOW)) - eth_call(SKY_VAT, "0xf059212a" + pad(SKY_VOW))) / 1e45   # dai - sin
    tout = eth_call(SKY_PSM, "0xfae036d5")                                         # USDS/DAI 换 USDC 的费率
    return {"price": w[1] / 1e8, "supply": supply, "psm": balance_of(USDC, SKY_POCKET) / 1e6,
            "halted": tout == 2**256 - 1, "fee": 0 if tout == 2**256 - 1 else tout / 1e18,
            "frozen": eth_call(USDC, "0xfe575a87" + pad(SKY_POCKET)) != 0,         # isBlacklisted()
            "ssr": (eth_call(SUSDS, "0x03607ceb") / 1e27) ** 31536000 - 1, "vow": vow}


def read_sky_whales():
    """两个大户在 sUSDS 里的存款（折成 USDS）和 sUSDS 总存款。"""
    bal = {}
    for k, a in AAVE_WHALES.items():
        sh = balance_of(SUSDS, a)
        bal[k] = eth_call(SUSDS, "0x07a2d13a" + hex(sh)[2:].rjust(64, "0")) / 1e18   # convertToAssets()
    return {"bal": bal, "total": eth_call(SUSDS, "0x01e1d114") / 1e18}               # totalAssets()


def read_morpho_terms():
    """读 Morpho 金库的借贷渠道：{金库: {tvl, new: {新渠道地址: {assets, long}}}}。long 是离到期 60 天以上的金额，
    不是 Midnight 定期渠道（没有期限）或读不到时为 None。"""
    out = {}
    for key, (_, vault) in MORPHO_VAULTS.items():
        new = {}
        for i in range(eth_call(vault, "0x5aa22bc8")):                             # adaptersLength()
            a = "0x" + eth_call_raw(vault, "0x4ef501ac" + hex(i)[2:].rjust(64, "0"))[-40:].lower()   # adapters(i)
            if a in MORPHO_ADAPTERS[key]:
                continue
            assets, long = eth_call(a, "0x56c07573") / 1e6, None                   # realAssets()
            try:
                days = words(eth_call_raw(a, "0x4a41d89d"))[2:]                    # durations()：offset, 长度, 各档期限
                alloc = words(eth_call_raw(a, "0x02044c76" + hex(len(days))[2:].rjust(64, "0")))[2:]   # durationAllocations(n)
                long = next((v / 1e6 for d, v in zip(days, alloc) if d >= TERM_LONG), None)
            except Exception:
                pass
            new[a] = {"assets": assets, "long": long}
        out[key] = {"tvl": eth_call(vault, "0x01e1d114") / 1e6, "new": new}        # totalAssets()
    return out


def read_morpho_api():
    """Morpho 接口只用来读利率、排队中的配置变更和非主流抵押品（接口 2027-01-25 下线）。"""
    parts = []
    for key, (_, addr) in MORPHO_VAULTS.items():
        parts.append(
            f'{key}: vaultV2ByAddress(address:"{addr}", chainId:1){{ netApy '
            f'adapters{{ items{{ address }} }} pendingConfigs{{ items{{ functionName validAt txHash }} }} }}'
        )
    data = gql("{ " + " ".join(parts) + " }")
    out, adapter_owner = {}, {}
    for key in MORPHO_VAULTS:
        v = data[key]
        out[key] = {
            "apy": v.get("netApy"),
            "pending": [p for p in v["pendingConfigs"]["items"]],
            "unsafe": [],
        }
        for a in v["adapters"]["items"]:
            adapter_owner[a["address"].lower()] = key
    if adapter_owner:
        addrs = ",".join(f'"{a}"' for a in adapter_owner)
        pos = gql(
            f"{{ marketPositions(first:200, where:{{userAddress_in:[{addrs}], chainId_in:[1]}}){{ items{{ "
            f"user{{address}} market{{ marketId collateralAsset{{symbol}} }} state{{ supplyAssetsUsd }} }} }} }}"
        )["marketPositions"]["items"]
        for p in pos:
            usd = p["state"]["supplyAssetsUsd"] or 0
            coll = (p["market"]["collateralAsset"] or {}).get("symbol")
            if coll and coll not in SAFE_COLLATERAL and usd >= UNSAFE_MIN_USD:
                key = adapter_owner.get(p["user"]["address"].lower())
                if key:
                    out[key]["unsafe"].append((coll, usd))
    return out


def read_usde():
    sell = 100_000 * 10**18
    out = eth_call(USDE_CURVE, "0x5e0d443f" + "0" * 64 + "1".rjust(64, "0") + hex(sell)[2:].rjust(64, "0"))
    price = out / 1e6 / 100_000
    # sUSDe 按金库汇率折成 USDe（convertToAssets(1e18)），再按 1 美元计
    rate = eth_call(SUSDE, "0x07a2d13a" + hex(10**18)[2:].rjust(64, "0")) / 1e18
    coll = total_supply(A_USDE) / 1e18 + total_supply(A_SUSDE) / 1e18 * rate
    return {"price": price, "coll": coll}


def read_stables():
    out = {}
    for key, (_, feed) in STABLE_FEEDS.items():
        r = eth_call_raw(feed, "0xfeaf968c")   # latestRoundData()
        words = [int(r[2 + i * 64: 2 + (i + 1) * 64], 16) for i in range(5)]
        if time.time() - words[3] > FEED_STALE:
            raise RuntimeError(f"{key} 报价超过 27 小时没有更新")
        out[key] = words[1] / 1e8
    return out


def read_gov():
    return {"count": eth_call(COMP_GOV, "0xda35c664")}   # proposalCount()


def yahoo_price(symbol):
    return first_ok(*(lambda h=h: get_json(f"https://{h}.finance.yahoo.com/v8/finance/chart/{symbol}"
                                           "?range=1d&interval=1d")["chart"]["result"][0]["meta"]["regularMarketPrice"]
                      for h in ("query2", "query1")))


def read_market():
    """读买入档位要用的行情：返回 ({资产: {price, fear, fear_txt}}, {资产: 错误信息})。"""
    res, errs = {}, {}
    cnn = {}
    try:   # 标普 500、VIX、CNN 恐惧贪婪：和检查页同一个来源
        j = get_json(CNN_URL, CNN_HEADERS)
        cnn = {"spx": j["market_momentum_sp500"]["data"][-1]["y"],
               "vix": j["market_volatility_vix"]["data"][-1]["y"],
               "fg": j["fear_and_greed"]["score"]}
    except Exception as e:
        print("CNN 恐惧贪婪读取失败，改用雅虎：", str(e)[:80])
    try:
        vix = first_ok(lambda: cnn["vix"], lambda: yahoo_price("%5EVIX"))
    except Exception:
        vix = None
    fg = cnn.get("fg")
    us_fear = (vix is not None and vix >= US_FEAR_VIX) or (fg is not None and fg <= US_FEAR_FG)
    us_txt = "VIX " + (f"{vix:.1f}" if vix is not None else "未取到") + \
             "，CNN 恐惧贪婪 " + (f"{fg:.0f}" if fg is not None else "未取到")
    sources = {
        "voo": lambda: first_ok(lambda: cnn["spx"], lambda: yahoo_price("%5EGSPC")),
        # 雅虎读不到时用 CoinGecko 上的代币化 QQQ（和真实 QQQ 一般差 1% 以内）
        "qqq": lambda: first_ok(lambda: yahoo_price("QQQ"),
                                lambda: get_json("https://api.coingecko.com/api/v3/simple/price"
                                                 "?ids=invesco-qqq-etf-ondo-tokenized-etf&vs_currencies=usd")
                                ["invesco-qqq-etf-ondo-tokenized-etf"]["usd"]),
    }
    for key, fn in sources.items():
        try:
            res[key] = {"price": fn(), "fear": us_fear, "fear_txt": us_txt}
        except Exception as e:
            errs[key] = str(e)
    try:
        btc = first_ok(lambda: get_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd")["bitcoin"]["usd"],
                       lambda: get_json("https://api.coinbase.com/v2/prices/BTC-USD/spot")["data"]["amount"])
        try:
            crypto_fg = int(get_json("https://api.alternative.me/fng/?limit=1")["data"][0]["value"])
        except Exception:
            crypto_fg = None
        res["btc"] = {"price": btc, "fear": crypto_fg is not None and crypto_fg <= BTC_FEAR_MAX,
                      "fear_txt": "加密恐惧贪婪 " + (str(crypto_fg) if crypto_fg is not None else "未取到")}
    except Exception as e:
        errs["btc"] = str(e)
    return res, errs


def btc_api(path):
    last = None
    for base in BTC_APIS:
        try:
            return get_json(base + path, timeout=15)
        except Exception as e:
            last = e
    raise RuntimeError(f"比特币接口都读不到：{str(last)[:120]}")


def eth_nonces(addrs):
    """一次批量读出各地址已确认和含待确认交易的 nonce。问两个节点取较小值，防止单个节点出错误报。"""
    calls = []
    for i, a in enumerate(addrs):
        calls += [{"jsonrpc": "2.0", "id": 2 * i, "method": "eth_getTransactionCount", "params": [a, "latest"]},
                  {"jsonrpc": "2.0", "id": 2 * i + 1, "method": "eth_getTransactionCount", "params": [a, "pending"]}]
    answers, last = [], None
    for rpc in RPCS:
        try:
            r = {x["id"]: int(x["result"], 16) for x in post_json(rpc, calls)}
            if len(r) == len(calls) and min(r.values()) >= CANARY_NICK_NONCE:
                answers.append(r)
                if len(answers) == 2:
                    break
            else:
                last = "返回不完整"
        except Exception as e:
            last = e
    if not answers:
        raise RuntimeError(f"以太坊节点都读不到：{str(last)[:120]}")
    return [(min(a[2 * i] for a in answers), min(a[2 * i + 1] for a in answers)) for i in range(len(addrs))]


def read_canary(now):
    """量子金丝雀：谜题地址余额（含内存池里待确认的转出），老币每轮轮流查一部分，以太坊无主地址的 nonce。"""
    out = {"puzzle": {}, "old": {}}
    try:
        ns = eth_nonces(list(CANARY_NICK.values()))
        out["nick"] = {name: {"nonce": n, "pending": p} for name, (n, p) in zip(CANARY_NICK, ns)}
    except Exception as e:
        out["nick"], out["nick_err"] = None, str(e)[:200]
    for n, (addr, _) in CANARY_PUZZLES.items():
        d = btc_api(f"/address/{addr}")
        cs, ms = d["chain_stats"], d["mempool_stats"]
        out["puzzle"][n] = {"bal": (cs["funded_txo_sum"] - cs["spent_txo_sum"]) / 1e8,
                            "pending": ms["spent_txo_count"] > 0}
    k = len(CANARY_OLD)
    start = (now // 600 * CANARY_OLD_PER_RUN) % k
    for j in range(CANARY_OLD_PER_RUN):
        h, txid = CANARY_OLD[(start + j) % k]
        o = btc_api(f"/tx/{txid}/outspend/0")
        out["old"][h] = ("spent" if o.get("status", {}).get("confirmed") else "pending") if o.get("spent") else "unspent"
    return out


def read_nist():
    """NIST 几个页面上要盯的条目。返回 ({来源: {条目 id: 说明}}, {来源: 错误})。"""
    out, errs = {}, {}
    for key, (name, url, pat) in NIST_SOURCES.items():
        try:
            h = get_text(url)
            items = {}
            if pat is None:   # RSS：只看和密码有关的新闻
                if "<rss" not in h:
                    raise RuntimeError("读到的不是 RSS")
                for it in re.findall(r"<item>(.*?)</item>", h, re.S):
                    t = re.search(r"<title>(.*?)</title>", it, re.S)
                    l = re.search(r"<link>(.*?)</link>", it, re.S)
                    if t and l and NIST_NEWS_KW.search(t.group(1)):
                        items[l.group(1).strip()] = strip_tags(t.group(1))
            else:
                host = "https://" + url.split("/")[2]
                for u, t in re.findall(r'<a[^>]+href="(?:https://(?:www|csrc)\.nist\.gov)?(' + pat + r')"[^>]*>(.*?)</a>',
                                       h, re.S):
                    items.setdefault(host + u, strip_tags(t) or u)
                text = strip_tags(h)
                for d in re.findall(r"Planning Note \(\s*([\d/]+)\s*\)", text):
                    items["note:" + d] = f"新的规划说明（{d}）"
                if "superseded by" in text.lower():
                    items["superseded"] = "这份文件已被新版本取代"
                if not items:   # 页面改版或被拦截：当作读取失败，免得之后把旧内容当新的推送
                    raise RuntimeError("页面上没找到要盯的内容")
            out[key] = items
        except Exception as e:
            errs[key] = str(e)[:120]
    return out, errs


def batch_agree(calls):
    """同一批请求问两个节点，两边结果完全一致才算数，防止单个节点出错造成误报。"""
    got, last = [], None
    for rpc in RPCS:
        try:
            m = {x["id"]: x.get("result") for x in post_json(rpc, calls)}
            if len(m) == len(calls) and all(v not in (None, "0x") for v in m.values()):
                got.append([m[c["id"]] for c in calls])
                if len(got) == 2:
                    break
            else:
                last = "返回不完整"
        except Exception as e:
            last = e
    if len(got) < 2:
        raise RuntimeError(f"凑不齐两个节点：{str(last)[:120]}")
    if got[0] != got[1]:
        raise RuntimeError("两个节点的结果不一致（可能刚好在出块），下一轮再看")
    return got[0]


def read_usdc_admin():
    """USDC 合约：暂停状态、实现合约、升级权限、各管理角色、暂停键发过几笔交易。"""
    def rq(i, method, params):
        return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
    calls = [rq(0, "eth_call", [{"to": USDC, "data": "0x5c975abb"}, "latest"])]   # paused()
    calls += [rq(len(calls) + i, "eth_call", [{"to": USDC, "data": sel}, "latest"])
              for i, sel in enumerate(USDC_ROLE_SEL.values())]
    calls += [rq(len(calls) + i, "eth_getStorageAt", [USDC, slot, "latest"]) for i, slot in enumerate(USDC_SLOTS.values())]
    r = batch_agree(calls)
    out = {"paused": int(r[0], 16) != 0}
    for k, v in zip(list(USDC_ROLE_SEL) + list(USDC_SLOTS), r[1:]):
        out[k] = "0x" + v[-40:].lower()
    r2 = batch_agree([rq(0, "eth_call", [{"to": out["masterMinter"], "data": "0x8da5cb5b"}, "latest"]),   # owner()
                      rq(1, "eth_getTransactionCount", [out["pauser"], "latest"])])
    out["mmOwner"] = "0x" + r2[0][-40:].lower()
    out["pauser_nonce"] = int(r2[1], 16)
    return out


def addr_kind(a):
    """新地址是什么：合约，还是普通账户（发没发过交易 = 公钥公没公开）。"""
    try:
        for rpc in RPCS:
            try:
                r = {x["id"]: x["result"] for x in post_json(rpc, [
                    {"jsonrpc": "2.0", "id": 0, "method": "eth_getCode", "params": [a, "latest"]},
                    {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionCount", "params": [a, "latest"]}])}
                break
            except Exception:
                continue
        else:
            raise RuntimeError
        if r[0] not in (None, "0x"):
            return "合约（可能是多签或要求抗量子签名的合约）"
        n = int(r[1], 16)
        return f"普通账户，发过 {n} 笔交易，公钥已公开" if n else "普通账户，从没发过交易，公钥没公开"
    except Exception:
        return "类型没读到"


def usdc_logs(rpc, frm, to):
    """一个节点上 frm～to 区块里 USDC 的铸币和铸币权事件，整理成可以直接比较的元组。"""
    out = []
    for a in range(frm, to + 1, USDC_MINT_CHUNK):
        q = {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [{
            "address": USDC, "fromBlock": hex(a), "toBlock": hex(min(a + USDC_MINT_CHUNK - 1, to)),
            "topics": [list(USDC_MINT_TOPICS)]}]}
        for attempt in (0, 1):   # 公共节点偶尔抽风，同一段重试一次
            try:
                r = post_json(rpc, q)
                if isinstance(r.get("result"), list):
                    break
                err = str(r.get("error"))[:80]
            except Exception as e:
                err = str(e)[:80]
            if attempt:
                raise RuntimeError(err)
            time.sleep(1)
        out += [(int(x["blockNumber"], 16), int(x["logIndex"], 16), x["transactionHash"].lower(),
                 [t.lower() for t in x["topics"]], x["data"].lower()) for x in r["result"]]
    return sorted(out)


def read_usdc_mint(last):
    """上一轮之后新出的区块里，USDC 的铸币、铸币权配置和撤销。两个节点结果一致才算数。"""
    to, got, err = None, [], None
    for rpc in RPCS:
        try:
            if to is None:
                head = int(post_json(rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber",
                                           "params": []})["result"], 16)
                to = head - USDC_MINT_CONFIRM
                frm = max(last + 1, to - USDC_MINT_BACKLOG) if last else to - 49
                if frm > to:   # 没有新区块
                    return {"frm": frm, "to": last, "skipped": 0, "logs": []}
            got.append(usdc_logs(rpc, frm, to))
            if len(got) == 2:
                break
        except Exception as e:
            err = e
    if len(got) < 2:
        raise RuntimeError(f"凑不齐两个节点：{str(err)[:120]}")
    if got[0] != got[1]:
        raise RuntimeError("两个节点的铸币记录不一致，下一轮再看")
    return {"frm": frm, "to": to, "skipped": frm - last - 1 if last else 0, "logs": got[0]}


def read_all():
    """返回 {pool: data} 和 {pool: 错误信息}。"""
    res, errs = {}, {}
    try:
        res["stable"] = read_stables()
    except Exception as e:
        errs["stable"] = str(e)
    try:
        res["gov"] = read_gov()
    except Exception as e:  # 治理提案只是提醒，读不到就下次再看
        errs["gov"] = str(e)
    for key, fn in (("aave", read_aave), ("comp", read_comp), ("usde", read_usde)):
        try:
            res[key] = fn()
        except Exception as e:
            errs[key] = str(e)
    for key, (_, addr) in MORPHO_VAULTS.items():
        try:
            res[key] = read_morpho_chain(addr)
        except Exception as e:
            errs[key] = str(e)
    try:
        res["whale"] = {k: balance_of(AAVE_ATOKEN, a) / 1e6 for k, a in AAVE_WHALES.items()}
    except Exception as e:
        errs["whale"] = str(e)
    try:
        res["term"] = read_morpho_terms()
    except Exception as e:
        errs["term"] = str(e)
    try:
        res["sky"] = read_sky()
    except Exception as e:
        errs["sky"] = str(e)
    try:
        res["skywhale"] = read_sky_whales()
    except Exception as e:
        errs["skywhale"] = str(e)
    try:   # 接口读不到不影响链上的可取现金和坏账判断
        for key, extra in read_morpho_api().items():
            if key in res:
                res[key].update(extra)
    except Exception as e:
        errs["morpho_api"] = str(e)
    return res, errs


# ---------- 判断 ----------
def fmt_usd(x):
    if x >= 1e8:
        return f"{x / 1e8:.2f} 亿美元"
    if x >= 1e4:
        return f"{x / 1e4:,.0f} 万美元"
    return f"{x:,.0f} 美元"


def peak_since(hist, now, seconds):
    vals = [v for t, v in hist if t >= now - seconds]
    return max(vals) if vals else None


def evaluate(res, errs, state, now):
    """返回 (持续性异常 {id: (level, title, body)}, 一次性事件 [(level, title, body)])。"""
    active, events = {}, []
    hist = state.setdefault("hist", {})
    shares = state.setdefault("share", {})
    fails = state.setdefault("fail", {})
    seen_pending = state.setdefault("pending", {})
    apy_hist = state.setdefault("apy", {})
    rate_sent = state.setdefault("rate_sent", {})

    for key in POOL_NAMES:
        name = POOL_NAMES[key]
        if key in errs:
            fails[key] = fails.get(key, 0) + 1
            if fails[key] >= FAIL_LIMIT:
                active[f"data:{key}"] = ("warn", f"{name} 数据读取失败",
                                         f"已连续 {fails[key]} 次读不到数据，请打开检查页手动确认。")
            continue
        fails[key] = 0
        d = res[key]
        tvl, liq = d["tvl"], d["liq"]

        # 1) 可取现金比例
        ratio = liq / tvl if tvl else 0
        if ratio < LIQ_WARN:
            force = d.get("liq_force")
            # Morpho：强制取款还能取到 5% 以上时只算"注意"（钱还在，只是平时的取款通道堵了）
            lvl = "crit" if ratio < LIQ_CRIT and not (force and force / tvl >= LIQ_WARN) else "warn"
            body = (f"存款 {fmt_usd(tvl)}，现在能取出的只有 {fmt_usd(liq)}。"
                    "利用率接近 100% 时存款人会排队取不出钱。")
            if force is not None and force > liq * 1.05 + 10_000:
                pen = d.get("penalty") or 0
                body += (f"金库的其他借贷市场还有 {fmt_usd(force - liq)} 可取，要用强制取款"
                         f"（forceDeallocate，{'不收罚金' if pen < 0.00005 else f'罚金 {pen:.2%}'}）。")
            body += SQUEEZE_CRIT if lvl == "crit" else SQUEEZE_WARN
            active[f"liq:{key}"] = (lvl, f"挤兑：{name} 可取现金只剩 {ratio:.1%}", body)

        # 1b) 可取现金低于复查线：还没到"挤兑"的程度，先提醒核对
        floor = CASH_FLOOR.get(key)
        told = f"cash:{key}" in state.get("alerts", {})
        if floor and (liq < floor * CASH_CLEAR if told else liq < floor and ratio >= LIQ_WARN):
            active[f"cash:{key}"] = ("warn", f"{name} 可取现金" + (f"低于 {fmt_usd(floor)}" if liq < floor else "仍然偏少"),
                                     f"现在平时能取的是 {fmt_usd(liq)}，占存款 {ratio:.1%}。已经到了你定的复查线，不等于本金受损。"
                                     "打开 Claude 核对是借款暴增、存款流出，还是钱放进了定期，再决定要不要取出。")

        # 2) 存款快速流出
        h = hist.setdefault(key, [])
        p1 = peak_since(h, now, 3900)
        p24 = peak_since(h, now, 24 * 3600 + 600)
        if p1 and tvl < p1:
            drop = 1 - tvl / p1
            if drop >= OUT_1H_WARN:
                lvl = "crit" if drop >= OUT_1H_CRIT else "warn"
                active[f"out1h:{key}"] = (lvl, f"挤兑：{name} 1 小时内存款流出 {drop:.1%}",
                                          f"从 {fmt_usd(p1)} 降到 {fmt_usd(tvl)}，可能有大户在撤离。"
                                          + (SQUEEZE_CRIT if lvl == "crit" else SQUEEZE_WARN))
        if p24 and tvl < p24:
            drop = 1 - tvl / p24
            if drop >= OUT_24H_WARN:
                active[f"out24h:{key}"] = ("warn", f"挤兑：{name} 24 小时内存款流出 {drop:.1%}",
                                           f"从 {fmt_usd(p24)} 降到 {fmt_usd(tvl)}。" + SQUEEZE_WARN)
        h.append([now, tvl])
        hist[key] = [x for x in h if x[0] >= now - 26 * 3600]

        # 利用率越过利率拐点：拐点以上利率陡升、可取现金很薄，大户再取一笔就可能见底
        util, kink, apy = d.get("util"), d.get("kink"), d.get("apy")
        alerted = f"kink:{key}" in state.get("alerts", {})
        if util is not None and kink and (util >= kink or (alerted and util >= kink - KINK_CLEAR)):
            rates = f"存款利率 {apy:.2%}" if apy is not None else ""
            if d.get("borrow") is not None:
                rates += f"，借款利率 {d['borrow']:.2%}"
            active[f"kink:{key}"] = ("warn", f"挤兑：{name} 利用率 {util:.1%}，"
                                     + (f"越过 {kink:.0%} 拐点" if util >= kink else f"仍贴着 {kink:.0%} 拐点"),
                                     f"{rates}，可取 {fmt_usd(liq)}。拐点以上利率会加速上涨，逼借款人还钱、吸引新存款，"
                                     "通常几小时到几天回落；这段时间单笔大额取款可能失败。" + SQUEEZE_WARN)

        # 存款利率突变：通常是大户取走存款或借款暴增，比可取现金跌到报警线更早
        if apy is not None:
            ah = apy_hist.setdefault(key, [])
            recent = [v for t, v in ah if t >= now - 3900]
            lo = min(recent) if recent else None
            if (lo is not None and apy >= lo * RATE_JUMP_X and apy - lo >= RATE_JUMP_PP
                    and now - rate_sent.get(key, 0) >= RATE_JUMP_COOLDOWN):
                extra = f"利用率 {util:.1%}，" if util is not None else ""
                events.append(("warn", f"挤兑：{name} 存款利率 1 小时内从 {lo:.2%} 跳到 {apy:.2%}",
                               f"{extra}可取 {fmt_usd(liq)}（占存款 {ratio:.1%}）。利率突然跳升通常是有大户取走存款或借款暴增，"
                               "可取余额会同时变薄。" + SQUEEZE_WARN))
                rate_sent[key] = now
            ah.append([now, apy])
            apy_hist[key] = [x for x in ah if x[0] >= now - 2 * 3600]

        if key not in MORPHO_VAULTS:
            continue

        # 3) Morpho 份额价格下跌 = 坏账已经记到存款人头上
        sp, last = d["share"], shares.get(key)
        if last and sp < last * (1 - SHARE_DROP):
            events.append(("crit", f"本金风险：{name} 份额价格下跌 {1 - sp / last:.2%}",
                           f"份额价格从 {last:.6f} 跌到 {sp:.6f}，通常表示金库出现了坏账，损失已经记到存款人头上。"
                           + PRINCIPAL + "先看坏账多大、还会不会继续扩大。"))
        shares[key] = sp

        # 4)、5) 来自 Morpho 接口；接口读不到时沿用上次的报警，不误报"已恢复"
        if "pending" not in d:
            prev = state.get("alerts", {}).get(f"unsafe:{key}")
            if prev:
                active[f"unsafe:{key}"] = (prev["level"], prev["title"], "Morpho 接口暂时读不到，沿用上次的判断。")
            continue

        # 4) 借给了白名单外的抵押品
        if d["unsafe"]:
            items = "、".join(f"{c} {fmt_usd(u)}" for c, u in d["unsafe"])
            active[f"unsafe:{key}"] = ("crit", f"本金风险：{name} 出现非主流抵押品",
                                       f"金库把钱借给了：{items}。平时只应该是 BTC/ETH 类抵押品。"
                                       "这类抵押品一崩，坏账由存款人分摊（2025-11 Stream Finance 的 xUSD 就是这样）。" + PRINCIPAL)

        # 5) 金库经理排队中的配置变更（Morpho V2 有时间锁，生效前就能看到）
        ids = {p["txHash"] + p["functionName"] for p in d["pending"]}
        new = [p for p in d["pending"] if p["txHash"] + p["functionName"] not in seen_pending.get(key, [])]
        if key in seen_pending and new:
            lines = []
            for p in new:
                when = dt.datetime.fromtimestamp(int(p["validAt"]), HK).strftime("%m-%d %H:%M")
                lines.append(f"{p['functionName']}（香港时间 {when} 后可生效）")
            events.append(("warn", f"{name} 有排队中的配置变更",
                           "金库经理提交了：" + "；".join(lines) + "。可能是新增借贷市场或调整额度，建议看一眼："
                           "新增市场的抵押品如果不是 BTC/ETH 类，就属于本金风险，生效前要取出来。"))
        seen_pending[key] = sorted(ids)

    if "morpho_api" in errs:
        fails["morpho_api"] = fails.get("morpho_api", 0) + 1
        if fails["morpho_api"] >= FAIL_LIMIT:
            active["data:morpho_api"] = ("warn", "Morpho 接口读取失败",
                                         f"已连续 {fails['morpho_api']} 次读不到。两个 Morpho 金库的利率、配置变更和抵押品"
                                         "暂时看不到；可取现金和份额价格（坏账）是链上读的，照常监控。")
    else:
        fails["morpho_api"] = 0

    # 6) USDe 脱锚、Aave 上 USDe 循环借贷继续加码
    if "usde" in errs:
        fails["usde"] = fails.get("usde", 0) + 1
        if fails["usde"] >= FAIL_LIMIT:
            active["data:usde"] = ("warn", "USDe 数据读取失败",
                                   f"已连续 {fails['usde']} 次读不到 USDe 价格或 Aave 抵押规模。")
    elif "usde" in res:
        fails["usde"] = 0
        u = res["usde"]
        if u["price"] < USDE_WARN:
            lvl = "crit" if u["price"] < USDE_CRIT else "warn"
            active["peg:usde"] = (lvl, ("本金风险：" if lvl == "crit" else "") + f"USDe 脱锚：{u['price']:.4f}",
                                  f"在 Curve 上卖 10 万 USDe 只能换到 {u['price'] * 100_000:,.0f} USDC。"
                                  f"Aave 上有 {fmt_usd(u['coll'])} 的 USDe 系抵押品借走了 USDC/USDT，"
                                  "脱锚持续会让 Aave USDC 池出现坏账。"
                                  + ("跌破 0.97 就属于本金风险。" + PRINCIPAL + "先从 Aave 取。" if lvl == "crit"
                                     else "还在 0.97 以上先盯着，跌破 0.97 或持续下跌就从 Aave 取。"))
        h = hist.setdefault("usde", [])
        old = [v for t, v in h if now - 24 * 3600 - 1800 <= t <= now - 23 * 3600]
        if old and u["coll"] > old[0] * (1 + USDE_COLL_GROW):
            active["grow:usde"] = ("warn", f"Aave 上 USDe 抵押 24 小时增加 {u['coll'] / old[0] - 1:.0%}",
                                   f"从 {fmt_usd(old[0])} 增加到 {fmt_usd(u['coll'])}，循环借贷还在加码，"
                                   "借走的 USDC 越多，USDe 出事时 Aave 的风险越大。")
        h.append([now, u["coll"]])
        hist["usde"] = [x for x in h if x[0] >= now - 26 * 3600]
        band = int(u["coll"] // USDE_COLL_STEP) if u["coll"] >= USDE_COLL_FLOOR else 0
        prev_band = state.get("usde_band")
        if prev_band is not None and band > prev_band:
            events.append(("warn", f"Aave 上 USDe 抵押超过 {band * USDE_COLL_STEP / 1e8:.1f} 亿美元",
                           f"现在是 {fmt_usd(u['coll'])}（11/24 时约 13 亿）。规模越大，USDe 出事对 Aave USDC 池的冲击越大。"))
        state["usde_band"] = band

    # 7) USDC / USDT 自己脱锚：四个池子的钱全是 USDC，这是最大的单一风险
    if "stable" in errs:
        fails["stable"] = fails.get("stable", 0) + 1
        if fails["stable"] >= FAIL_LIMIT:
            active["data:stable"] = ("warn", "USDC/USDT 价格读取失败",
                                     f"已连续 {fails['stable']} 次读不到 Chainlink 报价。")
    elif "stable" in res:
        fails["stable"] = 0
        for key, price in res["stable"].items():
            sym = STABLE_FEEDS[key][0]
            if price < PEG_WARN:
                lvl = "crit" if price < PEG_CRIT else "warn"
                extra = ("你在四个池子里的钱全是 USDC，按这个价格计算本金已经缩水。按稳定币危机预案：先等 15～30 分钟，"
                         "确认只有 USDC 跌还是都跌、Circle 怎么说；只是恐慌就不动，原因不明或储备造假再撤"
                         "（先取 Compound，再取 Morpho，最后取 Aave）。"
                         if key == "usdc" else "USDT 是最大的稳定币，也是 Aave 上第二大的稳定币市场，脱锚会冲击整个 DeFi 借贷和稳定币市场。"
                         "先看官方公告和储备情况。")
                pre = "本金风险：" if key == "usdc" and lvl == "crit" else ""
                active[f"peg:{key}"] = (lvl, f"{pre}{sym} 脱锚：{price:.4f} 美元",
                                        f"Chainlink 报价 {sym} = {price:.4f} 美元（偏离 {1 - price:.2%}）。" + extra +
                                        "别在恐慌中低价卖出。")

    # 8) Compound 有新的链上治理提案（投票期加时间锁要好几天，看到了还来得及撤）
    if "gov" in res:
        n, prev = res["gov"]["count"], state.get("comp_prop")
        if prev is not None and n > prev:
            ids = list(range(prev + 1, n + 1))[-5:]
            links = "\n".join(f"https://www.tally.xyz/gov/compound/proposal/{i}" for i in ids)
            events.append(("info", f"Compound 有新的链上提案：第 {'、'.join(map(str, ids))} 号",
                           "大多是例行的参数调整。点开看一下是不是在改 USDC 池（cUSDCv3）的抵押品、"
                           "价格来源或权限；投票和生效要好几天，有问题来得及撤。\n" + links,
                           f"https://www.tally.xyz/gov/compound/proposal/{ids[-1]}"))
        state["comp_prop"] = n

    # 读不到数据时保留原来的报警，等读到了再判断，免得误发"已恢复正常"
    unread = {k for k in errs if k in POOL_NAMES or k == "usde"}
    if "stable" in errs:
        unread |= set(STABLE_FEEDS)
    for aid, prev in state.get("alerts", {}).items():
        kind, k = aid.split(":", 1)
        if kind != "data" and k in unread and aid not in active:
            active[aid] = (prev["level"], prev["title"],
                           "现在读不到最新数据，这是上一次读到的情况，还不能确认有没有恢复。请打开检查页看一下。")

    return active, events


def tier_price(cfg, s, dd_pct):
    """回撤 dd_pct% 对应的价格说明。"""
    p = s["peak"] * (1 - dd_pct / 100)
    if "voo_peak" in cfg:
        voo = cfg["voo_peak"] * s["peak"] / cfg["peak"] * (1 - dd_pct / 100)
        return f"标普 500 约 {p:,.0f}，VOO 约 {voo:,.2f} 美元"
    return f"{cfg['unit']} 约 {p:,.2f} 美元" if p < 10_000 else f"{cfg['unit']} 约 {p:,.0f} 美元"


def evaluate_market(mkt, merrs, state, now):
    """买入档位。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events, parts = {}, [], []
    tiers = state.setdefault("tiers", {})
    fails = state.setdefault("fail", {})
    base = PAGE.split("#")[0]
    for key, cfg in BUY_TIERS.items():
        name = cfg["name"]
        if key in merrs:
            fails["mkt:" + key] = fails.get("mkt:" + key, 0) + 1
            if fails["mkt:" + key] >= MARKET_FAIL_LIMIT:
                active[f"data:{key}"] = ("warn", f"{name} 行情读取失败",
                                         f"已经 {fails['mkt:' + key] // 6} 小时读不到价格，买入档位提醒暂时失效，请打开检查页看。")
            parts.append(f"{cfg['unit']} 未取到")
            continue
        fails["mkt:" + key] = 0
        m = mkt[key]
        price = m["price"]
        s = tiers.setdefault(key, {"peak": cfg["peak"], "hit": {}, "near": None})
        if s.get("dd") != cfg["dd"]:   # 档位改过：旧的"已提醒"记录按序号对不上了，清掉重来
            s.update(hit={}, near=None, dd=list(cfg["dd"]))
        if price > s["peak"]:   # 创新高：开始新一轮，档位按新高重算
            s.update(peak=price, hit={}, near=None)
        dd = (1 - price / s["peak"]) * 100
        url = base + ("#btc" if key == "btc" else "")
        unit_now = f"{cfg['unit']} {price:,.2f}" if price < 10_000 else f"{cfg['unit']} {price:,.0f}"
        gate = BTC_GATE["frac"] if key == "btc" else 1
        prev_gate = s.get("gate", gate) if key == "btc" else gate
        if key == "btc":
            if prev_gate != gate:   # 根基开关改了：已到价的档位按新比例重新提醒
                for k2 in [k2 for k2, v in s["hit"].items() if v in ("fired", "paused")]:
                    s["hit"].pop(k2)
            s["gate"] = gate

        fired, waiting, paused = [], [], []
        for i, t in enumerate(cfg["dd"]):
            k = str(i)
            if dd < t - REARM_PP:
                s["hit"].pop(k, None)   # 已经明显反弹，之后再跌到会重新提醒
                continue
            if dd < t:
                continue
            if gate <= 0:
                if s["hit"].get(k) != "paused":
                    paused.append(i)
                    s["hit"][k] = "paused"
            elif i < cfg["fear_n"] and not m["fear"]:
                if k not in s["hit"]:
                    waiting.append(i)
                    s["hit"][k] = "wait"
            elif s["hit"].get(k) != "fired":
                fired.append(i)
                s["hit"][k] = "fired"
        if paused:
            events.append(("info", f"{name} 到了第 {'、'.join(str(i + 1) for i in paused)} 档，但买入暂停中",
                           f"现价 {unit_now}，从前高回撤 {dd:.1f}%。按 {BTC_GATE['since']} 定的节点规则："
                           f"{BTC_GATE['why']}，到价也先不买。恢复条件：{BTC_GATE['next']}。{m['fear_txt']}。", url))
        if fired:
            part = "" if gate >= 1 else f"，按节点规则先买{gate_txt(gate)}"
            lines = "；".join(f"第 {i + 1} 档（回撤 ≥ {cfg['dd'][i]}%）投入弹药的 {cfg['pct'][i]}%{part}" for i in fired)
            topup = (f"之前按 {round(prev_gate * 3)}/3 买过的，补到{'原计划全额' if gate >= 1 else f' {round(gate * 3)}/3 '}即可。"
                     if key == "btc" and 0 < prev_gate < gate else "")
            events.append(("warn", f"{name} 触发买入：第 {'、'.join(str(i + 1) for i in fired)} 档",
                           f"现价 {unit_now}，从前高回撤 {dd:.1f}%。按你冷静时定的规则：{lines}。{topup}"
                           f"{m['fear_txt']}。已经手动买过的话忽略这条，并在检查页勾上\"已执行\"。", url))
        if waiting:
            cond = (f"VIX ≥ {US_FEAR_VIX} 或 CNN 恐惧贪婪 ≤ {US_FEAR_FG}" if key != "btc"
                    else f"加密恐惧贪婪 ≤ {BTC_FEAR_MAX}")
            events.append(("info", f"{name} 回撤到了第 {'、'.join(str(i + 1) for i in waiting)} 档，等恐慌确认",
                           f"现价 {unit_now}，回撤 {dd:.1f}%。这一档要求{cond}，现在{m['fear_txt']}，"
                           "还没满足；满足时会再推送。", url))

        # 接近下一档：提前准备资金（美股从券商转账要 2~5 个工作日）
        nxt = next((i for i, t in enumerate(cfg["dd"]) if str(i) not in s["hit"] and dd < t), None)
        if nxt is not None:
            t = cfg["dd"][nxt]
            if dd >= t - APPROACH_PP and s.get("near") != nxt:
                if key == "btc" and gate <= 0:
                    prep = f"注意：买入暂停中（{BTC_GATE['why']}），到价也先不买，恢复条件见检查页的\"根基开关\"。"
                elif key == "btc":
                    prep = f"提前确认买币的资金和交易所通道都准备好{'' if gate >= 1 else f'（按节点规则每档先买{gate_txt(gate)}）'}。"
                elif nxt == 0:
                    prep = "前 4 档要用的钱要提前从 USDC 调到券商账户，转账通常 2~5 个工作日，按检查页的资金调拨提示准备。"
                else:
                    prep = "确认券商账户里这一档的钱已经到位。"
                events.append(("info", f"{name} 离第 {nxt + 1} 档只差 {t - dd:.1f} 个百分点",
                               f"现价 {unit_now}，回撤 {dd:.1f}%；第 {nxt + 1} 档在回撤 {t}%（{tier_price(cfg, s, t)}）。"
                               + prep, url))
                s["near"] = nxt
            elif dd < t - APPROACH_PP - 3 and s.get("near") == nxt:
                s["near"] = None   # 离开了，之后再接近会重新提醒
            parts.append(f"{cfg['unit']} 回撤 {dd:.1f}%（第 {nxt + 1} 档 {t}%）")
        else:
            parts.append(f"{cfg['unit']} 回撤 {dd:.1f}%（各档都已触发）")
        if key == "btc" and gate < 1:
            parts[-1] += f"，买入{gate_txt(gate)}" if gate > 0 else "，买入暂停中"
    return active, events, "买入档位：" + " · ".join(parts)


CANARY_RANK = {"ok": 0, "unspent": 0, "pending": 1, "gone": 2, "spent": 2, "moved": 2}


def evaluate_canary(can, cerr, state, now):
    """量子金丝雀。返回 (持续性异常, 一次性事件, 摘要一行)。只在状态变坏时推一次。"""
    active, events = {}, []
    fails = state.setdefault("fail", {})
    cs = state.setdefault("canary", {"puzzle": {}, "old": {}})
    if cerr:
        fails["canary"] = fails.get("canary", 0) + 1
        if fails["canary"] >= CANARY_FAIL_LIMIT:
            active["data:canary"] = ("warn", "量子金丝雀读取失败",
                                     f"已经 {fails['canary'] // 6} 小时读不到比特币链上数据，金丝雀提醒暂时失效。")
        return active, events, "量子金丝雀：读取失败"
    fails["canary"] = 0
    # 2026-12-04 用户冷静时定的红灯预案
    pause = ("按红灯预案：①停掉所有买入，也不要把 USDC 换成 BTC；"
             "②一小时内把老账户里的存款凭证（Aave、Steakhouse、sUSDS，Gauntlet、Compound 有仓位也算）和 aWETH、ETH、LINK 直接转进保险箱地址，"
             "不用先取出来，利息照拿，误报也几乎没有损失；③打开 Claude 核实；④BTC 不动。")

    for n, (addr, lvl) in CANARY_PUZZLES.items():
        p = can["puzzle"][n]
        new = "gone" if p["bal"] < CANARY_GONE_BTC else ("pending" if p["pending"] else "ok")
        old = cs["puzzle"].get(str(n), "ok")
        if CANARY_RANK[new] > CANARY_RANK[old]:
            what = "正在被转出（还没确认）" if new == "pending" else "已被取走"
            if lvl == "crit":
                events.append(("crit", f"【红灯】比特币谜题 #{n} {what}",
                               f"这个地址的公钥 2019 年就公开了，私钥只有 {n} 位（比特币正常是 256 位），"
                               "靠现在公开的算力算不出来。被取走，说明可能有人掌握了破解椭圆曲线的新方法。" + pause,
                               CANARY_URL))
            else:
                events.append(("warn", f"【黄灯】比特币谜题 #{n} {what}",
                               f"公钥公开、私钥 {n} 位，只比 2026 年 7 月被暴力破解的 #135 难约 6 倍，"
                               "可能仍是有人堆算力解出来的。按黄灯预案：资金不动，打开 Claude 核实有没有人公开认领、"
                               "用的什么方法；核实完之前先不执行 BTC 档位买入（最多 48 小时）。", CANARY_URL))
        cs["puzzle"][str(n)] = new

    for h, st in can["old"].items():
        old = cs["old"].get(str(h), "unspent")
        if CANARY_RANK[st] > CANARY_RANK[old]:
            satoshi = h <= CANARY_SATOSHI_MAX
            tag = "【红灯】中本聪的" if satoshi else "【注意】2009–2010 年的"
            events.append(("crit" if satoshi else "warn",
                           f"{tag}老币被转出：第 {h} 块挖矿奖励" + ("（还没确认）" if st == "pending" else ""),
                           "这 50 BTC 的公钥十几年来一直公开在链上，从没动过。要看去向：转进新地址后不动，"
                           "多半是持有人在自保；归集、打进交易所或卖出，可能是被盗。"
                           + (pause if satoshi else "按黄灯预案：资金不动，打开 Claude 核实去向；"
                                                    "核实完之前先不执行 BTC 档位买入（最多 48 小时）。"), CANARY_URL))
        cs["old"][str(h)] = st
    moved = sorted(int(h) for h, v in cs["old"].items() if v != "unspent")
    if len(moved) >= CANARY_OLD_MANY and not cs.get("many_sent"):
        events.append(("crit", f"【红灯】抽查的 2009–2010 年老币已有 {len(moved)} 个被转出",
                       f"被转出的是第 {'、'.join(map(str, moved))} 块的挖矿奖励。一个两个可能是持有人自保，"
                       "成批出现就要当作椭圆曲线可能被攻破来处理。" + pause, CANARY_URL))
        cs["many_sent"] = True

    ns = cs.setdefault("nick", {})
    if can.get("nick") is None:
        fails["canary_eth"] = fails.get("canary_eth", 0) + 1
        print("以太坊金丝雀读取失败：", can.get("nick_err"))
        if fails["canary_eth"] >= CANARY_FAIL_LIMIT:
            active["data:canary_eth"] = ("warn", "以太坊金丝雀读取失败",
                                         f"已经 {fails['canary_eth'] // 6} 小时读不到以太坊节点，无主地址的提醒暂时失效。")
    else:
        fails["canary_eth"] = 0
        for name, addr in CANARY_NICK.items():
            d = can["nick"][name]
            new = "moved" if d["nonce"] > CANARY_NICK_NONCE else ("pending" if d["pending"] > d["nonce"] else "ok")
            if CANARY_RANK[new] > CANARY_RANK[ns.get(name, "ok")]:
                events.append(("crit", f"【红灯·铁证】以太坊 {name} 部署地址发出了交易" + ("（还没确认）" if new == "pending" else ""),
                               "这个地址是从随手挑的签名反推出来的，全世界没有人有它的私钥，链上只发过部署合约那 1 笔交易。"
                               "它再发出交易，等于有人从公开的公钥算出了 256 位私钥：不是小谜题，是比特币和以太坊共用的这条曲线被实际攻破。"
                               "你在以太坊上发过交易的账户公钥都已公开，同样暴露。" + pause +
                               "这一条是铁证：核实这笔交易后直接进第 5 步，从保险箱分批取出、换成法币。",
                               f"https://etherscan.io/address/{addr}"))
            ns[name] = new

    bad = [f"#{n} {'转出中' if cs['puzzle'][str(n)] == 'pending' else '已被取走'}"
           for n in CANARY_PUZZLES if cs["puzzle"][str(n)] != "ok"]
    pz = ("谜题 " + "/".join(f"#{n}" for n in CANARY_PUZZLES) + " 都在") if not bad else "谜题 " + "、".join(bad)
    old_txt = (f"抽查老币 {len(CANARY_OLD)} 个没动" if not moved
               else f"抽查老币 {len(CANARY_OLD)} 个里 {len(moved)} 个被转出（第 {'、'.join(map(str, moved))} 块）")
    if can.get("nick") is None:
        nick_txt = "以太坊无主地址读取失败"
    else:
        nbad = [n for n in CANARY_NICK if ns.get(n, "ok") != "ok"]
        nick_txt = (f"以太坊无主地址 {len(CANARY_NICK)} 个没动" if not nbad
                    else "以太坊无主地址发出交易：" + "、".join(nbad))
    return active, events, f"量子金丝雀：{pz} · {old_txt} · {nick_txt}"


def evaluate_nist(data, errs, state, now):
    """NIST 新文件。data 为 None 表示这一轮没到检查时间。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    st = state.setdefault("nist", {})
    seen = st.setdefault("seen", {})
    fails = st.setdefault("fail", {})
    active, events = {}, []
    if data is not None:
        st["last"] = now
        for key, (name, url, _) in NIST_SOURCES.items():
            if key in errs:
                fails[key] = fails.get(key, 0) + 1
                print(f"{name} 读取失败：", errs[key])
                continue
            fails[key] = 0
            items = data.get(key, {})
            if key not in seen:   # 第一次：只记下现有的，不推送
                seen[key] = sorted(items)
                continue
            new = [i for i in items if i not in seen[key]]
            if not new:
                continue
            seen[key] = sorted(set(seen[key]) | set(new))
            labels = "；".join(items[i] for i in new[:3]) + ("等" if len(new) > 3 else "")
            link = next((i for i in new if i.startswith("http")), url)
            events.append(("warn", f"NIST 有新动静：{name}",
                           f"{labels}。可能就是 12/03 声明里说的\"更激进的淘汰时间表\"。打开 Claude 核实：256 位椭圆曲线改到哪一年、"
                           f"有没有点名比特币和以太坊用的 secp256k1。按预案只核实、不动钱；BTC 根基开关现在是{gate_txt(BTC_GATE['frac'])}。",
                           link))
    bad = [NIST_SOURCES[k][0] for k, n in fails.items() if k in NIST_SOURCES and n >= NIST_FAIL_HOURS]
    if bad:
        active["data:nist"] = ("warn", "NIST 页面读取失败",
                               f"已经超过 1 天读不到：{'、'.join(bad)}。NIST 新时间表的提醒暂时失效，请让 Claude 帮你看一下。")
    last = st.get("last")
    when = dt.datetime.fromtimestamp(last, HK).strftime("%m-%d %H:%M") if last else "还没查过"
    failing = [NIST_SOURCES[k][0] for k, n in fails.items() if k in NIST_SOURCES and n > 0]
    line = f"NIST 新时间表监视：{len(NIST_SOURCES)} 个页面，上次检查 {when}（香港时间）" + (
        f"，这次读取失败：{'、'.join(failing)}" if failing else "，没有新文件")
    return active, events, line


def short(a):
    return a[:6] + "…" + a[-4:]


USDC_PAUSED = ("crit", "以太坊上的 USDC 被暂停了",
               "现在所有 USDC 的转账和池子存取都停了，你池子里的 USDC 暂时取不出来。"
               "暂停键的公钥之前从没公开过，所以大概率是 Circle 自己按的（应对攻击、执行监管命令，或者合约出了问题）。"
               "Circle 恢复时多半按暂停前的快照处理，所以：①不要在 DEX 上低价卖 USDC 或存款凭证；"
               "②存款凭证（aEthUSDC、Steakhouse 和 Gauntlet 份额、cUSDCv3）转账不经过 USDC 合约，一般仍然能转，除非协议自己也暂停了；"
               "③打开 Claude 核实 Circle 的公告和原因；④如果原因是椭圆曲线被攻破，按红灯预案把存款凭证、ETH、LINK 转进保险箱。")


def evaluate_whales(res, errs, state):
    """Aave USDC 池两个大户的存款。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events = {}, []
    fails = state.setdefault("fail", {})
    st = state.setdefault("whale", {})   # ref = 上次提醒以来的高点，last = 上一轮的存款，tvl = 上一轮池子总存款
    if "whale" not in res:
        fails["whale"] = fails.get("whale", 0) + 1
        print("Aave 大户存款读取失败：", errs.get("whale", "")[:120])
        if fails["whale"] >= WHALE_FAIL_LIMIT:
            active["data:whale"] = ("warn", "Aave 大户监视读取失败",
                                    f"已经 {fails['whale'] // 6} 小时读不到两个大户的存款，他们大额取款的提醒暂时失效。")
        return active, events, "Aave 大户：读取失败"
    fails["whale"] = 0
    bal, pool = res["whale"], res.get("aave")
    total = sum(bal.values())
    ref, last = st.setdefault("ref", {}), st.setdefault("last", {})
    prev_tvl = st.get("tvl")
    left = f"两个大户还剩 {fmt_usd(total)}"
    if pool and pool["tvl"]:
        left += (f"（占池子存款 {total / pool['tvl']:.0%}），池子现在可取 {fmt_usd(pool['liq'])}"
                 f"（占 {pool['liq'] / pool['tvl']:.0%}）")
    for k, v in bal.items():
        link = f"https://etherscan.io/address/{AAVE_WHALES[k]}"
        base = ref.get(k, v)
        gone, step = base - v, last.get(k, v) - v
        if gone >= WHALE_STEP:
            # 存款凭证也可能只是转给了别的地址：这时池子总存款不会跟着减少
            moved = bool(pool and prev_tvl and step >= WHALE_STEP and prev_tvl - pool["tvl"] < step * 0.5)
            if moved:
                events.append(("warn", f"Aave 大户 {k} 的存款少了 {fmt_usd(gone)}，但池子总存款没跟着减少",
                               f"从 {fmt_usd(base)} 降到 {fmt_usd(v)}。可能是把存款凭证转到了别的地址，或者同时有人补了进来，"
                               f"池子的现金没有明显变少。{left}。新地址不在监视名单里，可以让 Claude 查一下去向。", link))
            else:
                events.append(("warn", f"挤兑：Aave 大户 {k} 取走 {fmt_usd(gone)}",
                               f"存款从 {fmt_usd(base)} 降到 {fmt_usd(v)}。{left}。" + SQUEEZE_WARN, link))
            ref[k] = v
        else:
            if -step >= WHALE_STEP:
                events.append(("info", f"Aave 大户 {k} 存入 {fmt_usd(-step)}",
                               f"存款从 {fmt_usd(last[k])} 升到 {fmt_usd(v)}。{left}。", link))
            ref[k] = max(base, v)
        last[k] = v
    st["tvl"] = pool["tvl"] if pool else None
    share = f"，占池子存款 {total / pool['tvl']:.0%}" if pool and pool["tvl"] else ""
    return active, events, "Aave 大户：" + " · ".join(f"{k} {fmt_usd(v)}" for k, v in bal.items()) + share


def evaluate_sky_whales(res, errs, state, aave_before):
    """两个大户在 sUSDS 的存款。aave_before = 上一轮他们在 Aave 的存款，用来判断钱是不是换到了 Aave。
    返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events = {}, []
    fails = state.setdefault("fail", {})
    st = state.setdefault("skywhale", {})   # ref = 上次提醒以来的高点，last = 上一轮的存款，total = 上一轮 sUSDS 总存款
    if "skywhale" not in res:
        fails["skywhale"] = fails.get("skywhale", 0) + 1
        print("sUSDS 大户存款读取失败：", errs.get("skywhale", "")[:120])
        if fails["skywhale"] >= WHALE_FAIL_LIMIT:
            active["data:skywhale"] = ("warn", "sUSDS 大户监视读取失败",
                                       f"已经 {fails['skywhale'] // 6} 小时读不到大户在 sUSDS 的存款，他们大额取款的提醒暂时失效。")
        return active, events, "sUSDS 大户：读取失败"
    fails["skywhale"] = 0
    bal, total, sky = res["skywhale"]["bal"], res["skywhale"]["total"], res.get("sky")
    ref, last, prev_total = st.setdefault("ref", {}), st.setdefault("last", {}), st.get("total")
    both = sum(bal.values())
    left = f"两个大户在 sUSDS 还有 {fmt_usd(both)}" + (f"（占 {both / total:.0%}）" if total else "")
    if sky:
        left += f"，兑换池还有 {fmt_usd(sky['psm'])} USDC" + (f"（占流通量 {sky['psm'] / sky['supply']:.0%}）" if sky["supply"] else "")
    aave_now = res.get("whale", {})
    for k, v in bal.items():
        link = f"https://etherscan.io/address/{AAVE_WHALES[k]}"
        base, prev = ref.get(k, v), last.get(k, v)
        gone, step = base - v, prev - v
        to_aave = aave_now.get(k, 0) - aave_before.get(k, aave_now.get(k, 0))
        if gone >= WHALE_STEP:
            if to_aave >= WHALE_STEP * 0.5:
                why = f"同时这个地址在 Aave 多了 {fmt_usd(to_aave)}，多半是换地方吃利息。"
            elif step >= WHALE_STEP and prev_total and prev_total - total < step * 0.5:
                why = "但 sUSDS 总存款没跟着减少，可能只是把 sUSDS 转到了别的地址，新地址不在监视名单里。"
            else:
                why = "没看到钱进 Aave，去向不明，可以让 Claude 查一下。"
            events.append(("warn", f"大户 {k} 从 sUSDS 转走 {fmt_usd(gone)}",
                           f"存款从 {fmt_usd(base)} 降到 {fmt_usd(v)}。{why}{left}。大户换地方不等于出事；"
                           "兑换池还在流通量的 25% 以上就不用急，同时收到 USDS 脱锚、暂停或冻结的提醒才马上换回 USDC。", link))
            ref[k] = v
        else:
            if -step >= WHALE_STEP:
                events.append(("info", f"大户 {k} 往 sUSDS 存入 {fmt_usd(-step)}",
                               f"存款从 {fmt_usd(prev)} 升到 {fmt_usd(v)}。{left}。", link))
            ref[k] = max(base, v)
        last[k] = v
    st["total"] = total
    return active, events, ("sUSDS 大户：" + " · ".join(f"{k} {fmt_usd(v)}" for k, v in bal.items())
                            + (f"，占 sUSDS 存款 {both / total:.0%}" if total else ""))


def evaluate_terms(res, errs, state):
    """Morpho 金库有没有接入新的借贷渠道、往里放了多少钱。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events, parts = {}, [], []
    fails = state.setdefault("fail", {})
    st = state.setdefault("term", {})   # seen = 已提醒过的新渠道，band = 已提醒到的占比档（0 = 还没放款）
    if "term" not in res:
        fails["term"] = fails.get("term", 0) + 1
        print("Morpho 定期借贷读取失败：", errs.get("term", "")[:120])
        if fails["term"] >= TERM_FAIL_LIMIT:
            active["data:term"] = ("warn", "Morpho 定期借贷监视读取失败",
                                   f"已经 {fails['term'] // 6} 小时读不到，金库接入新渠道、把钱放进定期的提醒暂时失效。")
        return active, events, "Morpho 定期借贷：读取失败"
    fails["term"] = 0
    for key, d in res["term"].items():
        name, short_name = MORPHO_VAULTS[key][0], MORPHO_VAULTS[key][0].split()[1]
        link = f"https://etherscan.io/address/{MORPHO_VAULTS[key][1]}"
        s = st.setdefault(key, {"seen": [], "band": 0})
        fresh = [a for a in d["new"] if a not in s["seen"]]
        if fresh:
            known = all(d["new"][a]["long"] is not None for a in fresh)
            events.append(("warn", f"{name} 已接入{'定期借贷' if known else '新的借贷渠道'}",
                           ("排队的变更已经生效，金库可以开始把钱借进 Midnight 固定期限市场。到期前这部分钱不能随时收回，"
                            "以后能取的现金可能变少。" if known else
                            "这个渠道的类型没认出来，可能是定期借贷，也可能是别的协议。让 Claude 查一下再决定。")
                           + "这不等于本金受损。如果打算长时间不看手机，趁现在取得出来先取。"
                           + "新渠道：" + "、".join(short(a) for a in fresh) + "。", link))
            s["seen"] += fresh
        assets = sum(v["assets"] for v in d["new"].values())
        longs = [v["long"] for v in d["new"].values() if v["long"] is not None]
        share = assets / d["tvl"] if d["tvl"] else 0
        band = 0 if share < TERM_MIN else 1 + int(share / TERM_STEP + 1e-9)
        long_txt = f"，其中离到期 60 天以上的 {fmt_usd(sum(longs))}" if longs else ""
        if band > s["band"]:
            liq = res.get(key, {}).get("liq")
            events.append(("warn", f"{name} 有 {share:.1%} 的钱放进了{'定期借贷' if longs else '新渠道'}",
                           f"共 {fmt_usd(assets)}{long_txt}。"
                           + (f"金库平时可取的现金是 {fmt_usd(liq)}。" if liq is not None else "")
                           + "定期的钱到期前不能随时收回，占比越高，大家一起取款时越容易排队。", link))
            s["band"] = band
        elif band < s["band"] and share < (s["band"] - 1) * TERM_STEP - TERM_STEP / 2:
            s["band"] = band   # 明显回落后再涨回来，会重新提醒；小幅晃动不重复推送
        elif share < TERM_MIN:
            s["band"] = 0
        # 定期占比高、利率却不比 Aave 高多少：锁定风险没有换来补偿，提醒核对一次
        apy, base = res.get(key, {}).get("apy"), res.get("aave", {}).get("apy")
        if share < TERM_REARM:
            s["review"] = False
        elif (share >= TERM_REVIEW and not s.get("review") and apy is not None and base is not None
                and apy - base < TERM_EDGE):
            events.append(("warn", f"{name} 定期占到 {share:.0%}，利率没有明显高过 Aave",
                           f"金库现在 {apy:.2%}，Aave {base:.2%}。已经到了你定的复查线，不等于本金受损。"
                           "即时利率会跳动，打开 Claude 核对几天的平均利率，再决定要不要取出。", link))
            s["review"] = True
        parts.append(f"{short_name} " + ("未接入" if not d["new"] else f"{share:.1%}（{fmt_usd(assets)}{long_txt}）"))
    return active, events, "Morpho 定期借贷：" + " · ".join(parts)


def evaluate_sky(res, errs, state, now):
    """Sky 的 sUSDS。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events = {}, []
    fails = state.setdefault("fail", {})
    st = state.setdefault("sky", {})
    link = f"https://etherscan.io/address/{SKY_POCKET}"
    if "sky" not in res:
        fails["sky"] = fails.get("sky", 0) + 1
        print("Sky 读取失败：", errs.get("sky", "")[:120])
        for aid, prev in state.get("alerts", {}).items():   # 读不到时保留原报警，免得误发"已恢复正常"
            if aid.endswith(":sky") and not aid.startswith("data:"):
                active[aid] = (prev["level"], prev["title"],
                               "现在读不到最新数据，这是上一次读到的情况，还不能确认有没有恢复。")
        if fails["sky"] >= FAIL_LIMIT:
            active["data:sky"] = ("warn", "Sky sUSDS 数据读取失败",
                                  f"已连续 {fails['sky']} 次读不到 USDS 价格或兑换池数据，请打开 Sky 官网手动确认。")
        return active, events, "Sky sUSDS：读取失败"
    fails["sky"] = 0
    d = res["sky"]
    share = d["psm"] / d["supply"] if d["supply"] else 0
    pool_txt = f"兑换池还有 {fmt_usd(d['psm'])} USDC，占 USDS 和 DAI 流通量的 {share:.0%}。"

    if d["price"] < USDS_CRIT:
        active["peg:sky"] = ("crit", f"本金风险：USDS 脱锚：{d['price']:.4f} 美元",
                             pool_txt + "先看 USDC 有没有一起跌：官方兑换还能 1:1 换回 USDC 就走官方兑换，不要在市场上低价卖。" + PRINCIPAL)
    if d["frozen"]:
        active["frozen:sky"] = ("crit", "本金风险：Circle 冻结了 Sky 的兑换池",
                                "USDS 暂时不能按 1:1 换回 USDC。先核实 Circle 和 Sky 的公告，核实前不要在市场上低价卖 USDS 或 sUSDS。")
    if d["halted"]:
        active["halt:sky"] = ("crit", "本金风险：Sky 暂停了 USDS 换 USDC",
                              pool_txt + "先看 Sky 的公告，弄清是维护还是出事。恢复后先换出来，不要在市场上低价卖。")
    if share < PSM_WARN:
        lvl = "crit" if share < PSM_CRIT else "warn"
        active["psm:sky"] = (lvl, f"Sky 兑换池只剩流通量的 {share:.0%}",
                             f"还有 {fmt_usd(d['psm'])} USDC。换完以后，USDS 暂时换不回 USDC。"
                             + ("已经低于 20%：趁还能 1:1 兑换，先把 sUSDS 换回 USDC。" if lvl == "crit"
                                else "还在 20% 以上先盯着，跌破 20% 就换回 USDC。"))
    h = st.setdefault("psm", [])
    p1 = peak_since(h, now, 3900)
    if p1 and d["psm"] < p1 * (1 - PSM_OUT_1H):
        active["out1h:sky"] = ("warn", f"Sky 兑换池 1 小时内流出 {1 - d['psm'] / p1:.0%}",
                               f"从 {fmt_usd(p1)} 降到 {fmt_usd(d['psm'])}。" + pool_txt + "可能是大户在撤离，看一下有没有坏消息。")
    h.append([now, d["psm"]])
    st["psm"] = [x for x in h if x[0] >= now - 2 * 3600]

    v = st.setdefault("vow", [])
    top = peak_since(v, now, 24 * 3600 + 600)
    if top is not None and top - d["vow"] >= VOW_DROP:
        # 只发一次：过了 24 小时高点会滚出去，按持续异常处理会误发"已恢复正常"
        events.append(("warn", f"Sky 盈余账户 24 小时内少了 {fmt_usd(top - d['vow'])}",
                       "可能是出现坏账，也可能是正在清算或正常划款。让 Claude 查清原因；确认是坏账就换回 USDC。", link))
        v.clear()
    v.append([now, d["vow"]])
    st["vow"] = [x for x in v if x[0] >= now - 26 * 3600]

    fee0, ssr0 = st.get("fee"), st.get("ssr")
    if fee0 is not None and not d["halted"] and abs(d["fee"] - fee0) > 1e-9:
        events.append(("warn" if d["fee"] > fee0 else "info", f"USDS 换 USDC 的费率变成 {d['fee']:.2%}",
                       f"之前是 {fee0:.2%}。", link))
    if not d["halted"]:
        st["fee"] = d["fee"]
    if ssr0 is not None and abs(d["ssr"] - ssr0) >= 0.0001:
        events.append(("info", f"sUSDS 利率从 {ssr0:.2%} {'降' if d['ssr'] < ssr0 else '升'}到 {d['ssr']:.2%}",
                       "这是 Sky 治理定的利率，不随存款多少自动变。", link))
    st["ssr"] = d["ssr"]
    apy = res.get("aave", {}).get("apy")
    if apy is not None:
        gap = apy - d["ssr"]
        if gap < SSR_GAP:
            st["low"] = None
        else:
            low = st.get("low") or {"since": now, "sent": False}
            if not low["sent"] and now - low["since"] >= SSR_GAP_HOURS * 3600:
                events.append(("info", f"sUSDS 利率已经连续 {SSR_GAP_HOURS} 小时明显低于 Aave",
                               f"现在 sUSDS {d['ssr']:.2%}，Aave {apy:.2%}。如果只是为了分散可以不动。", link))
                low["sent"] = True
            st["low"] = low
    status = "，兑换已暂停" if d["halted"] else "，兑换池被冻结" if d["frozen"] else f"，兑换费 {d['fee']:.2%}"
    return active, events, (f"Sky sUSDS：利率 {d['ssr']:.2%}，USDS {d['price']:.4f}，兑换池 {fmt_usd(d['psm'])}"
                            f"（占流通量 {share:.0%}）{status}")


def evaluate_usdc_admin(d, err, state, now):
    """USDC 合约的暂停和管理权限。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events = {}, []
    fails = state.setdefault("fail", {})
    st = state.setdefault("usdc_admin", {})
    if err:
        fails["usdcadmin"] = fails.get("usdcadmin", 0) + 1
        print("USDC 合约读取失败：", err)
        if st.get("paused"):   # 读不到时保留"已暂停"，免得误发"已恢复正常"
            active["paused:usdcadmin"] = USDC_PAUSED
        if fails["usdcadmin"] >= USDC_ADMIN_FAIL_LIMIT:
            active["data:usdcadmin"] = ("warn", "USDC 合约监视读取失败",
                                        f"已经 {fails['usdcadmin'] // 6} 小时读不到以太坊节点，"
                                        "USDC 被暂停、被升级、换管理员的提醒暂时失效。")
        return active, events, "USDC 合约：读取失败"
    fails["usdcadmin"] = 0
    roles = st.setdefault("roles", dict(USDC_KNOWN))
    link = f"https://etherscan.io/address/{USDC}"
    for k, name in USDC_ROLE_NAMES.items():
        new, old = d[k], roles.get(k, USDC_KNOWN[k])
        if new == old:
            continue
        if k == "impl":
            events.append(("warn", "USDC 合约的代码被升级了",
                           f"以太坊上 USDC 的实现合约从 {short(old)} 换成了 {short(new)}，Circle 平时几年才升级一次。"
                           "两种可能：Circle 正常升级或在做抗量子迁移；或者升级权限被盗——这把钥匙在一个公钥已公开的普通账户里，"
                           "椭圆曲线被攻破时它是最值钱的目标。打开 Claude 核实 Circle 有没有公告、新合约在 Etherscan 上有没有公开源码。"
                           "核实前资金不动，也不要在 DEX 上低价卖 USDC 或存款凭证。",
                           f"https://etherscan.io/address/{new}#code"))
        elif k in ("admin", "owner"):
            events.append(("warn", f"USDC 的{name}换了",
                           f"{short(old)} → {short(new)}（新地址：{addr_kind(new)}）。"
                           "换到合约，或换到从没发过交易的新地址，多半是 Circle 在保护这把钥匙（好信号，可能是抗量子迁移的第一步）；"
                           "如果 Circle 没有公告，又同时出现合约升级或暂停，就要当作可能被盗。打开 Claude 核实，核实前资金不动。",
                           link))
        else:
            events.append(("info", f"USDC 的{name}换了",
                           f"{short(old)} → {short(new)}（新地址：{addr_kind(new)}）。一般是 Circle 的日常调整；"
                           "如果几个管理角色在几天内一起换，可能是在做抗量子迁移，值得让 Claude 看一下。", link))
        roles[k] = new
    pn = st.setdefault("pauser_nonce", {"addr": USDC_KNOWN["pauser"], "n": USDC_PAUSER_NONCE})
    if pn["addr"] == d["pauser"] and d["pauser_nonce"] > pn["n"] and not d["paused"]:
        events.append(("info", "USDC 的暂停键发出了交易",
                       f"暂停键 {short(d['pauser'])} 以前发过 {pn['n']} 笔交易，现在是 {d['pauser_nonce']} 笔，"
                       "但 USDC 没有处于暂停状态。可能是 Circle 暂停后马上又恢复了，也可能在测试或换钥匙；"
                       "这把钥匙的公钥从此公开。打开 Claude 看一下这笔交易。",
                       f"https://etherscan.io/address/{d['pauser']}"))
    st["pauser_nonce"] = {"addr": d["pauser"], "n": d["pauser_nonce"]}
    st["paused"] = d["paused"]
    if d["paused"]:
        active["paused:usdcadmin"] = USDC_PAUSED
    changed = [USDC_ROLE_NAMES[k] for k in USDC_ROLE_NAMES if d[k] != USDC_KNOWN[k]]
    role_txt = "升级权限、代码和各管理角色和 12/05 一样" if not changed else "和 12/05 相比换过：" + "、".join(changed)
    pz_txt = "暂停键还没用过" if d["pauser_nonce"] == 0 else f"暂停键发过 {d['pauser_nonce']} 笔交易"
    return active, events, f"USDC 合约：{'已被暂停' if d['paused'] else '没暂停'}，{role_txt}，{pz_txt}"


USDC_MINT_ADVICE = ("打开 Claude 核实：Circle 有没有公告、相关地址是谁。核实前资金不动，也不要在 DEX 上低价卖 USDC 或存款凭证；"
                    "如果同时出现 USDC 价格下跌、被暂停或换管理员，按稳定币危机演练处理，原因是椭圆曲线被攻破时按红灯预案（不换 BTC）。")


def sp(name):   # 名字以英文结尾时，后面接中文要空一格
    return " " if name[-1].isascii() else ""


def evaluate_usdc_mint(d, err, state, now):
    """USDC 铸币权和异常铸币。返回 (持续性异常, 一次性事件, 摘要一行)。"""
    active, events = {}, []
    fails = state.setdefault("fail", {})
    st = state.setdefault("usdc_mint", {})
    if err:
        fails["usdcmint"] = fails.get("usdcmint", 0) + 1
        print("USDC 铸币读取失败：", err)
        if fails["usdcmint"] >= USDC_ADMIN_FAIL_LIMIT:
            active["data:usdcmint"] = ("warn", "USDC 铸币监视读取失败",
                                       f"已经 {fails['usdcmint'] // 6} 小时读不到以太坊节点的铸币记录，"
                                       "新增铸币地址、额度异常、来路不明的铸币这几项提醒暂时失效。")
        return active, events, "USDC 铸币：读取失败"
    fails["usdcmint"] = 0
    st["last"] = d["to"]
    allow_seen = st.setdefault("allow", {})   # 基线以外拿到额度的地址 → 报过的最高额度
    zero_seen = st.setdefault("zero", [])     # 基线以外新增的、只能销毁的地址（报过了）
    tally = st.setdefault("tally", {})        # 来路不明的铸币累计金额（按铸币地址或接收地址）
    cool = st.setdefault("cool", {})          # 额度超上限、单笔超上限：上次报的时间
    minted, runs, new0, removed, big = 0.0, {}, [], [], []

    def add(key, amt, tx):   # 同一轮里同一件事合并成一条
        r = runs.setdefault(key, [0.0, 0, 0.0, tx])
        r[0] += amt
        r[1] += 1
        r[2] = max(r[2], amt)

    for _blk, _idx, tx, topics, data in d["logs"]:
        kind = USDC_MINT_TOPICS.get(topics[0])
        m = "0x" + topics[1][-40:]
        name, single, cap = USDC_MINTERS.get(m, (None, None, None))
        if kind == "mint":
            amt = int(data, 16) / 1e6
            dst = "0x" + topics[2][-40:]
            minted += amt
            if name is None:
                add(("stranger", m), amt, tx)
            elif m == USDC_MAIN_MINTER and dst not in USDC_BURNERS and dst not in USDC_MINTERS:
                add(("outsider", dst), amt, tx)
            elif single and amt > single:
                add(("oversize", m), amt, tx)
            elif amt >= USDC_MINT_BIG:
                big.append((name, amt, tx))
        elif kind == "conf":
            allow = int(data, 16) / 1e6
            if name:
                if allow > cap and now - cool.get("cap:" + m, 0) >= 7 * 86400:
                    cool["cap:" + m] = now
                    events.append(("warn", f"{name}{sp(name)}的 USDC 铸币额度调到了历史最高以上",
                                   f"{name}（{short(m)}）的铸币额度调到了 {fmt_usd(allow)}，12/05 记下的上限是 {fmt_usd(cap)}。"
                                   "Circle 业务量暴增时会调高额度；如果市场平静、Circle 也没有公告，可能是铸币管理员的钥匙被盗。"
                                   + USDC_MINT_ADVICE, f"https://etherscan.io/tx/{tx}"))
            elif allow == 0:
                if m not in USDC_BURNERS and m not in zero_seen and m not in allow_seen:
                    zero_seen.append(m)
                    new0.append(m)
            elif m not in allow_seen or allow >= USDC_MINT_BIG > allow_seen[m]:
                if m in allow_seen:
                    title = "新增的 USDC 铸币地址额度调到了 10 亿以上"
                elif m in USDC_BURNERS or m in zero_seen:
                    title = "一个原本只能销毁的地址拿到了 USDC 铸币额度"
                else:
                    title = "USDC 新增了一个铸币地址"
                events.append(("crit" if allow >= USDC_MINT_BIG else "warn", title,
                               f"{short(m)}（{addr_kind(m)}）拿到了 {fmt_usd(allow)}的铸币额度，它不在 12/05 记下的 6 个铸币地址里。"
                               "铸币额度由铸币管理合约分配，它的管理员是公钥已公开的普通账户。"
                               "Circle 上新产品时也会加铸币地址，一般是合约、额度从小开始、官网有说明；"
                               "如果是普通账户、额度很大、Circle 没有公告，就可能是铸币管理员的钥匙被盗。" + USDC_MINT_ADVICE,
                               f"https://etherscan.io/tx/{tx}"))
                allow_seen[m] = max(allow_seen.get(m, 0), allow)
        elif kind == "rem":
            removed.append(name or short(m))

    for (kind, a), (amt, n, mx, tx) in runs.items():
        url = f"https://etherscan.io/tx/{tx}"
        if kind == "oversize":
            name, single, _ = USDC_MINTERS[a]
            if now - cool.get("one:" + a, 0) >= 86400:
                cool["one:" + a] = now
                events.append(("warn", f"{name}{sp(name)}单笔铸的 USDC 超过平时上限",
                               f"{name}（{short(a)}）这一轮有 {n} 笔铸币超过 {fmt_usd(single)}，最大一笔 {fmt_usd(mx)}。"
                               "可能是 Circle 调高了上限，也可能是签名钥匙被盗、伪造了跨链消息（这些签名同样用椭圆曲线）。"
                               + USDC_MINT_ADVICE, url))
            continue
        key = f"{kind}:{a}"
        before = tally.get(key, 0.0)
        tally[key] = before + amt
        if before and not before < USDC_MINT_CRIT <= before + amt:
            continue   # 报过了，累计也没有跨过 1 亿，不重复报
        lvl = "crit" if before + amt >= USDC_MINT_CRIT else "warn"
        if kind == "stranger":
            title = "一个不在名单里的地址铸出了 USDC" if not before else "不在名单里的地址累计铸了 1 亿以上 USDC"
            body = (f"{short(a)}（{addr_kind(a)}）这一轮铸了 {fmt_usd(amt)}，累计 {fmt_usd(before + amt)}。"
                    "它不在 12/05 记下的 6 个铸币地址里，可能是 Circle 新上线的产品，也可能是铸币权被盗。")
        else:
            title = "Circle 主铸币账户把 USDC 铸给了外部地址" if not before else "主铸币账户给外部地址累计铸了 1 亿以上 USDC"
            body = (f"主铸币账户 {short(USDC_MAIN_MINTER)} 给 {short(a)}（{addr_kind(a)}）铸了 {fmt_usd(amt)}，"
                    f"累计 {fmt_usd(before + amt)}。抽查过去一年，它只把币铸给 Circle 自己的 26 个收币地址。"
                    "这个账户是公钥已公开的普通账户，椭圆曲线被攻破时可能被冒用；也可能是 Circle 改了流程（例如直接铸给大客户）。")
        events.append((lvl, title, body + USDC_MINT_ADVICE, url))
    for name, amt, tx in big:
        events.append(("info", f"Circle 一次铸了 {fmt_usd(amt)} USDC",
                       f"{name}{sp(name)}一次铸了 {fmt_usd(amt)}，单笔 10 亿以上很少见。铸币地址是已知的，多半是大客户入金或市场需求大增，"
                       "一般不用处理；如果同时出现别的 USDC 异常，再让 Claude 看。", f"https://etherscan.io/tx/{tx}"))
    if new0:
        events.append(("info", "USDC 新增了只能销毁的地址",
                       f"新增 {len(new0)} 个额度为 0 的铸币资格地址（{'、'.join(short(a) for a in new0)}）。"
                       "Circle 一般几个月加一批，用来收币和销毁，本身不能铸币；之后它们如果拿到铸币额度，会再提醒。",
                       f"https://etherscan.io/token/{USDC}"))
    if removed:
        events.append(("info", "USDC 撤销了铸币地址",
                       f"被撤销的：{'、'.join(removed)}。撤销本身不会让 USDC 变多，一般是 Circle 停用旧合约或旧账户，不用处理。",
                       f"https://etherscan.io/token/{USDC}"))
    hist = [h for h in st.get("hist", []) if h[0] > now - 86400] + [[now, round(minted)]]
    st["hist"] = hist
    who = ("有额度的铸币地址还是 12/05 那 6 个" if not allow_seen
           else f"有额度的铸币地址比 12/05 多了 {len(allow_seen)} 个")
    gap = f"（机器人停太久，跳过了 {d['skipped']} 个区块）" if d["skipped"] else ""
    return active, events, f"USDC 铸币：近 24 小时铸了 {fmt_usd(sum(h[1] for h in hist))}，{who}{gap}"


def summary(res, errs):
    lines = []
    for key, name in POOL_NAMES.items():
        if key in errs:
            lines.append(f"{name}：读取失败")
            continue
        d = res[key]
        ratio = d["liq"] / d["tvl"] if d["tvl"] else 0
        line = f"{name}：存款 {fmt_usd(d['tvl'])}，可取 {ratio:.0%}"
        if d.get("liq_force") is not None and d["tvl"]:
            line += f"（{fmt_usd(d['liq'])}；强制取款 {d['liq_force'] / d['tvl']:.0%}）"
        if d.get("util") is not None and d.get("kink"):
            line += f"，利用率 {d['util']:.0%}（拐点 {d['kink']:.0%}）"
        if d.get("apy") is not None:
            line += f"，存款利率 {d['apy']:.2%}"
        lines.append(line)
    if "stable" in res:
        st = res["stable"]
        lines.append(f"USDC {st['usdc']:.4f} · USDT {st['usdt']:.4f}（美元）")
    if "usde" in errs:
        lines.append("USDe：读取失败")
    elif "usde" in res:
        lines.append(f"USDe：Curve 价格 {res['usde']['price']:.4f}，Aave 抵押 {fmt_usd(res['usde']['coll'])}")
    return "\n".join(lines)


# ---------- 推送 ----------
def bark_key():
    raw = os.environ.get("BARK_KEY", "").strip()
    if "/" in raw:  # 用户可能直接粘贴了 https://api.day.app/xxxx/ 这样的地址
        parts = [p for p in raw.split("/") if p and "." not in p and p not in ("https:", "http:")]
        raw = parts[0] if parts else ""
    return raw


def redact(text, key):
    text = str(text)
    if key:
        text = text.replace(key, "***")
    return text[:200]


def push(level, title, body, dry, url=PAGE):
    bark_level = {"crit": "critical", "warn": "timeSensitive", "info": "active", "quiet": "passive"}[level]
    tag = {"crit": "【紧急】", "warn": "【注意】", "info": "", "quiet": ""}[level]
    print(f"[推送 {level}] {tag}{title}\n  {body.replace(chr(10), chr(10) + '  ')}")
    if dry:
        return
    payload = {"device_key": bark_key(), "title": tag + title, "body": body,
               "group": "盯链机器人", "url": url, "level": bark_level}
    if level == "crit":
        payload.update({"sound": "alarm", "volume": 8})
    for attempt in range(3):
        try:
            r = post_json("https://api.day.app/push", payload)
            if r.get("code") == 200:
                return
            print("  Bark 返回：", redact(r.get("message", ""), payload["device_key"]))
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("message", "")
            except Exception:
                msg = ""
            # 日志是公开的，Bark 的报错里会带上密钥，必须先抹掉
            print(f"  Bark 发送失败：HTTP {e.code} {redact(msg, payload['device_key'])}；密钥长度 {len(payload['device_key'])}")
        except Exception as e:
            print("  Bark 发送失败：", type(e).__name__)
        time.sleep(2)


# ---------- 主流程 ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="watch-state.json")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发推送")
    ap.add_argument("--test", action="store_true", help="发一条测试推送")
    ap.add_argument("--test-level", choices=["info", "warn", "crit"], default="info",
                    help="测试推送的级别：info 普通 / warn 时效性 / crit 重要警告（无视静音）")
    args = ap.parse_args()

    if not args.dry_run and not bark_key():
        print("没有设置 BARK_KEY，请在仓库 Settings → Secrets and variables → Actions 里添加。")
        sys.exit(1)

    try:
        with open(args.state, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    first_run = not state

    now = int(time.time())
    res, errs = read_all()
    active, events = evaluate(res, errs, state, now)
    aave_before = dict(state.get("whale", {}).get("last", {}))   # 要在下一行更新之前取
    w_active, w_events, w_line = evaluate_whales(res, errs, state)
    active.update(w_active)
    events += w_events
    t_active, t_events, t_line = evaluate_terms(res, errs, state)
    active.update(t_active)
    events += t_events
    s_active, s_events, s_line = evaluate_sky(res, errs, state, now)
    active.update(s_active)
    events += s_events
    sw_active, sw_events, sw_line = evaluate_sky_whales(res, errs, state, aave_before)
    active.update(sw_active)
    events += sw_events
    mkt, merrs = read_market()
    m_active, m_events, m_line = evaluate_market(mkt, merrs, state, now)
    active.update(m_active)
    events += m_events
    try:
        can, cerr = read_canary(now), None
    except Exception as e:
        can, cerr = None, str(e)[:200]
        print("量子金丝雀读取失败：", cerr)
    c_active, c_events, c_line = evaluate_canary(can, cerr, state, now)
    active.update(c_active)
    events += c_events
    if now - state.get("nist", {}).get("last", 0) >= NIST_EVERY:
        ndata, nerrs = read_nist()
    else:
        ndata, nerrs = None, {}
    n_active, n_events, n_line = evaluate_nist(ndata, nerrs, state, now)
    active.update(n_active)
    events += n_events
    try:
        ua, uerr = read_usdc_admin(), None
    except Exception as e:
        ua, uerr = None, str(e)[:200]
    u_active, u_events, u_line = evaluate_usdc_admin(ua, uerr, state, now)
    active.update(u_active)
    events += u_events
    try:
        um, umerr = read_usdc_mint(state.get("usdc_mint", {}).get("last")), None
    except Exception as e:
        um, umerr = None, str(e)[:200]
    um_active, um_events, um_line = evaluate_usdc_mint(um, umerr, state, now)
    active.update(um_active)
    events += um_events
    text = summary(res, errs) + "\n" + w_line + "\n" + t_line + "\n" + s_line + "\n" + sw_line + "\n" + m_line + "\n" + c_line + "\n" + n_line + "\n" + u_line + "\n" + um_line
    print(text)

    if args.test and args.test_level != "info":
        push(args.test_level, "测试推送（不是真实报警）",
             "这是一条测试，用来确认这个级别的通知会不会响铃和弹出。\n" + text, args.dry_run)
    elif args.test or first_run:
        push("info", "盯链机器人已连接" if first_run else "测试推送",
             "每 10 分钟检查一次 4 个 USDC 池子（含利用率拐点和利率突变）、USDC/USDT/USDe 价格、Compound 提案、"
             "标普 500 / QQQ / 比特币的买入档位，以及量子金丝雀（公钥公开的比特币谜题地址、2009–2010 年老币有没有被转出，以太坊上没人有私钥的地址有没有发出交易），"
             "以及 NIST 有没有发布新的密码淘汰时间表、以太坊上的 USDC 合约有没有被暂停、换管理员、新增铸币地址或异常铸币，还有两个大户在 Aave 和 sUSDS 有没有大额进出、Morpho 金库有没有把钱放进定期借贷、Sky 的 sUSDS 能不能正常换回 USDC，有异常会推送到这里。\n"
             + text, args.dry_run)

    alerts = state.setdefault("alerts", {})
    for aid, (lvl, title, body) in active.items():
        prev = alerts.get(aid)
        due = (prev is None or LEVEL_RANK[lvl] > LEVEL_RANK[prev["level"]]
               or now - prev["sent"] >= REMIND[lvl])
        if due:
            push(lvl, title, body, args.dry_run)
            alerts[aid] = {"level": lvl, "sent": now, "title": title}
        elif LEVEL_RANK[lvl] < LEVEL_RANK[prev["level"]]:
            alerts[aid]["level"] = lvl
    for aid in [a for a in alerts if a not in active]:
        k = aid.split(":", 1)[1]
        pool = POOL_NAMES.get(k) or EXTRA_NAMES.get(k, "")
        keys = set(STABLE_FEEDS) if k == "stable" else {k}
        rest = [v[1] for a, v in active.items() if a.split(":", 1)[1] in keys]   # 同一个池子还没解除的报警
        if rest:
            what = "重新读到数据了" if aid.startswith("data:") else "解除了一项异常"
            push("info", f"{pool} {what}，但还有 {len(rest)} 项报警没解除",
                 f"已解除：{alerts[aid]['title']}。还没解除：{'；'.join(rest)}。", args.dry_run)
        else:
            push("info", f"{pool} 已恢复正常", f"之前的异常：{alerts[aid]['title']}。现在已经解除。", args.dry_run)
        del alerts[aid]
    for lvl, title, body, *url in events:   # 第 4 项（可选）是点开通知跳转的网址
        push(lvl, title, body, args.dry_run, *url)

    today = dt.datetime.now(HK)
    if (not first_run and today.hour >= HEARTBEAT_HOUR_HK
            and state.get("heartbeat") != today.strftime("%Y-%m-%d")):
        status = "目前没有异常。" if not alerts else f"有 {len(alerts)} 项异常仍未解除。"
        push("quiet", "盯链机器人运行正常", status + "\n" + text, args.dry_run)
        state["heartbeat"] = today.strftime("%Y-%m-%d")
    elif first_run:
        state["heartbeat"] = today.strftime("%Y-%m-%d") if today.hour >= HEARTBEAT_HOUR_HK else ""

    with open(args.state, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
