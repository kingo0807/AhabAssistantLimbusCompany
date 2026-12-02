"""商店礼物索引：把 OCR 读到的货架名字映射到礼物条目和强度档位。

数据放在 `assets/config/shop/`：

- `gift_catalog.json` 447 条礼物的名字 / 体系 / 稀有度 / 售价（由知识库生成）
- `tier_labels.json`   手工维护的 S/A/B 档位（按体系分组，目前覆盖破裂/烧伤/震颤/沉沦）

为什么用名字而不是图标匹配：2026-11-23 在真实商店截图（1280x720）上拿已知配对
（四叶草→9056）做多尺度+平移搜索，最高相似度 0.381，随机对照 0.371 —— 等于没有信号。
但卡片上有中文名，OCR + 模糊匹配一步到位；实测 33 个真礼物里 30 个能命中（91%）。

匹配规则和 `aalc_shop_test/name_match.py` 一致：
精确 → 包含（含 0.85 下限）→ difflib 模糊（阈值 0.62）；
**1~2 个字的查询只认精确**，否则「皮」会撞上「剧毒外皮」拿到 0.85（实测）。
"""

from __future__ import annotations

import difflib
import json
import os

# 归一化时去掉的字符：标点、空白、间隔号
_STRIP = set(" \t\n·．.-—–_()（）[]【】『』「」:：,，。!！?？'\"")


def _normalize(text: str) -> str:
    return "".join(ch for ch in (text or "") if ch not in _STRIP)


class GiftIndex:
    """礼物名 → 条目 / 档位。"""

    def __init__(self, catalog_path: str, tier_path: str, threshold: float = 0.62):
        self.threshold = threshold
        with open(catalog_path, encoding="utf-8") as f:
            doc = json.load(f)
        self.gifts = doc.get("gifts", [])
        self._entries = [(g, _normalize(g.get("name", ""))) for g in self.gifts if g.get("name")]
        # gift id -> (档位, 该档位所在的体系)
        self._tier: dict[str, tuple[str, str]] = {}
        try:
            with open(tier_path, encoding="utf-8") as f:
                tiers = json.load(f)
            for system, ranks in (tiers.get("systems") or {}).items():
                for label, ids in ranks.items():
                    for gid in ids:
                        self._tier[str(gid)] = (label, system)
        except (OSError, ValueError):
            # 档位表缺失不影响名字匹配，只是拿不到 S/A/B
            pass

    def match(self, query: str, topk: int = 1) -> list[tuple[dict, float]]:
        """OCR 名字 → [(礼物, 分数)]，按分数降序。"""
        q = _normalize(query)
        if not q:
            return []

        exact = [(g, 1.0) for g, n in self._entries if n == q]
        if exact:
            return exact[:topk]

        # 1~2 个字的查询走包含/模糊会误配（实测「皮」→「剧毒外皮」0.85）
        if len(q) < 3:
            return []

        contains = []
        for g, n in self._entries:
            if q in n or n in q:
                ratio = difflib.SequenceMatcher(None, q, n).ratio()
                contains.append((g, max(0.85, ratio)))
        if contains:
            contains.sort(key=lambda x: -x[1])
            return contains[:topk]

        scored = [(g, difflib.SequenceMatcher(None, q, n).ratio()) for g, n in self._entries]
        scored.sort(key=lambda x: -x[1])
        return [(g, s) for g, s in scored[:topk] if s >= self.threshold]

    def label_of(self, gift: dict) -> str | None:
        """礼物档位 S/A/B（没有档位数据返回 None）。"""
        return self._tier.get(str(gift.get("id")), (None, None))[0]

    def system_of(self, gift: dict) -> str | None:
        """这个档位是在哪个体系的表里评的（泛用礼物可能出现在多个体系）。"""
        return self._tier.get(str(gift.get("id")), (None, None))[1]


_INDEX: GiftIndex | None = None


def default_index() -> GiftIndex | None:
    """按安装目录加载 `assets/config/shop/`；文件缺失返回 None（商店照常跑）。"""
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    base = os.path.join("assets", "config", "shop")
    catalog = os.path.join(base, "gift_catalog.json")
    tier = os.path.join(base, "tier_labels.json")
    if not os.path.isfile(catalog):
        return None
    _INDEX = GiftIndex(catalog, tier)
    return _INDEX
