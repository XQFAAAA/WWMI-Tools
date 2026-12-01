import re

import numpy

from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field

from ..addon.exceptions import ConfigError
from ..migoto_io.data_model.byte_buffer import AbstractSemantic, BufferSemantic, BufferLayout, Semantic, NumpyBuffer
from ..migoto_io.data_model.dxgi_format import DXGIFormat

from ..extract_frame_data.metadata_format import ExtractedObject


# Extra bones are addressed by the merged skeleton buffer, which holds up to 1024 bones
BONE_INDEX_LIMIT = 1024

# Bone name formats understood by the module:
#   `<index>`            - original game bone
#   `<index> copy <src>` - extra bone that copies local rotation of `<src>` bone
BONE_NAME_PATTERN = re.compile(r'^\s*(\d+)\s*(?:copy\s*(\d+))?\s*$', re.IGNORECASE)

# Value that marks missing parent / missing copy source in the exported buffers
NO_BONE = 0xFFFF


def parse_bone_name(name: str) -> Optional[Tuple[int, Optional[int]]]:
    """Parses bone name to `(index, copy source)` pair, or None for non-indexed bones (i.e. `Root`)."""
    match = BONE_NAME_PATTERN.match(name)
    if match is None:
        return None
    index = int(match.group(1))
    source = int(match.group(2)) if match.group(2) is not None else None
    return index, source


@dataclass
class BoneCopyEntry:
    index: int
    source: Optional[int]
    name: str
    # Index of the bone that provides the local space of this bone. Unlike the original game bones,
    # it can be another extra bone (i.e. a copied ribbon chain attached to another bone), in which
    # case the extra bones are processed in parent-to-child order
    parent: int = NO_BONE


@dataclass
class BoneCopyData:
    original_bone_count: int = 0
    entries: List[BoneCopyEntry] = field(default_factory=list)
    # BoneCopy.buf is split into blocks of `block_size` entries, every block holds one bone chain
    block_size: int = 0
    block_count: int = 0

    @property
    def count(self) -> int:
        return len(self.entries)


def get_original_bone_count(extracted_object: ExtractedObject) -> int:
    """Number of bones of the original skeleton, as seen by the merged skeleton of the mod.

    Every Component gets its own slice of the merged skeleton (vg_offset/vg_count), so the
    total amount of merged VGs is the amount of bones the game skeleton buffer provides.
    """
    return sum([component.vg_count for component in extracted_object.components])


def get_bone_index(bone) -> Optional[int]:
    """Bone index stored in the bone name, or None for non-indexed bones (i.e. `Root`)."""
    if bone is None:
        return None
    parsed = parse_bone_name(bone.name)
    if parsed is None:
        return None
    return parsed[0]


def get_bone_parent(bone) -> int:
    """Index of the bone parent, NO_BONE for non-indexed parents (i.e. `Root`) and for root bones."""
    parent_index = get_bone_index(bone.parent)
    if parent_index is None or parent_index >= BONE_INDEX_LIMIT:
        return NO_BONE
    return parent_index


def verify_copy_bone(entry: BoneCopyEntry, bones: Dict[int, BoneCopyEntry], original_bone_count: int):
    """Copied bone takes the global rotation of its source bone, so the source must be an original bone."""
    if entry.source not in bones:
        raise ConfigError('bone_copy_armature',
                          f'骨骼 `{entry.name}` 复制自 {entry.source}，但骨架中找不到该索引的骨骼')

    if entry.source >= original_bone_count:
        raise ConfigError('bone_copy_armature',
                          f'骨骼 `{entry.name}` 复制自 {entry.source}，但复制源超出原骨架范围 0-{original_bone_count - 1}\n'
                          f'复制源必须是原骨架中真实存在的骨骼')


