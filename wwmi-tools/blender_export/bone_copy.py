import math
import re

import mathutils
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

# Tolerance used to detect whether the picked global transform object is non-identity
TRANSFORM_TOLERANCE = 1e-6

IDENTITY_TRANSFORM = numpy.hstack((numpy.eye(3, dtype=numpy.float64), numpy.zeros((3, 1), dtype=numpy.float64)))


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
    # Extra bones (index beyond the original skeleton range) listed in BoneCopy.buf, parent first
    entries: List[BoneCopyEntry] = field(default_factory=list)
    # Original bones whose target deformation differs from the game one, listed in BoneMove.buf
    # parent first
    moved_indices: List[int] = field(default_factory=list)
    # Picked object transform expressed in game coordinates, applied after parent-child
    # deformation calculations to all original bones (and inherited by extra bones)
    global_transform: Optional[numpy.ndarray] = None

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def move_count(self) -> int:
        return len(self.moved_indices)

    @property
    def has_global_transform(self) -> bool:
        if self.global_transform is None:
            return False
        return not numpy.allclose(
            self.global_transform, IDENTITY_TRANSFORM, rtol=0.0, atol=TRANSFORM_TOLERANCE)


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


def get_mesh_export_transform(mesh_rotation: Tuple[float, ...], mirror_mesh: bool) -> numpy.ndarray:
    """Rotation part of the coordinate transform applied to exported mesh vertices.

    Matches `DataModel` export converters: scale, then rotate by `mesh_rotation`, then mirror X.
    Rest transforms must be expressed in the same coordinate space as the game's merged skeleton
    buffer, otherwise the bone frame `target * origin^-1` is conjugated by the wrong axes and
    rotated bones (fingers, etc.) swing around a displaced pivot.
    """
    rotation = numpy.array(
        mathutils.Euler(tuple(map(math.radians, mesh_rotation)), 'XYZ').to_matrix(),
        dtype=numpy.float64)
    if mirror_mesh:
        rotation = numpy.diag([-1.0, 1.0, 1.0]) @ rotation
    return rotation


def get_rest_matrix(bone, mesh_scale: float, export_transform: Optional[numpy.ndarray] = None) -> numpy.ndarray:
    """Rest transform (3x4) of a bone, in the units and coordinates of the exported mesh.

    Rotation is taken from the bone matrix with its scale stripped (imported skeletons can carry a
    large scale in their bone matrices), so both skeletons are compared in the same units.
    """
    rotation = numpy.array(bone.matrix_local.to_quaternion().to_matrix(), dtype=numpy.float64)
    translation = numpy.array(bone.head_local, dtype=numpy.float64) * mesh_scale
    if export_transform is not None:
        rotation = export_transform @ rotation
        translation = export_transform @ translation
    return numpy.hstack((rotation, translation.reshape(3, 1)))


def collect_rest_matrices(
        armature,
        mesh_scale: float,
        export_transform: Optional[numpy.ndarray] = None) -> Dict[int, numpy.ndarray]:
    """Maps bone index to its rest transform, as authored in the given skeleton."""
    matrices: Dict[int, numpy.ndarray] = {}
    for bone in armature.data.bones:
        parsed = parse_bone_name(bone.name)
        if parsed is None:
            continue
        matrices[parsed[0]] = get_rest_matrix(bone, mesh_scale, export_transform)
    return matrices


def get_object_global_transform(
        transform_object,
        mesh_scale: float,
        export_transform: numpy.ndarray) -> numpy.ndarray:
    """Transform of the picked object, expressed in the game coordinate space.

    The object matrix acts outside the bone hierarchy, so it is not part of the rest transforms
    used for parent-child decomposition. It is converted with the same mesh export transform
    (including Mirror Mesh / mesh rotation / scale) and left-multiplied onto the final deformation
    matrices of all bones after parent-child calculations.
    """
    world_matrix = numpy.array(transform_object.matrix_world, dtype=numpy.float64)
    rotation = world_matrix[:3, :3]
    translation = world_matrix[:3, 3]
    export_inverse = numpy.linalg.inv(export_transform)
    global_rotation = export_transform @ rotation @ export_inverse
    global_translation = mesh_scale * (export_transform @ translation)
    return numpy.hstack((global_rotation, global_translation.reshape(3, 1)))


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


