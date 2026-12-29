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

# Original game bones are named by their index (`0`, `1`, ...). Every other bone in the target
# armature is an extra bone and gets its merged skeleton index assigned automatically. An extra
# bone repeats the motion of an original bone when it has a Copy Transforms constraint (Local Space
# for both owner and target) pointing at that original bone.
PLAIN_BONE_NAME_PATTERN = re.compile(r'^\s*(\d+)\s*$')

# Value that marks missing parent / missing copy source in the exported buffers
NO_BONE = 0xFFFF

# Tolerance used to detect bones whose rest transform differs between the two skeletons
REST_MATRIX_TOLERANCE = 1e-4

# Tolerance used to detect whether the picked global transform object is non-identity
TRANSFORM_TOLERANCE = 1e-6

# Blender Damped Track track_axis enum order matches the shader axis vector table:
# +X, +Y, +Z, -X, -Y, -Z
DAMPED_TRACK_AXIS_INDEX = {
    'TRACK_X': 0,
    'TRACK_Y': 1,
    'TRACK_Z': 2,
    'TRACK_NEGATIVE_X': 3,
    'TRACK_NEGATIVE_Y': 4,
    'TRACK_NEGATIVE_Z': 5,
}

IDENTITY_TRANSFORM = numpy.hstack((numpy.eye(3, dtype=numpy.float64), numpy.zeros((3, 1), dtype=numpy.float64)))


def parse_original_bone_index(name: str, original_bone_count: int) -> Optional[int]:
    """Index of an original game bone, or None for extra / non-indexed bones."""
    match = PLAIN_BONE_NAME_PATTERN.match(name)
    if match is None:
        return None
    index = int(match.group(1))
    if index < 0 or index >= original_bone_count:
        return None
    return index


def is_legacy_extra_bone_name(name: str, original_bone_count: int) -> bool:
    """Whether a target bone name uses the old extra bone naming (`553`)."""
    match = PLAIN_BONE_NAME_PATTERN.match(name)
    if match is not None:
        return int(match.group(1)) >= original_bone_count
    return False


def build_extra_bone_index_map(
        target_armature,
        original_bone_count: int,
        referenced_names=None) -> Dict[str, int]:
    """Assigns merged skeleton indices to extra bones, independent of names and VG order.

    Extra bones are collected across all components first (`referenced_names` are the extra bone
    vertex group names found in every source object) and then sorted by name, so components with
    different vertex group orders always refer to the same bone index. Legacy extra bones of the
    target armature (`553`) are included even when no vertex group references them.
    Extra bones used only as Damped Track targets (unweighted leaf bones indicating direction) are
    included too, so the owner bone's constraint can resolve its target index.
    """
    include_all_extras = referenced_names is None
    referenced = set(referenced_names or ())
    candidates = set()

    if target_armature is not None:
        target_bone_names = set()
        for bone in target_armature.data.bones:
            target_bone_names.add(bone.name)
            if parse_original_bone_index(bone.name, original_bone_count) is not None:
                continue
            if (include_all_extras
                    or bone.name in referenced
                    or is_legacy_extra_bone_name(bone.name, original_bone_count)):
                candidates.add(bone.name)

        # Include extra bones that are only used as Damped Track targets (unweighted leaf bones
        # indicating direction), otherwise the owner bone's constraint has no target index
        for bone in target_armature.data.bones:
            if parse_original_bone_index(bone.name, original_bone_count) is not None:
                continue
            pose_bone = target_armature.pose.bones.get(bone.name)
            if pose_bone is None:
                continue
            for constraint in pose_bone.constraints:
                if constraint.type != 'DAMPED_TRACK':
                    continue
                if getattr(constraint, 'mute', False) or not getattr(constraint, 'enabled', True):
                    continue
                if float(constraint.influence) <= 0.0:
                    continue
                if constraint.target != target_armature or not constraint.subtarget:
                    continue
                if constraint.track_axis not in DAMPED_TRACK_AXIS_INDEX:
                    continue
                target_bone = target_armature.data.bones.get(constraint.subtarget)
                if target_bone is None:
                    continue
                if parse_original_bone_index(target_bone.name, original_bone_count) is None:
                    candidates.add(target_bone.name)

        missing = sorted(name for name in referenced if name not in target_bone_names)
        if missing:
            raise ConfigError('bone_copy_target_armature',
                              f'顶点组 `{missing[0]}` 对应的额外骨骼在骨架 `{target_armature.name}` 中不存在\n'
                              f'额外骨骼与顶点组必须使用相同的名称')

        # Include non-original ancestor helper bones so an extra bone chain still inherits the
        # accumulated deformation of its original ancestor
        bones_by_name = {bone.name: bone for bone in target_armature.data.bones}
        pending = list(candidates)
        while pending:
            bone = bones_by_name.get(pending.pop())
            if bone is None or bone.parent is None:
                continue
            parent = bone.parent
            if parse_original_bone_index(parent.name, original_bone_count) is not None:
                continue
            if parent.name not in candidates:
                candidates.add(parent.name)
                pending.append(parent.name)
    else:
        candidates.update(referenced)

    ordered_names = sorted(candidates)
    if original_bone_count + len(ordered_names) > BONE_INDEX_LIMIT:
        raise ConfigError('bone_copy_target_armature',
                          f'额外骨骼数量 {len(ordered_names)} 超出合并骨架骨骼上限 '
                          f'{BONE_INDEX_LIMIT}（原骨架占用 {original_bone_count} 个）')
    return {name: original_bone_count + offset for offset, name in enumerate(ordered_names)}


