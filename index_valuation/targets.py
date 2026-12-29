"""Frozen research universe and public-market proxies."""

CSI_SECTORS = {
    # The established CSI 800 sector family is used because CSI publishes a
    # continuous 10-year rolling-PE history for it.  The newer All Share family
    # has a longer backcast price series but only about three years of PE data.
    "000928": {"sector": "能源", "total_return_code": "H00928", "etfrun_market": "SSE"},
    "000929": {"sector": "原材料", "total_return_code": "H00929", "etfrun_market": "SSE"},
    "000930": {"sector": "工业", "total_return_code": "H00930", "etfrun_market": "SSE"},
    "000931": {"sector": "可选消费", "total_return_code": "H00931", "etfrun_market": "CSI"},
    "000932": {"sector": "主要消费", "total_return_code": "H00932", "etfrun_market": "SSE"},
    "000933": {"sector": "医药卫生", "total_return_code": "H00933", "etfrun_market": "SSE"},
    "000934": {"sector": "金融地产", "total_return_code": "H00934", "etfrun_market": "SSE"},
    "000935": {"sector": "信息技术", "total_return_code": "H00935", "etfrun_market": "SSE"},
    "000936": {"sector": "通信服务", "total_return_code": "H00936", "etfrun_market": "SSE"},
    "000937": {"sector": "公用事业", "total_return_code": "H00937", "etfrun_market": "SSE"},
    "399965": {"sector": "房地产", "total_return_code": "H20025", "etfrun_market": "SZSE"},
}

CN_BROAD_INDICES = {
    "CN_CSI300": {
        "sector": "沪深300",
        "price_code": "000300",
        "total_return_code": "H00300",
    },
    "CN_CSI500": {
        "sector": "中证500",
        "price_code": "000905",
        "total_return_code": "H00905",
    },
    "CN_CSI1000": {
        "sector": "中证1000",
        "price_code": "000852",
        "total_return_code": "H00852",
    },
    "CN_STAR50": {
        "sector": "科创50",
        "price_code": "000688",
        "total_return_code": "000688CNY01",
    },
    "CN_CHINEXT": {
        "sector": "创业板指",
        "price_code": "399006",
        "etfrun_market": "SZSE",
        "wealth_proxy": "159915",
    },
}

# `total_return_symbol` is an investable, dividend-adjusted wealth proxy.  It is
# intentionally not presented as the official index total-return series.
US_INDICES = {
    "US_DJI": {
        "sector": "道琼斯工业平均指数",
        "price_symbol": "^DJI",
        "total_return_symbol": "DIA",
    },
    "US_SP500": {
        "sector": "标普500指数",
        "price_symbol": "^GSPC",
        "total_return_symbol": "SPY",
    },
    "US_NDX": {
        "sector": "纳斯达克100指数",
        "price_symbol": "^NDX",
        "total_return_symbol": "QQQ",
    },
}