def sort_bones_parent_first(
        indices,
        origin_parents: numpy.ndarray,
        target_parents: numpy.ndarray) -> List[int]:
    """Orders bones so a parent is always listed before its children in both hierarchies."""
    index_set = set(indices)
    adjacency = {index: set() for index in indices}
    indegree = {index: 0 for index in indices}

    for index in indices:
        for parent in (int(origin_parents[index]), int(target_parents[index])):
            if parent in index_set and parent != index and index not in adjacency[parent]:
                adjacency[parent].add(index)
                indegree[index] += 1

    ready = sorted(index for index in indices if indegree[index] == 0)
    ordered: List[int] = []
    while ready:
        parent = ready.pop(0)
        ordered.append(parent)
        for child in sorted(adjacency[parent]):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort()

    if len(ordered) != len(indices):
        raise ConfigError('bone_copy_target_armature',
                          '修改骨架的骨骼父子关系在原始骨架与目标骨架之间存在循环，无法按父子级顺序计算')

    return ordered


def collect_affected_bones(
        origin_matrices: Dict[int, numpy.ndarray],
        target_matrices: Dict[int, numpy.ndarray],
        origin_parents: numpy.ndarray,
        target_parents: numpy.ndarray,
        original_bone_count: int) -> List[int]:
    """Original bones whose target deformation differs from the game one, parent first.

    A bone is affected when its rest transform or parent differs between the two skeletons, and
    every target descendant of an affected bone is affected too: its accumulated deformation is
    rebuilt from the target accumulated deformation of its parent.
    """
    candidates = [
        index for index in sorted(set(origin_matrices) & set(target_matrices))
        if index < original_bone_count
    ]
    candidate_set = set(candidates)

    children = {index: [] for index in candidates}
    for index in candidates:
        parent = int(target_parents[index])
        if parent in candidate_set and parent != index:
            children[parent].append(index)

    affected = set()
    queue = []
    for index in candidates:
        origin_parent = int(origin_parents[index])
        target_parent = int(target_parents[index])
        if origin_parent != target_parent or not numpy.allclose(
                origin_matrices[index], target_matrices[index],
                rtol=0.0, atol=REST_MATRIX_TOLERANCE):
            affected.add(index)
            queue.append(index)

    for index in queue:
        for child in children.get(index, []):
            if child not in affected:
                affected.add(child)
                queue.append(child)

    return sort_bones_parent_first(affected, origin_parents, target_parents)


def sort_entries_parent_first(entries: List[BoneCopyEntry], parents: numpy.ndarray) -> List[BoneCopyEntry]:
    """Orders extra bones so an extra bone parent is always listed before its children."""
    entries_by_index = {entry.index: entry for entry in entries}
    depths: Dict[int, int] = {}

    def get_depth(index: int) -> int:
        if index in depths:
            return depths[index]

        chain = []
        current = index
        while current not in depths:
            chain.append(current)
            parent = int(parents[current])
            if parent == current or parent not in entries_by_index:
                depths[current] = 0
                chain.pop()
                break
            current = parent

        depth = depths[current]
        while chain:
            node = chain.pop()
            depth += 1
            depths[node] = depth
        return depths[index]

    return sorted(entries, key=lambda entry: (get_depth(entry.index), entry.index))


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