@dataclass
class BoneCopyEntry:
    index: int
    source: Optional[int]
    name: str
    # Optional Damped Track constraint of the extra bone, only used when its target is inside the
    # original bones + extra bones range
    damped_track_target: Optional[int] = None
    damped_track_axis: int = 0
    damped_track_influence: float = 0.0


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
    def damped_track_count(self) -> int:
        return sum(1 for entry in self.entries
                   if entry.damped_track_target is not None and entry.damped_track_influence > 0.0)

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
        original_bone_count: int,
        mesh_scale: float,
        export_transform: Optional[numpy.ndarray] = None,
        extra_bone_indices: Optional[Dict[str, int]] = None) -> Dict[int, numpy.ndarray]:
    """Maps bone index to its rest transform, as authored in the given skeleton."""
    matrices: Dict[int, numpy.ndarray] = {}
    for bone in armature.data.bones:
        index = parse_original_bone_index(bone.name, original_bone_count)
        if index is None and extra_bone_indices is not None:
            index = extra_bone_indices.get(bone.name)
        if index is None:
            continue
        matrices[index] = get_rest_matrix(bone, mesh_scale, export_transform)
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


def collect_parents(
        armature,
        original_bone_count: int,
        extra_bone_indices: Optional[Dict[str, int]] = None) -> numpy.ndarray:
    parents = numpy.full((BONE_INDEX_LIMIT,), NO_BONE, dtype=numpy.uint32)
    name_to_index: Dict[str, int] = {}
    original_indices = set()

    for bone in armature.data.bones:
        index = parse_original_bone_index(bone.name, original_bone_count)
        if index is not None:
            name_to_index[bone.name] = index
            original_indices.add(index)
        elif extra_bone_indices is not None:
            extra_index = extra_bone_indices.get(bone.name)
            if extra_index is not None:
                name_to_index[bone.name] = extra_index

    for bone in armature.data.bones:
        index = name_to_index.get(bone.name)
        if index is None or index >= BONE_INDEX_LIMIT:
            continue
        parent = bone.parent
        if parent is None:
            parents[index] = NO_BONE
            continue
        if index in original_indices:
            # Original bones only follow original parents; non-indexed / extra parents stay ignored
            parent_index = parse_original_bone_index(parent.name, original_bone_count)
        else:
            parent_index = name_to_index.get(parent.name)
        parents[index] = NO_BONE if parent_index is None else parent_index
    return parents


