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
#   `<index> copy <src>` - extra bone that repeats the motion of `<src>` bone at its own position
BONE_NAME_PATTERN = re.compile(r'^\s*(\d+)\s*(?:copy\s*(\d+))?\s*$', re.IGNORECASE)

# Value that marks missing parent / missing copy source in the exported buffers
NO_BONE = 0xFFFF

# Tolerance used to detect bones whose rest transform differs between the two skeletons
REST_MATRIX_TOLERANCE = 1e-4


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


@dataclass
class BoneCopyData:
    original_bone_count: int = 0
    # Extra bones (index beyond the original skeleton range) listed in BoneCopy.buf
    entries: List[BoneCopyEntry] = field(default_factory=list)
    # Original bones whose rest transform differs between the two skeletons, listed in BoneMove.buf
    moved_indices: List[int] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def move_count(self) -> int:
        return len(self.moved_indices)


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


def get_rest_matrix(bone, mesh_scale: float) -> numpy.ndarray:
    """Rest transform (3x4) of a bone, in the units of the exported mesh.

    Rotation is taken from the bone matrix with its scale stripped (imported skeletons can carry a
    large scale in their bone matrices), so both skeletons are compared in the same units.

    Mirrored export is intentionally not applied here: `Mirror Mesh` only changes the exported mesh
    data (the skeleton is authored in the orientation the game expects), so flipping an axis of the
    rest transform would move the extra / displaced bones away from the geometry.
    """
    rotation = numpy.array(bone.matrix_local.to_quaternion().to_matrix(), dtype=numpy.float64)
    translation = numpy.array(bone.head_local, dtype=numpy.float64) * mesh_scale
    return numpy.hstack((rotation, translation.reshape(3, 1)))


def collect_rest_matrices(armature, mesh_scale: float) -> Dict[int, numpy.ndarray]:
    """Maps bone index to its rest transform, as authored in the given skeleton."""
    matrices: Dict[int, numpy.ndarray] = {}
    for bone in armature.data.bones:
        parsed = parse_bone_name(bone.name)
        if parsed is None:
            continue
        matrices[parsed[0]] = get_rest_matrix(bone, mesh_scale)
    return matrices


def collect_parents(armature) -> numpy.ndarray:
    parents = numpy.full((BONE_INDEX_LIMIT,), NO_BONE, dtype=numpy.uint32)
    for bone in armature.data.bones:
        index = get_bone_index(bone)
        if index is None or index >= BONE_INDEX_LIMIT:
            continue
        parents[index] = get_bone_parent(bone)
    return parents


def verify_copy_bone(entry: BoneCopyEntry, bones: Dict[int, BoneCopyEntry], original_bone_count: int):
    """Copied bone repeats the motion of its source bone, so the source must be an original bone."""
    if entry.source not in bones:
        raise ConfigError('bone_copy_target_armature',
                          f'骨骼 `{entry.name}` 复制自 {entry.source}，但骨架中找不到该索引的骨骼')

    if entry.source >= original_bone_count:
        raise ConfigError('bone_copy_target_armature',
                          f'骨骼 `{entry.name}` 复制自 {entry.source}，但复制源超出原骨架范围 0-{original_bone_count - 1}\n'
                          f'复制源必须是原骨架中真实存在的骨骼')


def collect_bones(target_armature, original_bone_count: int) -> Dict[int, BoneCopyEntry]:
    """Maps bone index to its entry, validating names, limits, duplicates and copy sources."""
    bones: Dict[int, BoneCopyEntry] = {}

    for bone in target_armature.data.bones:
        parsed = parse_bone_name(bone.name)
        if parsed is None:
            continue

        index, source = parsed
        if index >= BONE_INDEX_LIMIT:
            raise ConfigError('bone_copy_target_armature',
                              f'骨骼索引 {index} 超出上限 0-{BONE_INDEX_LIMIT - 1}（骨骼 `{bone.name}`）')

        if index in bones:
            raise ConfigError('bone_copy_target_armature',
                              f'骨骼索引 {index} 重复：`{bones[index].name}` 与 `{bone.name}`\n'
                              f'骨骼名称中的数字必须是唯一的索引号')

        if index < original_bone_count and source is not None:
            raise ConfigError('bone_copy_target_armature',
                              f'骨骼 `{bone.name}` 的索引 {index} 位于原骨架范围 0-{original_bone_count - 1} 内，不能作为复制骨骼\n'
                              f'复制骨骼的索引必须大于等于 {original_bone_count}')

        bones[index] = BoneCopyEntry(index=index, source=source, name=bone.name)

    for entry in bones.values():
        if entry.source is not None:
            verify_copy_bone(entry, bones, original_bone_count)

    return bones


def collect_moved_bones(
        origin_matrices: Dict[int, numpy.ndarray],
        target_matrices: Dict[int, numpy.ndarray],
        original_bone_count: int) -> List[int]:
    """Indices of original bones whose rest transform differs between the two skeletons."""
    moved: List[int] = []
    for index in sorted(set(origin_matrices) & set(target_matrices)):
        if index >= original_bone_count:
            continue
        if not numpy.allclose(origin_matrices[index], target_matrices[index],
                              rtol=0.0, atol=REST_MATRIX_TOLERANCE):
            moved.append(index)
    return moved