def build_transform_buffer(matrix: numpy.ndarray) -> NumpyBuffer:
    """Single affine transform as 3 float4 rows."""
    layout = BufferLayout([
        BufferSemantic(AbstractSemantic(Semantic.RawData, row), DXGIFormat.R32G32B32A32_FLOAT)
        for row in range(3)
    ])
    data = numpy.zeros((1,), dtype=layout.get_numpy_type())
    field_names = [semantic.get_name() for semantic in layout.semantics]
    for row, field_name in enumerate(field_names):
        data[field_name][0] = (matrix[row][0], matrix[row][1], matrix[row][2], matrix[row][3])
    buffer = NumpyBuffer(layout)
    buffer.set_data(data)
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
        mesh_rotation: Tuple[float, ...] = (0.0, 0.0, 0.0),
        mirror_mesh: bool = False,
        global_transform_object=None,
) -> Tuple[Dict[str, NumpyBuffer], BoneCopyData]:
    """Builds the bone module buffers from the origin and target skeletons.

    The game skeleton buffer holds accumulated deformation matrices (`global * inverse bind`), i.e.
    `vertex' = matrix * vertex` of the bind pose, and the matrix is identity when the skeleton is at
    bind pose. A bone's accumulated deformation is decomposed into the parent accumulated
    deformation and the bone single deformation:
        deformation = parent_deformation * single_deformation
    The single deformation is expressed in the bone rest frame, so changing the rest transform only
    re-expresses the single deformation (`S * single * S^-1`, `S = rest_target * rest_origin^-1`),
    and the accumulated deformation is rebuilt from the target parent accumulated deformation in
    parent-to-child order. In Blender terms bones are moved in edit mode, not in pose mode.

    An extra bone with a copy source repeats the source bone's single motion around its own rest
    transform, then inherits its target parent accumulated deformation. An extra bone without a
    copy source keeps identity single deformation and repeats its parent deformation.

    BoneMatrixOrigin (3x float4 per bone): rest transforms of the original (game) skeleton.
    BoneMatrixTarget (3x float4 per bone): rest transforms of the modified skeleton.
    BoneParentOrigin (uint per bone):      parent index inside the original skeleton.
    BoneParentTarget (uint per bone):      parent index inside the modified skeleton.
    BoneMove   (packed index/source):      affected original bones, parent before children (source = index).
    BoneCopy   (packed index/source):      extra bones, parent before children, 0xFFFF for no source.
    BoneGlobalTransform (3x float4):       optional picked object transform in game coordinates,
                                           applied after all parent-child calculations.

    Missing bones are written as identity transforms, so a buffer entry that is never read can't
    produce a degenerate matrix.
    """
    original_bone_count = get_original_bone_count(extracted_object)
    bones = collect_bones(target_armature, original_bone_count)

    export_transform = get_mesh_export_transform(mesh_rotation, mirror_mesh)
    origin_matrices = collect_rest_matrices(origin_armature, mesh_scale, export_transform)
    target_matrices = collect_rest_matrices(target_armature, mesh_scale, export_transform)
    origin_parents = collect_parents(origin_armature)
    target_parents = collect_parents(target_armature)
    moved_indices = collect_affected_bones(
        origin_matrices, target_matrices, origin_parents, target_parents, original_bone_count)
    if global_transform_object is not None:
        global_transform = get_object_global_transform(
            global_transform_object, mesh_scale, export_transform)
    else:
        global_transform = IDENTITY_TRANSFORM.copy()
    has_global_transform = not numpy.allclose(
        global_transform, IDENTITY_TRANSFORM, rtol=0.0, atol=TRANSFORM_TOLERANCE)

    entries = [entry for index, entry in sorted(bones.items()) if index >= original_bone_count]
    entries = sort_entries_parent_first(entries, target_parents)

    if len(entries) == 0 and len(moved_indices) == 0 and not has_global_transform:
        raise ConfigError('bone_copy_target_armature',
                          f'骨架 `{target_armature.name}` 中既没有索引大于等于 {original_bone_count} 的额外骨骼，'
                          f'也没有与原骨架摆放松弛位置不同的骨骼，且「整体变换」对象为空或变换为单位矩阵\n'
                          f'额外骨骼名称格式为 `553 copy 67`（复制 67 号骨骼的运动）或 `553`（仅位移）')

    buffers = {
        'BoneMatrixOrigin': build_matrix_buffer(origin_matrices),
        'BoneMatrixTarget': build_matrix_buffer(target_matrices),
        'BoneParentOrigin': build_index_buffer(origin_parents),
        'BoneParentTarget': build_index_buffer(target_parents),
        'BoneGlobalTransform': build_transform_buffer(global_transform),
    }

    if len(moved_indices) > 0:
        buffers['BoneMove'] = build_index_buffer(pack_entries([(index, index) for index in moved_indices]))

    if len(entries) > 0:
        buffers['BoneCopy'] = build_index_buffer(
            pack_entries([(entry.index, NO_BONE if entry.source is None else entry.source) for entry in entries]))

    global_info = ' with global object transform' if has_global_transform else ''
    print(f'Bone copy module: {len(entries)} extra bone(s), {len(moved_indices)} affected original bone(s), '
          f'{original_bone_count} original bone(s){global_info}')

    return buffers, BoneCopyData(
        original_bone_count=original_bone_count,
        entries=entries,
        moved_indices=moved_indices,
        global_transform=global_transform)