def verify_copy_bone(entry: BoneCopyEntry, original_bone_indices, original_bone_count: int):
    """Copied bone repeats the motion of its source bone, so the source must be an original bone."""
    if entry.source not in original_bone_indices:
        raise ConfigError('bone_copy_target_armature',
                          f'骨骼 `{entry.name}` 复制自 {entry.source}，但骨架中找不到该索引的原骨骼')

    if entry.source >= original_bone_count:
        raise ConfigError('bone_copy_target_armature',
                          f'骨骼 `{entry.name}` 复制自 {entry.source}，但复制源超出原骨架范围 0-{original_bone_count - 1}\n'
                          f'复制源必须是原骨架中真实存在的骨骼')


def get_damped_track_constraint(
        target_armature,
        bone,
        original_bone_count: int,
        extra_bone_indices: Dict[str, int]):
    """Returns `(target index, track axis, influence)` of the first usable Damped Track constraint."""
    pose_bone = target_armature.pose.bones.get(bone.name)
    if pose_bone is None:
        return None

    for constraint in pose_bone.constraints:
        if constraint.type != 'DAMPED_TRACK':
            continue
        if getattr(constraint, 'mute', False) or not getattr(constraint, 'enabled', True):
            continue
        influence = max(0.0, min(1.0, float(constraint.influence)))
        if influence <= 0.0:
            continue
        if constraint.target != target_armature or not constraint.subtarget:
            continue
        target_bone = target_armature.data.bones.get(constraint.subtarget)
        if target_bone is None:
            continue

        target_index = parse_original_bone_index(target_bone.name, original_bone_count)
        if target_index is None:
            target_index = extra_bone_indices.get(target_bone.name)
        if target_index is None:
            continue

        axis_index = DAMPED_TRACK_AXIS_INDEX.get(constraint.track_axis)
        if axis_index is None:
            continue
        return target_index, axis_index, influence

    return None


def get_copy_transforms_source(
        target_armature,
        bone,
        original_bone_count: int) -> Optional[int]:
    """Copy source original bone index of the extra bone, or None when it has no Copy Transforms constraint.

    Only a Copy Transforms constraint of the same armature is used, and both the owner and the target
    must be in Local Space so the copied motion is the source bone's single deformation in its own
    rest frame.
    """
    pose_bone = target_armature.pose.bones.get(bone.name)
    if pose_bone is None:
        return None

    for constraint in pose_bone.constraints:
        if constraint.type != 'COPY_TRANSFORMS':
            continue
        if getattr(constraint, 'mute', False) or not getattr(constraint, 'enabled', True):
            continue
        if float(constraint.influence) <= 0.0:
            continue
        if constraint.target != target_armature or not constraint.subtarget:
            continue
        if constraint.owner_space != 'LOCAL' or constraint.target_space != 'LOCAL':
            continue
        source_index = parse_original_bone_index(constraint.subtarget, original_bone_count)
        if source_index is None:
            raise ConfigError('bone_copy_target_armature',
                              f'骨骼 `{bone.name}` 的「复制变换」约束目标 `{constraint.subtarget}` 不是原骨架中的编号骨骼\n'
                              f'复制变换约束必须指向原骨骼（编号 0-{original_bone_count - 1}），且拥有者和目标都用局部空间')
        return source_index

    return None


def collect_extra_bones(
        target_armature,
        original_bone_count: int,
        extra_bone_indices: Dict[str, int]) -> List[BoneCopyEntry]:
    """Extra bones of the target armature using the unified auto-assigned indices."""
    original_bone_indices = set()
    for bone in target_armature.data.bones:
        index = parse_original_bone_index(bone.name, original_bone_count)
        if index is not None:
            original_bone_indices.add(index)

    entries: List[BoneCopyEntry] = []
    for bone in target_armature.data.bones:
        if parse_original_bone_index(bone.name, original_bone_count) is not None:
            continue
        index = extra_bone_indices.get(bone.name)
        if index is None:
            continue
        track = get_damped_track_constraint(
            target_armature, bone, original_bone_count, extra_bone_indices)
        entries.append(BoneCopyEntry(
            index=index,
            source=get_copy_transforms_source(target_armature, bone, original_bone_count),
            name=bone.name,
            damped_track_target=None if track is None else track[0],
            damped_track_axis=0 if track is None else track[1],
            damped_track_influence=0.0 if track is None else track[2]))

    for entry in entries:
        if entry.source is not None:
            verify_copy_bone(entry, original_bone_indices, original_bone_count)

    return entries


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