def build_matrix_buffer(matrices: Dict[int, numpy.ndarray]) -> NumpyBuffer:
    """Bone rest transforms as 3 float4 rows per bone, missing bones are left as identity."""
    layout = BufferLayout([
        BufferSemantic(AbstractSemantic(Semantic.RawData, row), DXGIFormat.R32G32B32A32_FLOAT)
        for row in range(3)
    ])
    data = numpy.zeros((BONE_INDEX_LIMIT,), dtype=layout.get_numpy_type())
    field_names = [semantic.get_name() for semantic in layout.semantics]

    # Identity transform (rotation only) for bones that are missing in this skeleton
    for row, field_name in enumerate(field_names):
        row_data = numpy.zeros((BONE_INDEX_LIMIT, 4), dtype=numpy.float32)
        row_data[:, row] = 1.0
        data[field_name] = row_data

    for index, matrix in matrices.items():
        if index >= BONE_INDEX_LIMIT:
            continue
        for row, field_name in enumerate(field_names):
            data[field_name][index] = (matrix[row][0], matrix[row][1], matrix[row][2], matrix[row][3])

    buffer = NumpyBuffer(layout)
    buffer.set_data(data)
    return buffer


def build_index_buffer(values: numpy.ndarray) -> NumpyBuffer:
    buffer = NumpyBuffer(BufferLayout([
        BufferSemantic(AbstractSemantic(Semantic.RawData, 0), DXGIFormat.R32_UINT),
    ]))
    buffer.set_data(values)
    return buffer


def pack_entries(entries: List[Tuple[int, int]]) -> numpy.ndarray:
    """`(index, source)` pairs packed as `index | source << 16`."""
    packed = numpy.zeros((len(entries),), dtype=numpy.uint32)
    for entry_id, (index, source) in enumerate(entries):
        packed[entry_id] = (index & 0xFFFF) | ((source & 0xFFFF) << 16)
    return packed


def build_bone_buffers(
        extracted_object: ExtractedObject,
        origin_armature,
        target_armature,
        mesh_scale: float,
) -> Tuple[Dict[str, NumpyBuffer], BoneCopyData]:
    """Builds the bone module buffers from the origin and target skeletons.

    The game skeleton buffer holds deformation matrices (`global * inverse bind`), i.e. `vertex' =
    matrix * vertex` of the bind pose, and the matrix is identity when the skeleton is at bind pose.
    Both an extra bone and an original bone moved in the target skeleton repeat a source motion
    around their own rest transform, which is an affine conjugation of that motion:
    `deformation' = rest_target * rest_source^-1 * deformation * (rest_target * rest_source^-1)^-1`.
    In Blender terms the bone is moved in edit mode, not in pose mode.

    BoneMatrixOrigin (3x float4 per bone): rest transforms of the original (game) skeleton.
    BoneMatrixTarget (3x float4 per bone): rest transforms of the modified skeleton.
    BoneParentOrigin (uint per bone):      parent index inside the original skeleton.
    BoneParentTarget (uint per bone):      parent index inside the modified skeleton.
    BoneMove   (packed index/source):      original bones moved in the modified skeleton (source = index).
    BoneCopy   (packed index/source):      extra bones and the bone they copy, 0xFFFF for no source.

    Missing bones are written as identity transforms, so a buffer entry that is never read can't
    produce a degenerate matrix.
    """
    original_bone_count = get_original_bone_count(extracted_object)
    bones = collect_bones(target_armature, original_bone_count)

    origin_matrices = collect_rest_matrices(origin_armature, mesh_scale)
    target_matrices = collect_rest_matrices(target_armature, mesh_scale)
    moved_indices = collect_moved_bones(origin_matrices, target_matrices, original_bone_count)

    entries = [entry for index, entry in sorted(bones.items()) if index >= original_bone_count]

    if len(entries) == 0 and len(moved_indices) == 0:
        raise ConfigError('bone_copy_target_armature',
                          f'骨架 `{target_armature.name}` 中既没有索引大于等于 {original_bone_count} 的额外骨骼，'
                          f'也没有与原骨架摆放松弛位置不同的骨骼\n'
                          f'额外骨骼名称格式为 `553 copy 67`（复制 67 号骨骼的运动）或 `553`（仅位移）')

    buffers = {
        'BoneMatrixOrigin': build_matrix_buffer(origin_matrices),
        'BoneMatrixTarget': build_matrix_buffer(target_matrices),
        'BoneParentOrigin': build_index_buffer(collect_parents(origin_armature)),
        'BoneParentTarget': build_index_buffer(collect_parents(target_armature)),
    }

    if len(moved_indices) > 0:
        buffers['BoneMove'] = build_index_buffer(pack_entries([(index, index) for index in moved_indices]))

    if len(entries) > 0:
        buffers['BoneCopy'] = build_index_buffer(
            pack_entries([(entry.index, NO_BONE if entry.source is None else entry.source) for entry in entries]))

    print(f'Bone copy module: {len(entries)} extra bone(s), {len(moved_indices)} moved bone(s), '
          f'{original_bone_count} original bone(s)')

    return buffers, BoneCopyData(
        original_bone_count=original_bone_count, entries=entries, moved_indices=moved_indices)