def collect_bones(armature, original_bone_count: int) -> Dict[int, BoneCopyEntry]:
    """Maps bone index to its collection entry, validating names, limits, duplicates and parents."""
    bones: Dict[int, BoneCopyEntry] = {}
    bone_objects: Dict[int, object] = {}

    for bone in armature.data.bones:
        parsed = parse_bone_name(bone.name)
        if parsed is None:
            continue

        index, source = parsed
        if index >= BONE_INDEX_LIMIT:
            raise ConfigError('bone_copy_armature', f'骨骼索引 {index} 超出上限 0-{BONE_INDEX_LIMIT - 1}（骨骼 `{bone.name}`）')

        if index in bones:
            raise ConfigError('bone_copy_armature',
                              f'骨骼索引 {index} 重复：`{bones[index].name}` 与 `{bone.name}`\n'
                              f'骨骼名称中的数字必须是唯一的索引号')

        if index < original_bone_count and source is not None:
            raise ConfigError('bone_copy_armature',
                              f'骨骼 `{bone.name}` 的索引 {index} 位于原骨架范围 0-{original_bone_count - 1} 内，不能作为复制骨骼\n'
                              f'复制骨骼的索引必须大于等于 {original_bone_count}')

        bones[index] = BoneCopyEntry(index=index, source=source, name=bone.name)
        bone_objects[index] = bone

    if len(bones) == 0:
        raise ConfigError('bone_copy_armature', '指定的骨架对象中找不到符合命名规则的骨骼（`553` 或 `553 copy 67`）')

    for index, entry in bones.items():
        if entry.source is not None:
            verify_copy_bone(entry, bones, original_bone_count)
        entry.parent = get_bone_parent(bone_objects[index])

    return bones


def sort_entries_by_parent(entries: List[BoneCopyEntry]) -> List[BoneCopyEntry]:
    """Orders extra bones so a bone is always listed after its parent."""
    entries_by_index = {entry.index: entry for entry in entries}
    depths: Dict[int, int] = {}

    def get_depth(entry: BoneCopyEntry) -> int:
        if entry.index in depths:
            return depths[entry.index]
        parent = entries_by_index.get(entry.parent)
        depth = 0 if parent is None else get_depth(parent) + 1
        depths[entry.index] = depth
        return depth

    return sorted(entries, key=get_depth)


def group_entries_by_chain(entries: List[BoneCopyEntry]) -> List[List[BoneCopyEntry]]:
    """Groups extra bones into bone chains, members of a chain are ordered parent first.

    Chains are the maximal sets of bones connected by the parent relation (a copied bone can be
    parented to another extra bone). Compute shader has no way to order threads within a dispatch,
    but chains are independent from each other, so every chain can be processed by its own thread.
    """
    entries_by_index = {entry.index: entry for entry in entries}
    chains: Dict[int, List[BoneCopyEntry]] = {}

    for entry in entries:
        root = entry
        while root.parent in entries_by_index:
            root = entries_by_index[root.parent]
        chains.setdefault(root.index, []).append(entry)

    return [sort_entries_by_parent(chain) for chain in chains.values()]


def get_next_power_of_two(value: int) -> int:
    return 1 << (value - 1).bit_length()


def get_bone_offset(armature, bone, source_bone, mesh_scale: float) -> numpy.ndarray:
    """Offset from the copy source bone head to the bone head, in the units of the exported mesh.

    The game skeleton buffer holds deformation matrices (`global * inverseBind`), so moving a bone in
    edit mode means conjugating the deformation of its copy source with this offset:
    `deformation = translate(offset) * source deformation * translate(-offset)`.
    """
    offset = numpy.array(bone.head_local, dtype=numpy.float64) - numpy.array(source_bone.head_local, dtype=numpy.float64)
    return offset * mesh_scale