def pack_damped_track_entries(entries: List[BoneCopyEntry]) -> numpy.ndarray:
    """Packs Damped Track data parallel to BoneCopy.buf.

    Layout of each uint32: bits 0-9 target bone index, bits 10-12 track axis, bits 16-31 influence.
    Zero means the extra bone has no usable Damped Track constraint.
    """
    packed = numpy.zeros((len(entries),), dtype=numpy.uint32)
    for position, entry in enumerate(entries):
        if entry.damped_track_target is None or entry.damped_track_influence <= 0.0:
            continue
        influence16 = int(round(max(0.0, min(1.0, entry.damped_track_influence)) * 65535.0))
        if influence16 <= 0:
            continue
        packed[position] = (
            (entry.damped_track_target & 0x3FF)
            | ((entry.damped_track_axis & 0x7) << 10)
            | ((influence16 & 0xFFFF) << 16)
        )
    return packed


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
        extra_bone_indices: Optional[Dict[str, int]] = None,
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
    if extra_bone_indices is None:
        extra_bone_indices = build_extra_bone_index_map(target_armature, original_bone_count)
    entries = collect_extra_bones(target_armature, original_bone_count, extra_bone_indices)

    export_transform = get_mesh_export_transform(mesh_rotation, mirror_mesh)
    origin_matrices = collect_rest_matrices(origin_armature, original_bone_count, mesh_scale, export_transform)
    target_matrices = collect_rest_matrices(
        target_armature, original_bone_count, mesh_scale, export_transform, extra_bone_indices)
    origin_parents = collect_parents(origin_armature, original_bone_count)
    target_parents = collect_parents(target_armature, original_bone_count, extra_bone_indices)
    moved_indices = collect_affected_bones(
        origin_matrices, target_matrices, origin_parents, target_parents, original_bone_count)
    if global_transform_object is not None:
        global_transform = get_object_global_transform(
            global_transform_object, mesh_scale, export_transform)
    else:
        global_transform = IDENTITY_TRANSFORM.copy()
    has_global_transform = not numpy.allclose(
        global_transform, IDENTITY_TRANSFORM, rtol=0.0, atol=TRANSFORM_TOLERANCE)

    entries = sort_entries_parent_first(entries, target_parents)

    if len(entries) == 0 and len(moved_indices) == 0 and not has_global_transform:
        raise ConfigError('bone_copy_target_armature',
                          f'骨架 `{target_armature.name}` 中既没有超出原骨架范围的额外骨骼，'
                          f'也没有与原骨架摆放松弛位置不同的骨骼，且「整体变换」对象为空或变换为单位矩阵\n'
                          f'额外骨骼可使用任意名称（如 `extra-a`），添加指向原骨骼的「复制变换」约束（拥有者和目标均为局部空间）时复制该原骨骼的运动')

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
        buffers['BoneTrack'] = build_index_buffer(pack_damped_track_entries(entries))

    global_info = ' with global object transform' if has_global_transform else ''
    track_count = sum(1 for entry in entries
                      if entry.damped_track_target is not None and entry.damped_track_influence > 0.0)
    print(f'Bone copy module: {len(entries)} extra bone(s), {track_count} damped track constraint(s), '
          f'{len(moved_indices)} affected original bone(s), '
          f'{original_bone_count} original bone(s){global_info}')

    return buffers, BoneCopyData(
        original_bone_count=original_bone_count,
        entries=entries,
        moved_indices=moved_indices,
        global_transform=global_transform)
