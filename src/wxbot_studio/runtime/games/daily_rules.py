"""Explicit tarot commands adapted from the user-owned v3 parser."""

import re

_TRAIL = r"(?:吧|呀|啊|哦|噢|呗|嘛|了|啦|~|～|！|!|。|\.|，|,)*"
_POLITE = r"(?:帮我|给我|麻烦|请|我想|我要|我来|让我|看看|查查|测测|算算|来|求|想|要|看|查|测|算)*?"
_TAROT = re.compile(r"^" + _POLITE + r"(?:抽|抽个|抽张|抽一张|抽一个|来|来个|来张|来一张|求个|看|看看)?"
    + r"(?:塔罗牌|塔罗|签)(?:一下|一把|一张|一个)?" + _TRAIL + r"$")


def parse(text):
    return bool(_TAROT.fullmatch(re.sub(r"[\s\u2005\u00a0]+", "", str(text or ""))))