def build_bone_buffers(
        extracted_object: ExtractedObject,
        armature,
        mesh_scale: float,
) -> Tuple[Dict[str, NumpyBuffer], BoneCopyData]:
    """Builds BonePosition / BoneParent / BoneCopy buffers from the given skeleton object.

    The game skeleton buffer holds deformation matrices (`global * inverseBind`), i.e. `vertex' =
    matrix * vertex` of the bind pose, and the matrix is identity when the skeleton is at bind pose.
    An extra bone repeats the deformation of its copy source around its own position, which places
    the swing origin at the bone position without changing the swing amplitude (in Blender terms:
    the bone chain is moved in edit mode, not in pose mode).

    BonePosition (R32G32B32_FLOAT): offset from the copy source bone head to the bone head, indexed
                                    by bone index, used to conjugate the source deformation.
    BoneParent   (R32_UINT):        index of the bone that provides the local space of a bone without
                                    a copy source (it repeats the parent deformation). Unlike the
                                    original skeleton it can point to another extra bone, so extra bones
                                    of a copied chain are computed in parent-to-child order.
                                    0xFFFF for non-indexed root bones.
    BoneCopy     (R16G16_UINT):     `(index, copy source)` pairs of the extra bones, 0xFFFF for no source.
                                    Split into blocks of `block_size` (power of two, not less than the
                                    longest chain), every block holds one bone chain ordered so that a
                                    bone is always listed after its parent, unused entries are 0xFFFF.

    Only the extra bones (index beyond the original skeleton range) are listed in BoneCopy, since
    the original ones are already merged by the game's SkeletonMerger.
    """
    original_bone_count = get_original_bone_count(extracted_object)
    bones = collect_bones(armature, original_bone_count)

    positions = numpy.zeros((BONE_INDEX_LIMIT, 3), dtype=numpy.float32)
    parents = numpy.full((BONE_INDEX_LIMIT,), NO_BONE, dtype=numpy.uint32)
    entries: List[BoneCopyEntry] = []

    for index, entry in sorted(bones.items()):
        bone = armature.data.bones[entry.name]
        if entry.source is not None and entry.source in bones:
            source_bone = armature.data.bones[bones[entry.source].name]
            positions[index] = get_bone_offset(armature, bone, source_bone, mesh_scale)
        parents[index] = entry.parent
        if index >= original_bone_count:
            entries.append(entry)

    if len(entries) == 0:
        raise ConfigError('bone_copy_armature',
                          f'骨架 `{armature.name}` 中找不到索引大于等于 {original_bone_count} 的额外骨骼\n'
                          f'额外骨骼名称格式为 `553 copy 67`（复制 67 号骨骼的运动）或 `553`（仅位移）')

    # Every bone chain is stored in its own block, members of a chain are ordered parent first
    chains = group_entries_by_chain(entries)
    block_size = get_next_power_of_two(max([len(chain) for chain in chains]))
    block_count = len(chains)

    # Padding entries are marked with non existing bone index and are skipped by the shader
    copy_data = numpy.full((block_count * block_size,), 0xFFFFFFFF, dtype=numpy.uint32)
    for block_id, chain in enumerate(chains):
        for offset, entry in enumerate(chain):
            source = NO_BONE if entry.source is None else entry.source
            copy_data[block_id * block_size + offset] = (entry.index & 0xFFFF) | ((source & 0xFFFF) << 16)

    entries = [entry for chain in chains for entry in chain]

    position_buffer = NumpyBuffer(BufferLayout([
        BufferSemantic(AbstractSemantic(Semantic.RawData, 0), DXGIFormat.R32G32B32_FLOAT),
    ]))
    position_buffer.set_data(positions)

    parent_buffer = NumpyBuffer(BufferLayout([
        BufferSemantic(AbstractSemantic(Semantic.RawData, 0), DXGIFormat.R32_UINT),
    ]))
    parent_buffer.set_data(parents)

    copy_buffer = NumpyBuffer(BufferLayout([
        BufferSemantic(AbstractSemantic(Semantic.RawData, 0), DXGIFormat.R32_UINT),
    ]))
    copy_buffer.set_data(copy_data)

    buffers = {
        'BonePosition': position_buffer,
        'BoneParent': parent_buffer,
        'BoneCopy': copy_buffer,
    }

    print(f'Bone copy module: {len(entries)} extra bone(s) on top of {original_bone_count} original bone(s), '
          f'{block_count} chain(s) in blocks of {block_size}')

    return buffers, BoneCopyData(original_bone_count=original_bone_count, entries=entries,
                                 block_size=block_size, block_count=block_count)
