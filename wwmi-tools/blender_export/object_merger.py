import re
import bpy

from typing import List, Dict, Union, Optional
from dataclasses import dataclass, field
from enum import Enum
from textwrap import dedent

from ..addon.exceptions import ConfigError

from ..migoto_io.blender_interface.collections import *
from ..migoto_io.blender_interface.objects import *

from ..migoto_io.blender_tools.meshes import bake_tangent_data
from ..migoto_io.blender_tools.modifiers import apply_modifiers_for_object_with_shape_keys
from ..migoto_io.blender_tools.vertex_groups import fill_gaps_in_vertex_groups

from ..extract_frame_data.metadata_format import ExtractedObject

from .bone_copy import build_extra_bone_index_map, parse_original_bone_index


class SkeletonType(Enum):
    Merged = 'Merged'
    PerComponent = 'Per-Component'


@dataclass
class TempObject:
    name: str
    object: bpy.types.Object
    vertex_count: int = 0
    index_count: int = 0
    index_offset: int = 0
    material: dict = None
    # Name of the parent object (only set if the parent is also exported from the
    # same collection). Used to detect mutual-exclusion parent/child groups for List GUI.
    parent: str = None


@dataclass
class MergedObjectComponent:
    objects: List[TempObject]
    vertex_count: int = 0
    index_count: int = 0
    index_offset: int = 0
    blend_remap_id: int = -1
    blend_remap_vg_count: int = 0
    material: dict = None
    
    def get_object(self, object_name):
        for obj in self.objects:
            if obj.name == object_name:
                return obj


@dataclass
class MergedObjectShapeKeysBatch:
    vertex_count: int = field(default_factory=list)
    vertex_offset: int = field(default_factory=list)


@dataclass
class MergedObjectShapeKeys:
    vertex_count: int = 0
    batches: list[MergedObjectShapeKeysBatch] = field(default_factory=list)


@dataclass
class MergedObject:
    object: bpy.types.Object
    components: List[MergedObjectComponent]
    shapekeys: MergedObjectShapeKeys
    skeleton_type: SkeletonType
    vertex_count: int = 0
    index_count: int = 0
    vg_count: int = 0
    blend_remap_count: int = 0


