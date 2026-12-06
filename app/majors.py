"""Protocols large enough to auto-include when a wallet holds their receipt token.

The slugs are DefiLlama `project` names. A token is added only when its address
matches one of those pools exactly. Display names are what the dashboard and
the exploit watch use.
"""
from __future__ import annotations

# DefiLlama project slug -> name shown in the app.
LLAMA_PROJECTS = {
    "morpho-blue": "Morpho",
    "morpho-v1": "Morpho",
    "morpho": "Morpho",
    "spark-savings": "Spark",
    "sparklend": "Spark",
    "sky-lending": "Sky",
    "ethena-usde": "Ethena",
    "ethena": "Ethena",
    "pendle": "Pendle",
    "euler-v2": "Euler",
    "euler": "Euler",
    "rocket-pool": "Rocket Pool",
    "curve-dex": "Curve",
    "curve-llamalend": "Curve",
    "convex-finance": "Convex",
    "kelp-dao": "Kelp",
    "kelp": "Kelp",
    "renzo": "Renzo",
    "eigenlayer": "EigenLayer",
    "compound-v3": "Compound",
    "compound-v2": "Compound",
    "fluid-lending": "Fluid",
    "lido": "Lido",
    "ether.fi": "Ether.fi",
    "ether.fi-stake": "Ether.fi",
    "ether.fi-liquid": "Ether.fi",
    "etherfi-liquid": "Ether.fi",
    "etherfi-staking": "Ether.fi",
    "yearn-finance": "Yearn",
    "yearn": "Yearn",
    "aave-v3": "Aave",
    "aave-v2": "Aave",
    "aave-v4": "Aave",
    "balancer-v2": "Balancer",
    "balancer-v3": "Balancer",
    "uniswap-v3": "Uniswap",
    "uniswap-v2": "Uniswap",
}

# Name on a position -> words that identify it in a public incident headline.
DISPLAY_WORDS = {
    "Morpho": ("morpho",),
    "Spark": ("spark",),
    "Sky": ("sky",),
    "Ethena": ("ethena", "susde"),
    "Pendle": ("pendle",),
    "Euler": ("euler",),
    "Rocket Pool": ("rocket pool", "rocketpool"),
    "Curve": ("curve",),
    "Convex": ("convex",),
    "Kelp": ("kelp",),
    "Renzo": ("renzo",),
    "EigenLayer": ("eigenlayer", "eigen layer"),
    "Compound": ("compound",),
    "Fluid": ("fluid",),
    "Lido": ("lido",),
    "Ether.fi": ("ether.fi", "etherfi", "ether fi"),
    "Yearn": ("yearn",),
    "Aave": ("aave",),
    "Balancer": ("balancer",),
    "Uniswap": ("uniswap",),
}

# Chain label on a DefiLlama pool -> chain id used by this app.
LLAMA_CHAINS = {
    "ethereum": "ethereum",
    "eth": "ethereum",
    "bsc": "bsc",
    "binance": "bsc",
    "bnb": "bsc",
}


def llama_chain(label: str) -> str:
    return LLAMA_CHAINS.get(str(label or "").strip().lower(), "")
