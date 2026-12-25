"""oddsarb —— 只读赔率套利计算器。

包的公开接口：
    calc     纯算法（去水 / EV / 凯利 / 套利保证金）
    models   数据模型
    matcher  赛事与盘口匹配
    engine   轮询 + 撮合 + 机会计算
    config   配置读写
    sources  数据源适配器（mock / file / doowhite / pinnacle）
    web      FastAPI 面板
"""

__version__ = "0.2.0"