@dataclass
class ObjectMerger:
    # Input
    context: bpy.types.Context
    extracted_object: ExtractedObject
    ignore_nested_collections: bool
    ignore_hidden_collections: bool
    ignore_hidden_objects: bool
    ignore_muted_shape_keys: bool
    apply_modifiers: bool
    collection: str
    skeleton_type: SkeletonType
    add_missing_vertex_groups: bool = False
    fill_missing_mesh_data: bool = False
    # If enabled, direct child collections of the Components collection define components
    # (id is the first number in the collection name), everything else is matched by object name
    component_from_collections: bool = False
    # If enabled, per-object tangents are calculated from the chosen UV layer and baked
    # into mesh corner attributes before join (no extra UV layer is created)
    bake_tangent_data: bool = False
    # Optional per-component UV layer name to calculate tangents from when `bake_tangent_data`
    # is enabled ({component_id: uv_layer_name})
    tangent_uv_map: Optional[Dict[int, str]] = None
    # If enabled, vertex groups of the extra bones (arbitrary names, `553` or `553 copy 67`) are
    # kept in the merged object instead of being discarded, so their weights reference the indices
    # filled by the BoneCopy compute shader at runtime
    keep_extra_bone_vertex_groups: bool = False
    # Target armature used to collect extra bones and validate extra bone vertex groups
    extra_bone_armature: Optional[bpy.types.Object] = None
    # Output
    merged_object: MergedObject = field(init=False)
    # Unified extra bone name -> auto-assigned bone index, collected across all components
    extra_bone_indices: Dict[str, int] = field(init=False, default_factory=dict)
    # VG id of an extra bone in the merged object -> bone index stored in its name, only filled
    # when the two differ (blend indices are written with the VG id, so it has to be remapped)
    vertex_group_map: Dict[int, int] = field(init=False, default_factory=dict)

    def __post_init__(self):
        collection_was_hidden = collection_is_hidden(self.collection)
        unhide_collection(self.collection)

        self.initialize_components()
        try:
            self.import_objects_from_collection()
            self.finalize_temp_objects_geometry()
            if self.fill_missing_mesh_data:
                self.fill_missing_temp_objects_data()
            self.finalize_temp_objects_data()
            self.finalize_temp_objects_stats()
            self.prepare_tangent_data()
            self.pre_join_objects()
            self.build_merged_object()
        except Exception as e:
            self.remove_temp_objects()
            raise e
        
        if collection_was_hidden:
            hide_collection(self.collection)

    def initialize_components(self):
        self.components = []
        for component_id, component in enumerate(self.extracted_object.components): 
            self.components.append(
                MergedObjectComponent(
                    objects=[],
                    index_count=0,
                )
            )

    @staticmethod
    def get_component_id_from_name(object_name, component_pattern):
        """Component id parsed from the object name, or None if the name has no component markup."""
        match = component_pattern.findall(object_name.lower())
        if len(match) == 0:
            return None
        return int(match[0])

    @staticmethod
    def get_component_id_from_collection(collection_name):
        """Component id taken from the first number in the Components sub-collection name, or None if the name has no component id."""
        match = re.search(r'\d+', collection_name)
        if match is None:
            return None
        return int(match.group())

    def collect_object_component_ids(self, component_pattern):
        """Resolve component id of every candidate object, {object: component id or None}.

        Default mode: component id is parsed from the object name.
        Component By Collection mode: every direct child collection of the Components
        collection (including its nested collections) defines a component, and all other
        objects are still matched by their name.
        """
        object_component_ids = {}

        if not self.component_from_collections:
            for obj in get_collection_objects(self.collection, 
                                              recursive = not self.ignore_nested_collections, 
                                              skip_hidden_collections = self.ignore_hidden_collections):
                object_component_ids[obj] = self.get_component_id_from_name(obj.name, component_pattern)
            return object_component_ids

        for sub_collection in self.collection.children:
            if self.ignore_hidden_collections and not collection_is_visible(sub_collection):
                continue
            component_id = self.get_component_id_from_collection(sub_collection.name)
            if component_id is None:
                # Non-component sub-collections are ignored, their objects keep the object name matching
                continue
            nested_collections = [collection for collection in sub_collection.children_recursive 
                                  if not (self.ignore_hidden_collections and not collection_is_visible(collection))]
            for collection in [sub_collection] + nested_collections:
                for obj in collection.objects:
                    object_component_ids.setdefault(obj, component_id)

        # Objects outside of component sub-collections (directly in the Components collection
        # or in nested collections without component id) keep the object name matching
        for obj in get_collection_objects(self.collection, 
                                          recursive = True, 
                                          skip_hidden_collections = self.ignore_hidden_collections):
            if obj not in object_component_ids:
                object_component_ids[obj] = self.get_component_id_from_name(obj.name, component_pattern)

        return object_component_ids

    def import_objects_from_collection(self):

        num_objects = 0
        
        component_pattern = re.compile(r'.*component[_ -]*(\d+).*')

        object_component_ids = self.collect_object_component_ids(component_pattern)

        # First pass: collect eligible objects (respecting collection/visibility filters)
        eligible_objects = []
        for obj, component_id in object_component_ids.items():

            if component_id is None:
                continue

            if self.ignore_hidden_objects and object_is_hidden(obj):
                continue

            if obj.name.startswith('TEMP_'):
                continue
            
            if component_id >= len(self.components):
                raise ConfigError('object_source_folder', f'Metadata.json in specified folder is missing Component {component_id}!\nMost likely it contains sources for other object.')

            eligible_objects.append((obj, component_id))

        if len(eligible_objects) == 0:
            raise ValueError(f'No eligible `Component` objects found!')

        # Names of all exported objects, used to detect parent-child relationships
        # inside the detection collection (parent must itself be exported as well)
        exported_names = {obj.name for obj, _ in eligible_objects}

        for obj, component_id in eligible_objects:
            temp_obj = copy_object(self.context, obj, name=f'TEMP_{obj.name}', collection=self.collection)

            # Record the parent object's name only if the parent is also being
            # exported, so parent/child pairs form mutual exclusion groups
            parent_name = None
            if obj.parent is not None and obj.parent.name in exported_names:
                parent_name = obj.parent.name

            self.components[component_id].objects.append(TempObject(
                name=obj.name,
                object=temp_obj,
                parent=parent_name,
            ))

            num_objects += 1
        
        for component in self.components:
            component.objects.sort(key=lambda x: x.name)

    def finalize_temp_objects_geometry(self):
        for component_id, component in enumerate(self.components):
            for temp_object in component.objects:
                temp_obj = temp_object.object
                # Remove muted shape keys
                if self.ignore_muted_shape_keys and temp_obj.data.shape_keys:
                    muted_shape_keys = []
                    for shapekey_id in range(len(temp_obj.data.shape_keys.key_blocks)):
                        shape_key = temp_obj.data.shape_keys.key_blocks[shapekey_id]
                        if shape_key.mute:
                            muted_shape_keys.append(shape_key)
                    for shape_key in muted_shape_keys:
                        temp_obj.shape_key_remove(shape_key)
                # Modify temporary object
                with OpenObject(self.context, temp_obj, mode='OBJECT') as obj:
                    # Apply all transforms
                    bpy.ops.object.transform_apply(location = True, rotation = True, scale = True)
                    # Apply all modifiers
                    if self.apply_modifiers:
                        shapekey_pattern = re.compile(r'.*(?:deform|custom)[_ -]*(\d+).*')
                        apply_modifiers_for_object_with_shape_keys(self.context, None, False, shapekey_pattern)
                    # Triangulate (this step is crucial since export supports only triangles)
                    triangulate_object(self.context, obj)

    def fill_missing_temp_objects_data(self):
        pass

    def finalize_temp_objects_data(self):
        total_vg_count = sum([component.vg_count for component in self.extracted_object.components])
        extra_vg_names = set()

        # First pass: drop ignored / unwanted groups and collect extra bone VG names of every object
        for component_id, component in enumerate(self.components):
            for temp_object in component.objects:
                temp_obj = temp_object.object
                if self.add_missing_vertex_groups:
                    ignore_predicate = None
                    if self.keep_extra_bone_vertex_groups and self.skeleton_type == SkeletonType.Merged:
                        ignore_predicate = lambda name: parse_original_bone_index(name, total_vg_count) is None
                    fill_gaps_in_vertex_groups(
                        self.context, temp_obj, internal_call=True, ignore_predicate=ignore_predicate)
                vertex_groups = list(get_vertex_groups(temp_obj))
                if self.skeleton_type == SkeletonType.Merged:
                    ignore_list = []
                    for vg in vertex_groups:
                        if 'ignore' in vg.name.lower():
                            ignore_list.append(vg)
                            continue
                        if parse_original_bone_index(vg.name, total_vg_count) is not None:
                            continue
                        if self.keep_extra_bone_vertex_groups:
                            extra_vg_names.add(vg.name)
                            continue
                        ignore_list.append(vg)
                elif self.skeleton_type == SkeletonType.PerComponent:
                    extracted_component = self.extracted_object.components[component_id]
                    total_vg_count_component = len(extracted_component.vg_map)
                    ignore_list = [vg for vg in vertex_groups
                                   if 'ignore' in vg.name.lower() or vg.index >= total_vg_count_component]
                remove_vertex_groups(temp_obj, ignore_list)

        # Collect all extra bones of all components first, then assign one unified index per name
        if self.keep_extra_bone_vertex_groups and self.skeleton_type == SkeletonType.Merged:
            self.extra_bone_indices = build_extra_bone_index_map(
                self.extra_bone_armature, total_vg_count, extra_vg_names)

        # Second pass: rename VGs to canonical bone index names so joining merges equal bones
        # across components regardless of their original vertex group order
        for component_id, component in enumerate(self.components):
            for temp_object in component.objects:
                temp_obj = temp_object.object
                names_by_index = {}
                if self.skeleton_type == SkeletonType.Merged:
                    for vg in get_vertex_groups(temp_obj):
                        original_index = parse_original_bone_index(vg.name, total_vg_count)
                        if original_index is not None:
                            names_by_index[vg.index] = str(original_index)
                        elif self.keep_extra_bone_vertex_groups:
                            extra_index = self.extra_bone_indices.get(vg.name)
                            names_by_index[vg.index] = str(extra_index if extra_index is not None else vg.index)
                        else:
                            names_by_index[vg.index] = str(vg.index)
                else:
                    for vg in get_vertex_groups(temp_obj):
                        names_by_index[vg.index] = str(vg.index)

                # Rename via temporary unique names to avoid collisions while swapping names
                for position, vg in enumerate(get_vertex_groups(temp_obj)):
                    vg.name = f'__bone_vg_tmp_{position}__'
                for vg in get_vertex_groups(temp_obj):
                    name = names_by_index.get(vg.index)
                    if name is not None:
                        vg.name = name

    def finalize_temp_objects_stats(self):
        index_offset = 0
        for component_id, component in enumerate(self.components):
            component.index_offset = index_offset
            for temp_object in component.objects:
                temp_obj = temp_object.object
                # Calculate vertex count of temporary object
                temp_object.vertex_count = len(temp_obj.data.vertices)
                # Calculate index count of temporary object, IB stores 3 indices per triangle
                temp_object.index_count = len(temp_obj.data.polygons) * 3
                # Set index offset of temporary object to global index_offset
                temp_object.index_offset = index_offset
                # Update global index_offset
                index_offset += temp_object.index_count
                # Update vertex and index count of custom component
                component.vertex_count += temp_object.vertex_count
                component.index_count += temp_object.index_count

    def remove_temp_objects(self):
        for component_id, component in enumerate(self.components):
            for temp_object in component.objects:
                remove_mesh(temp_object.object.data)

    def prepare_tangent_data(self):
        """Calculate tangents of each TEMP object from its own UV layer before joining.

        After join there is only one mesh and one set of UV layers, so per-object tangent
        bases (each object calculated from its own UV) can only be preserved by calculating
        them before joining. The result is stored in mesh corner attributes, which survive
        joining and don't consume one of the 8 UV layer slots.
        The source UV layer is taken from `tangent_uv_map` by component id when
        provided, otherwise the object's active UV is used.
        """
        if not self.bake_tangent_data:
            return
        for component_id, component in enumerate(self.components):
            source_uv_name = None
            if self.tangent_uv_map is not None:
                source_uv_name = self.tangent_uv_map.get(component_id, 'TEXCOORD.xy')
            for temp_object in component.objects:
                bake_tangent_data(temp_object.object.data, source_uv_name)

    def pre_join_objects(self):
        """Hook called before joining TEMP objects. Override in subclasses to collect per-object data."""
        pass

    def build_merged_object(self):

        merged_object = []
        vertex_count, index_count = 0, 0
        for component in self.components:
            for temp_object in component.objects:
                merged_object.append(temp_object.object)
            vertex_count += component.vertex_count
            index_count += component.index_count
            
        join_objects(self.context, merged_object)

        obj = merged_object[0]

        rename_object(obj, 'TEMP_EXPORT_OBJECT')

        deselect_all_objects()
        select_object(obj)
        set_active_object(bpy.context, obj)

        self.merged_object = MergedObject(
            object=obj,
            components=self.components,
            vertex_count=len(obj.data.vertices),
            index_count=len(obj.data.polygons) * 3,
            vg_count=len(get_vertex_groups(obj)),
            shapekeys=MergedObjectShapeKeys(),
            skeleton_type=self.skeleton_type,
        )

        # After join, canonical numeric VG names are the target bone indices; final VG ids can
        # differ (extra bone groups start at the next free Blender VG id), remap them on export
        self.vertex_group_map = {}
        if self.keep_extra_bone_vertex_groups and self.skeleton_type == SkeletonType.Merged:
            for vg in get_vertex_groups(obj):
                try:
                    bone_index = int(vg.name)
                except ValueError:
                    continue
                if vg.index != bone_index:
                    self.vertex_group_map[vg.index] = bone_index

        if vertex_count != self.merged_object.vertex_count:
            raise ValueError('vertex_count mismatch between merged object and its components')

        if index_count != self.merged_object.index_count:
            raise ValueError('index_count mismatch between merged object and its components')
