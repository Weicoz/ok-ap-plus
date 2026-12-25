"""按游戏角色和服装表导出队伍识别用的透明头像。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import warnings
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.char import BASE_CHAR_NAME
from src.combat.char_factory import CharFactory
from src.data.char_templates import BUILTIN_CHAR_PORTRAITS_DIR
from src.image.team_portraits import PLAYER_PORTRAIT_TEXTURE_SIZE, PORTRAIT_TEXTURE_SIZE
from tools.game_assets import TableArchive, UnityPyModule, configure_unitypy, decode_texture2d
from tools.game_cdn import GameResources, add_cdn_arguments

ROOT = "Assets/Arts/UI/Icon/HeroM/"
UI_ROOT = "Assets/ResourcesAssets/UI/"
MOD_ROOT = UI_ROOT + "Texture/Mod/"


def _components(unity: UnityPyModule, raw: bytes, kind: str = "MonoBehaviour") -> list[dict]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        env = unity.load(raw)
        return [obj.read_typetree() for obj in env.objects if obj.type.name == kind]


def _battle_photo(unity: UnityPyModule, raw: bytes) -> dict:
    (config,) = _components(unity, raw)
    (battle,) = [info for info in config["Infos"] if info["ModDataKey"] == "battleHeadUrl"]
    if not re.fullmatch(r"head\d+", battle["Name"]) or battle["RectSize"] != dict.fromkeys(
        ("x", "y"), PLAYER_PORTRAIT_TEXTURE_SIZE
    ):
        raise ValueError(f"主角战斗头像配置发生变化，请核对 {battle}")
    return battle


def _player_paths(battle: dict) -> list[str]:
    return [f"{MOD_ROOT}default_{sex}{battle['Name']}.png" for sex in ("female", "male")]


def inspect_player_capture(resources: GameResources) -> dict:
    """从定制页面、照片配置和队伍槽位读取当前版本的主角头像生成参数。"""
    unity = configure_unitypy()
    assets = resources.assets_by_prefix(UI_ROOT)

    def read(path: str) -> bytes:
        return resources.read_bundle(assets[UI_ROOT + path])

    (camera,) = _components(unity, read("Pages/MOD/Module/moduleAvatarCapture.prefab"), "Camera")
    battle = _battle_photo(unity, read("Pages/MOD/ModPhotoInfos.asset"))
    (hud,) = [
        item
        for item in _components(unity, read("CommonModules/cellHeroAvatar.prefab"))
        if "imgPlayer" in item.get("labels", [])
    ]
    binding = hud["bindConfigs"][hud["labels"].index("imgPlayer")]
    return {
        "source": resources.source,
        "player_ids": [row["heroid"] for row in resources.archive.get_table("player_avatar").rows],
        "capture": battle,
        "default_textures": {path: path in assets for path in _player_paths(battle)},
        "camera": {key: camera[key] for key in ("field of view", "m_ClearFlags", "m_BackGroundColor")},
        "imgPlayer": binding["binderType"],
    }


def _name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def portrait_sources(
    archive: TableArchive, assets: set[str], names: list[str], *, battle: dict | None = None
) -> dict[str, str]:
    """普通服装按 hero_clothing.hero 关联。主角取 ModPhotoInfos 指定的默认战斗照片。"""
    classes = {_name_key(name): name for name in names}
    if len(classes) != len(names) or "" in classes:
        raise ValueError("角色类名无法唯一对应游戏英文名")
    players = {row["heroid"] for row in archive.get_table("player_avatar").rows}
    heroes = {row["id"]: row for row in archive.get_table("hero").rows if row["isUsable"]}
    bindings = {}
    for hero_id, row in heroes.items():
        name = str(row["englishName"])
        bindings[hero_id] = classes.get(_name_key(name), BASE_CHAR_NAME)
        if bindings[hero_id] == BASE_CHAR_NAME:
            print(f"角色 {hero_id} {name} 尚未匹配到 src/char 类，暂用 {BASE_CHAR_NAME}", file=sys.stderr)

    sources = {}
    owners = {}
    for row in archive.get_table("hero_clothing").rows:
        hero_id = row["hero"]
        if hero_id not in heroes or hero_id in players:
            continue
        references = [*str(row["avatarTexture"]).split(","), str(row["icon"])]
        paths = {p.strip() for p in references if p.strip().startswith("UI/Icon/HeroM/")}
        if len(paths) != 1:
            raise ValueError(f"服装 {row['clothingid']} 的 HeroM 引用不唯一或缺失")
        path = "Assets/Arts/" + paths.pop()
        if path not in assets or not re.fullmatch(ROOT + r"[\w-]+\.png", path):
            raise ValueError(f"服装 {row['clothingid']} 的头像路径无效或清单缺失 {path}")
        filename = Path(path).with_suffix(".webp").name.casefold()
        if owners.setdefault(filename, (hero_id, path)) != (hero_id, path):
            raise ValueError(f"头像文件名冲突 {filename}")
        sources[path] = bindings[hero_id]
    if players:
        player_names = {bindings[hero_id] for hero_id in players}
        if battle is None or len(player_names) != 1:
            raise ValueError("请核对主角战斗头像配置和角色绑定")
        for path in _player_paths(battle):
            if path not in assets:
                raise ValueError(f"缺少主角默认战斗头像 {path}")
            sources[path] = next(iter(player_names))
    missing = heroes.keys() - players - {hero_id for hero_id, _ in owners.values()}
    if missing or not sources:
        raise ValueError(f"缺少可用角色头像 {missing}")
    return dict(sorted(sources.items()))


def _publish(output: Path, stage: Path, index: dict[str, str]) -> None:
    previous = output / "index.json"
    old = json.loads(previous.read_text(encoding="utf-8")) if previous.exists() else {}
    (stage / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    with ExitStack() as rollback:
        for name in [*index, "index.json"]:
            src, dest = stage / name, output / name
            if dest.is_file():
                if src.read_bytes() == dest.read_bytes():
                    continue
                backup = stage / (name + ".bak")
                backup.write_bytes(dest.read_bytes())
                rollback.callback(backup.replace, dest)
            else:
                rollback.callback(dest.unlink, missing_ok=True)
            src.replace(dest)
        for name in old.keys() - index.keys():
            if re.fullmatch(r"[\w-]+\.(?:png|webp)", name) and (output / name).is_file():
                (output / name).replace(stage / name)
                rollback.callback((stage / name).replace, output / name)
        rollback.pop_all()


def extract_char_portraits(resources: GameResources, output: Path) -> None:
    print(f"{resources.source} → {output}", flush=True)
    assets = resources.assets_by_prefix(ROOT)
    ui = resources.assets_by_prefix(UI_ROOT)
    assets.update((k, v) for k, v in ui.items() if k.startswith(MOD_ROOT))
    unity = configure_unitypy()
    battle = _battle_photo(unity, resources.read_bundle(ui[UI_ROOT + "Pages/MOD/ModPhotoInfos.asset"]))
    names = [spec.canonical_name for spec in CharFactory().characters]
    sources = portrait_sources(resources.archive, set(assets), names, battle=battle)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as tmp:
        stage = Path(tmp)
        index = {}
        for path, name in sources.items():
            file = stage / Path(path).with_suffix(".webp").name
            size = PLAYER_PORTRAIT_TEXTURE_SIZE if path.startswith(MOD_ROOT) else PORTRAIT_TEXTURE_SIZE
            with decode_texture2d(unity, resources.read_bundle(assets[path]), path) as image:
                if image.mode != "RGBA" or image.size != (size, size) or image.getchannel("A").getextrema() != (0, 255):
                    raise ValueError(f"无效的透明头像 {path} {image.mode} {image.size}")
                image.save(file, format="WEBP", lossless=True, exact=True, method=4)
                decoded = cv2.imdecode(np.fromfile(file, np.uint8), cv2.IMREAD_UNCHANGED)
                if decoded is None or not np.array_equal(decoded, cv2.cvtColor(np.asarray(image), cv2.COLOR_RGBA2BGRA)):
                    raise ValueError(f"头像无损校验失败 {path}")
            index[file.name] = name
        _publish(output, stage, index)
    print(f"已导出 {len(index)} 张无损头像，含星临者的默认战斗照片。")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_cdn_arguments(parser)
    parser.add_argument(
        "--inspect-player", action="store_true", help="只核对主角战斗头像拍摄配置和 HUD 绑定，不更新图片"
    )
    parser.add_argument("--output", type=Path, help="国服默认 assets/char_portraits，其他区服默认输出到版本缓存目录")
    args = parser.parse_args()
    resources = GameResources.from_args(args)
    if args.inspect_player:
        print(json.dumps(inspect_player_capture(resources), ensure_ascii=False, indent=2))
        return
    output = args.output or (
        BUILTIN_CHAR_PORTRAITS_DIR if args.server == "cn" else resources.directory / "char_portraits"
    )
    extract_char_portraits(resources, output)


if __name__ == "__main__":
    main()
