import re

from dataclasses import dataclass
from pathlib import Path
from typing import List


@dataclass
class Texture:
    path: Path
    filename: str
    components: list[int]
    hash: str
    dhash: str
    format: str
    prefix: str = ""
    suffix: str = ""


TEXTURE_NAME_PATTERN = re.compile(
    r"(?P<prefix>.*?)"
    r"(?<![a-z0-9_])c=(?P<component_ids>\d+(?:-\d+)*)"
    r"\s+f=(?P<format>[a-z0-9_]+)"
    r"\s+t=(?P<hash>[0-9a-f]{8})"
    r"\s+d=(?P<dhash>[0-9a-f]{16})"
    r"(?P<suffix>.*?)",
    re.IGNORECASE | re.DOTALL,
)


def parse_texture_filename(texture_path: Path) -> Texture | None:
    """Parse a texture filename, returning None if it doesn't match."""

    match = TEXTURE_NAME_PATTERN.fullmatch(texture_path.stem)
    if match is None:
        return None
    return Texture(
        path=texture_path,
        filename=texture_path.name,
        components=list(int(value) for value in match.group("component_ids").split("-")),
        hash=match.group("hash").lower(),
        dhash=match.group("dhash").lower(),
        format=match.group("format"),
        prefix=match.group("prefix").strip(),
        suffix=match.group("suffix").strip(),
    )


def get_textures(object_source_folder: Path, exclude_hashes: List[str], strict: bool = True):
    """Collect textures from the object sources folder.

    strict=True (dHash mode) requires the new `c= f= t= d=` filename format, since
    dhash is read from the filename. Other modes rely on ShaderTextureUsage.json, so
    strict=False skips textures with unknown/outdated names instead of failing.
    """
    textures = {}

    for texture_path in object_source_folder.iterdir():
        if not texture_path.suffix in (".dds", ".jpg"):
            continue

        texture = parse_texture_filename(texture_path)

        if texture is None:
            if strict:
                raise ValueError(f"Failed to parse texture filename `{texture_path.name}`")
            print(f"WARNING! Skipping texture with unknown or outdated name format `{texture_path.name}`")
            continue

        if exclude_hashes and texture.hash in exclude_hashes:
            continue

        textures[texture.hash] = texture

    return list(textures.values())
