"""读取 tools/sync_game_text.py 校验的三服奇波进化关系。"""

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path


@dataclass(frozen=True)
class Evolution:
    pet_id: int
    name: str
    next_id: int
    next_name: str
    material_id: int
    material: str
    amount: int


@cache
def _evolutions() -> dict[str, Evolution | None]:
    index: dict[str, Evolution | None] = {}
    root = Path(__file__).resolve().parents[2] / "assets" / "kibo"
    for server in ("cn", "jp", "tw"):
        rows = json.loads((root / f"evolutions_{server}.json").read_bytes())
        for pet_id, row in rows.items():
            step = Evolution(int(pet_id), *row)
            # 同名但对应不同客户端数据时，不猜测所在区服。
            previous = index.setdefault(step.name, step)
            if previous is None or (previous.pet_id, previous.next_id, previous.material_id, previous.amount) != (
                step.pet_id,
                step.next_id,
                step.material_id,
                step.amount,
            ):
                index[step.name] = None
    return index


def evolution_for(name: str) -> Evolution | None:
    return _evolutions().get(name)
