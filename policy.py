"""What may pass. Anything not listed here is refused, including functions Futu adds later."""

# Native protocol: function numbers, for requests and pushes alike.
# Left out on purpose: all of 2xxx (accounts, orders, unlocking), 1005-1009 (user info,
# verification codes, test commands), and the watchlist and price alerts
# of the account (3019, 3213, 3214, 3220, 3221, 3222).
PROTO_IDS = frozenset([
    1001, 1002, 1003, 1004,          # connect, market state, notices, heartbeat
    *range(3001, 3016),              # subscribe, query and push live quotes
    3103, 3104, 3105,                # K-line history and its quota, rehab
    *range(3201, 3213),              # suspension, static info, snapshot, plates, options, flow
    *range(3215, 3220),              # filter, code change, IPO, futures, trading days
    *range(3223, 3264),              # market state, financials, research, screeners, search
    *range(3301, 3306),              # option statistics
])

# HTTP: methods of the SDK's quote context. Those that need a subscription are left out,
# because one HTTP request has no lasting connection to hold it.
METHODS = frozenset("""
    get_global_state get_market_state get_market_snapshot request_history_kline
    get_history_kl_quota request_trading_days get_stock_basicinfo get_rehab
    get_capital_flow get_capital_distribution get_plate_list get_plate_stock get_owner_plate
    get_referencestock_list get_future_info get_ipo_list
    get_option_expiration_date get_option_chain
""".split())
