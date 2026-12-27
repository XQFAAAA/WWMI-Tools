import time
import shutil
import json
import re
import os
import subprocess

from ..libs.unidecode import unidecode

from typing import List, Dict, Union, Optional
from dataclasses import dataclass, field

from ..addon.exceptions import ConfigError

from ..migoto_io.blender_interface.utility import *
from ..migoto_io.blender_interface.collections import *
from ..migoto_io.blender_interface.objects import *
from ..migoto_io.blender_interface.mesh import *
from ..migoto_io.blender_tools.meshes import *
from ..migoto_io.data_model.byte_buffer import NumpyBuffer
from ..migoto_io.data_model.data_model import DataModel
from ..migoto_io.data_model.dxgi_format import DXGIFormatIndex

from ..extract_frame_data.metadata_format import read_metadata, ExtractedObject

from .object_merger import ObjectMerger, SkeletonType, MergedObject, MergedObjectShapeKeysBatch, TempObject
from .bone_copy import BoneCopyData, build_bone_buffers
from .tangent_uv_detector import detect_tangent_uv_layers
from .metadata_collector import Version, ModInfo
from .texture_collector import Texture, get_textures
from .ini_maker import IniMaker

from .data_models.data_model_wwmi import DataModelWWMI

# Image file extensions that may appear in a Blender image name; these are stripped
# when deriving the exported texture name. Blender's '.001' duplicate suffix is kept
# (so distinct textures like 'red' and 'red.dds.001' stay separate), but an extension
# sitting before it (e.g. the '.dds' in 'red.dds.001') is stripped as well.
_IMAGE_EXTENSIONS = {
    '.dds', '.png', '.tga', '.tif', '.tiff', '.jpg', '.jpeg',
    '.bmp', '.exr', '.hdr', '.webp', '.gif', '.psd',
}


def _nudge_alpha_byte(buf, index):
    """Nudge a single alpha byte away from its current value (~13/255, i.e.
    +-0.05 in 0-1 space) so the alpha channel is not uniform after conversion."""
    a = buf[index]
    new_a = min(255, a + 13) if a < 128 else max(0, a - 13)
    if new_a != a:
        buf[index] = new_a


class Fatal(Exception): pass


data_models: Dict[str, DataModel] = {
    'WWMI': DataModelWWMI(),
}

# Compute shaders that build extra / displaced bones of the merged skeleton
BONE_SHADERS_PATH = Path(os.path.realpath(__file__)).parent.parent / 'templates' / 'skeleton'
BONE_SHADER_FILES = ('BoneMove.hlsl', 'BoneGlobalTransform.hlsl', 'BoneCopy.hlsl')


class ObjectMergerWWMI(ObjectMerger):
    def __init__(self, **kwargs):
        self._texture_mode = kwargs.pop('texture_mode', 'DHASH')
        self._shader_texture_usage = kwargs.pop('shader_texture_usage', None)
        # Menu Switch (菜单切换) nodes collected from material node groups
        self._menu_switches = []
        # Blender node objects backing each switch, used for identity-based dedup
        self._menu_switch_nodes = []
        super().__init__(**kwargs)

    @staticmethod
    def is_menu_switch_node(node):
        """Detect Blender's native Menu Switch node (GeometryNodeMenuSwitch)."""
        if node is None:
            return False
        if getattr(node, 'type', '') == 'MENU_SWITCH':
            return True
        bid = getattr(node, 'bl_idname', '') or ''
        return 'menuswitch' in bid.lower()

    @staticmethod
    def _trace_to_image(socket):
        """Trace a socket upstream through reroute (转接) nodes to an image node.
        Returns the image or None."""
        if not socket.is_linked:
            return None
        link = socket.links[0]
        if link.is_muted:
            return None
        from_node = link.from_node
        seen = set()
        while getattr(from_node, 'type', '') == 'REROUTE' and from_node.inputs[0].is_linked:
            if from_node in seen:
                break
            seen.add(from_node)
            link = from_node.inputs[0].links[0]
            if link.is_muted:
                break
            from_node = link.from_node
        if getattr(from_node, 'type', '') != 'TEX_IMAGE' or getattr(from_node, 'mute', False):
            return None
        return getattr(from_node, 'image', None)

    @staticmethod
    def _image_base_name(image_name):
        """Strip the real file extension from a Blender image name.

        Blender appends a duplicate suffix (e.g. '.001') when several datablocks
        share a name, so 'tex.dds.001' points at the file 'tex.dds'. In that case
        the extension sits before the duplicate suffix, so look past a trailing
        non-image suffix and strip an image extension found there too, while keeping
        the duplicate suffix itself so distinct datablocks stay separate.
        """
        stem, ext = os.path.splitext(image_name)
        if not stem:
            return image_name
        if ext.lower() in _IMAGE_EXTENSIONS:
            return stem
        inner_stem, inner_ext = os.path.splitext(stem)
        if inner_stem and inner_ext.lower() in _IMAGE_EXTENSIONS:
            return inner_stem + ext
        return image_name

    @staticmethod
    def _image_export_names(base_name):
        sanitized = re.sub(r'[^a-zA-Z0-9_\-]', '_', base_name)
        has_non_ascii = any(ord(c) > 127 for c in base_name)
        if has_non_ascii:
            ascii_name = unidecode(base_name).replace(' ', '')
            sanitized_ascii = re.sub(r'[^a-zA-Z0-9_\-]', '_', ascii_name)
            return sanitized_ascii, sanitized_ascii + '.dds'
        return sanitized, base_name + '.dds'

    @staticmethod
    def _sanitize_switch_identifier(label):
        sanitized = re.sub(r'[^a-zA-Z0-9_\-]', '_', label)
        has_non_ascii = any(ord(c) > 127 for c in label)
        if has_non_ascii:
            ascii_name = unidecode(label).replace(' ', '')
            sanitized = re.sub(r'[^a-zA-Z0-9_\-]', '_', ascii_name)
        return sanitized

    def _register_menu_switch(self, node, all_images, slot_data_entry):
        """Register a Menu Switch node (deduplicated by node object identity, so two
        different nodes with the same name stay separate), trace all its input images
        and add them to all_images so they get exported.
        Returns the switch dict or None if it has no usable image inputs."""
        # Deduplicate by node identity (underlying data pointer), not by name:
        # the same physical node feeding multiple slots is one switch, but
        # distinct same-named nodes are separate.
        node_ptr = node.as_pointer()
        for i, sw_node in enumerate(self._menu_switch_nodes):
            if sw_node.as_pointer() == node_ptr:
                return self._menu_switches[i]

        index = len(self._menu_switches)
        label = (getattr(node, 'label', None) or '').strip()
        if label:
            # Custom label: prefix with "Switch_" so the resource/pool/variable names
            # (ResourceTextureSwitch_<label>, ...) never collide with regular image
            # resources (ResourceTexture<label>)
            identifier = f"Switch_{self._sanitize_switch_identifier(label)}"
            display_name = label
        else:
            # No custom label: use indexed name (Switch0, Switch1, ...)
            identifier = f'Switch{index}'
            display_name = identifier

        # Ensure identifier uniqueness in case two nodes share the same custom label
        used_identifiers = {sw['identifier'] for sw in self._menu_switches}
        if identifier in used_identifiers:
            base = identifier
            suffix = 1
            while f'{base}_{suffix}' in used_identifiers:
                suffix += 1
            identifier = f'{base}_{suffix}'

        input_resources = []
        input_dds = []
        # Menu Switch: inputs[0] is the "Menu" selector socket, the rest are data inputs
        for input_idx, input_socket in enumerate(node.inputs):
            if input_idx == 0:
                continue
            if (input_socket.name or '').strip().lower() in ('menu', '菜单'):
                continue
            image = self._trace_to_image(input_socket)
            if image is None:
                continue
            base_name = self._image_base_name(image.name)
            resource_name, dds_export_name = self._image_export_names(base_name)
            input_resources.append(resource_name)
            input_dds.append(dds_export_name)
            if dds_export_name not in all_images:
                all_images[dds_export_name] = {
                    'image': image,
                    'dds_export_name': dds_export_name,
                    'resource_name': resource_name,
                    'hash': slot_data_entry.get('hash', ''),
                    'dhash': slot_data_entry.get('dhash', ''),
                    'width': slot_data_entry.get('width', 0),
                    'height': slot_data_entry.get('height', 0),
                }

        if not input_resources:
            return None

        switch = {
            'node_name': node.name,
            'index': index,
            'identifier': identifier,
            'display_name': display_name,
            'inputs': input_resources,
            'input_dds': input_dds,
            'pool_size': len(input_resources),
        }
        self._menu_switch_nodes.append(node)
        self._menu_switches.append(switch)
        return switch


    def finalize_temp_objects_geometry(self):
        super().finalize_temp_objects_geometry()
        # SLOT/HASH_NG/DHASH_NG modes separate multi-material objects before merging so each
        # resulting object carries a single material for material scanning.
        if self._texture_mode in ('SLOT', 'HASH_NG', 'DHASH_NG'):
            self._separate_objects_by_material()

    def _separate_objects_by_material(self):
        """Split each TEMP object that uses multiple materials into one object per
        material (bpy.ops.mesh.separate preserves vertex groups, shape keys and UVs)."""
        for component in self.components:
            new_temp_objects = []
            for temp_object in component.objects:
                temp_obj = temp_object.object
                used_material_indices = {polygon.material_index for polygon in temp_obj.data.polygons}
                if len(used_material_indices) <= 1:
                    new_temp_objects.append(temp_object)
                    continue
                existing_objects = set(bpy.data.objects.keys())
                with OpenObject(self.context, temp_obj, mode='EDIT') as obj:
                    bpy.ops.mesh.select_all(action='SELECT')
                    bpy.ops.mesh.separate(type='MATERIAL')
                    # Exit edit mode so the separated mesh is flushed back to the
                    # object data. Otherwise later stats/merge steps read stale
                    # pre-separation data and the original object keeps its full
                    # geometry (duplicating the separated parts).
                    bpy.ops.object.mode_set(mode='OBJECT')
                # The original object keeps the first material's faces; Blender creates
                # one sibling object per remaining material in the same collection.
                new_temp_objects.append(temp_object)
                for obj_name in bpy.data.objects.keys():
                    if obj_name not in existing_objects:
                        sibling = bpy.data.objects[obj_name]
                        sibling_name = obj_name[5:] if obj_name.startswith('TEMP_') else obj_name
                        new_temp_objects.append(TempObject(
                            name=sibling_name,
                            object=sibling,
                            parent=temp_object.parent,
                        ))
            component.objects = new_temp_objects

    def fill_missing_temp_objects_data(self):
        objects = [temp_object.object for component in self.components for temp_object in component.objects]
        self.fill_missing_data(objects)

    def pre_join_objects(self):
        if self._texture_mode in ('SLOT', 'HASH_NG', 'DHASH_NG'):
            self._collect_slot_material_info()

    def _collect_slot_material_info(self):
        """Collect material info from TempObjects for slot mode export."""
        if self._shader_texture_usage is None:
            return

        shader_texture_usage = self._shader_texture_usage

        # Regex for node group name matching: Cn-ps=xxx
        node_group_pattern = re.compile(r'C(\d+)-ps=([0-9a-fA-F]+)')

        # Collect all unique images across all components for slot_textures
        all_images = {}  # key: dds_export_name, value: dict with image info
        # One entry per texture hash for HASH_NG mode: a single image wired into multiple
        # node groups maps to several hashes, each of which needs its own override.
        hash_ng_overrides = {}  # key: hash, value: dict with image info

        # Warnings to show after export
        self._slot_warnings = []

        for component_index, component in enumerate(self.components):
            for temp_object in component.objects:
                obj = temp_object.object

                obj_name = obj.name
                if obj_name.startswith('TEMP_'):
                    obj_name = obj_name[5:]

                # Component id is defined by the component this object belongs to (parsed from
                # object name in default mode, from sub-collection name in collection mode)
                obj_component_id = str(component_index)

                # Use object's component id to look up ShaderTextureUsage.json
                component_key = f"Component {obj_component_id}"
                component_data = shader_texture_usage.get(component_key, {})
                if not component_data:
                    continue

                # Track node groups by ps key for duplicate detection (last overwrites)
                # Same ps under the same Component should only be processed once
                seen_node_group_keys = {}  # key: ps_value, value: index in material_info['node_groups']

                material_info = {
                    'material_name': None,
                    'material_index': obj_component_id,
                    'node_groups': [],
                }

                # Only scan the first material on this object for matching node groups.
                # Warn but do not abort the export if the object has multiple materials.
                object_materials = [m for m in obj.data.materials if m is not None]
                if len(object_materials) > 1:
                    self._slot_warnings.append(
                        f"Object '{obj_name}' has {len(object_materials)} materials; "
                        f"only the first material is scanned for node groups"
                    )
                for mat in object_materials[:1]:
                    if not mat.use_nodes:
                        continue
                    for node in mat.node_tree.nodes:
                        if node.type != 'GROUP':
                            continue
                        if node.node_tree is None:
                            continue
                        # Check if node group is muted (M key toggles mute)
                        if node.mute:
                            continue
                        ng_match = node_group_pattern.search(node.node_tree.name)
                        if not ng_match:
                            continue

                        ng_component_index = ng_match.group(1)
                        ps_value = ng_match.group(2)

                        # The node group's C{index} prefix must match the component id
                        # taken from the object name (or sub-collection name), so renaming
                        # the control object (Component 3 / Component 4) or moving it to
                        # another component collection selects which node group is
                        # exported - same behavior for SLOT and HASH_NG modes.
                        if int(ng_component_index) != int(obj_component_id):
                            continue

                        # Check if this node group exists in ShaderTextureUsage.json for this component
                        ps_key = f"ps={ps_value}"
                        found_vs_key = None
                        for vs_key_iter, ps_dict in component_data.items():
                            if ps_key in ps_dict:
                                found_vs_key = vs_key_iter
                                break
                        if found_vs_key is None:
                            print(f"Warning: Node group '{node.node_tree.name}' not found in ShaderTextureUsage files "
                                  f"({component_key}, {ps_key}). Skipping.")
                            continue

                        node_group_info = {
                            'name': node.node_tree.name,
                            'component_index': int(ng_component_index),
                            'ps': ps_value,
                            'vs_key': found_vs_key,
                            'inputs': [],
                        }

                        # Iterate over node group inputs
                        for input_socket in node.inputs:
                            input_name = input_socket.name
                            # Only process ps-t inputs, skip ps-t alpha inputs
                            if not input_name.startswith('ps-t') or 'alpha' in input_name.lower():
                                continue

                            # Check if input is linked and the link is active
                            if not input_socket.is_linked:
                                continue

                            link = input_socket.links[0]
                            if link.is_muted:
                                continue
                            from_node = link.from_node

                            # Trace upstream through reroute (转接) nodes until an image node is reached
                            seen = set()
                            while from_node.type == 'REROUTE' and from_node.inputs[0].is_linked:
                                if from_node in seen:
                                    break
                                seen.add(from_node)
                                link = from_node.inputs[0].links[0]
                                if link.is_muted:
                                    break
                                from_node = link.from_node

                            # Menu Switch node (Blender native): bind the slot to the switch
                            # resource and collect all images connected to the switch's inputs
                            if self.is_menu_switch_node(from_node):
                                base_match = re.match(r'ps-t\d+', input_name)
                                base_input_name = base_match.group(0) if base_match else input_name
                                slot_data = shader_texture_usage[component_key][found_vs_key][ps_key]
                                format_enum = None
                                if base_input_name in slot_data:
                                    format_str = slot_data[base_input_name].get('format', '')
                                    if format_str:
                                        try:
                                            format_enum = DXGIFormatIndex[format_str]
                                        except KeyError:
                                            print(f"Warning: Unknown format '{format_str}' for {input_name}")
                                slot_data_entry = slot_data.get(base_input_name, {})
                                switch = self._register_menu_switch(from_node, all_images, slot_data_entry)
                                if switch is None:
                                    continue
                                node_group_info['inputs'].append({
                                    'slot': base_input_name,
                                    'format': format_enum,
                                    'image': None,
                                    'dds_export_name': switch['input_dds'][0],
                                    'resource_name': switch['identifier'],
                                    'hash': slot_data_entry.get('hash', ''),
                                    'dhash': slot_data_entry.get('dhash', ''),
                                    'width': 0,
                                    'height': 0,
                                })
                                # HASH_NG mode: the slot hash must point at the switch alias
                                # instead of a single texture, so the texture ListGUI picks
                                # at runtime is the one bound to this hash.
                                hash_value = slot_data_entry.get('hash', '')
                                if hash_value and hash_value not in hash_ng_overrides:
                                    hash_ng_overrides[hash_value] = {
                                        'dds_export_name': switch['input_dds'][0],
                                        'resource_name': switch['identifier'],
                                        'hash': hash_value,
                                    }
                                continue

                            # Check if the source is an image texture node
                            if from_node.type != 'TEX_IMAGE':
                                continue

                            # Check if the image node is muted (Ctrl+Alt+RMB toggles mute)
                            if from_node.mute:
                                continue

                            image = from_node.image
                            if image is None:
                                continue

                            # Calculate base_name from image name. Only a real file
                            # extension is stripped; Blender's '.001' duplicate suffix is
                            # kept, but an extension sitting before it (e.g. the '.dds' in
                            # 'tex.dds.001') is stripped too, so the export name stays in
                            # sync with the name written to the ini.
                            base_name = self._image_base_name(image.name)

                            # Determine format from ShaderTextureUsage.json.
                            # Node group inputs carry a format suffix
                            # (e.g. 'ps-t0: BC7_UNORM_SRGB'), while
                            # ShaderTextureUsage.json is keyed by the base slot name (ps-t0).
                            base_match = re.match(r'ps-t\d+', input_name)
                            base_input_name = base_match.group(0) if base_match else input_name
                            format_enum = None
                            slot_data = shader_texture_usage[component_key][found_vs_key][ps_key]
                            if base_input_name in slot_data:
                                format_str = slot_data[base_input_name].get('format', '')
                                if format_str:
                                    try:
                                        format_enum = DXGIFormatIndex[format_str]
                                    except KeyError:
                                        print(f"Warning: Unknown format '{format_str}' for {input_name}")

                            # Generate resource_name and dds_export_name: use unidecode if non-ASCII
                            sanitized = re.sub(r'[^a-zA-Z0-9_\-]', '_', base_name)
                            has_non_ascii = any(ord(c) > 127 for c in base_name)
                            if has_non_ascii:
                                ascii_name = unidecode(base_name).replace(' ', '')
                                sanitized_ascii = re.sub(r'[^a-zA-Z0-9_\-]', '_', ascii_name)
                                dds_export_name = sanitized_ascii + '.dds'
                                resource_name = sanitized_ascii
                            else:
                                dds_export_name = base_name + '.dds'
                                resource_name = sanitized

                            slot_data_entry = slot_data.get(base_input_name, {})
                            input_info = {
                                'slot': base_input_name,
                                'format': format_enum,
                                'image': image,
                                'dds_export_name': dds_export_name,
                                'resource_name': resource_name,
                                'hash': slot_data_entry.get('hash', ''),
                                'dhash': slot_data_entry.get('dhash', ''),
                                'width': slot_data_entry.get('width', 0),
                                'height': slot_data_entry.get('height', 0),
                            }
                            node_group_info['inputs'].append(input_info)

                            # Add to all_images (deduplicate by dds_export_name)
                            if dds_export_name not in all_images:
                                all_images[dds_export_name] = {
                                    'image': image,
                                    'dds_export_name': dds_export_name,
                                    'resource_name': resource_name,
                                    'hash': slot_data_entry.get('hash', ''),
                                    'dhash': slot_data_entry.get('dhash', ''),
                                    'width': slot_data_entry.get('width', 0),
                                    'height': slot_data_entry.get('height', 0),
                                }

                            # HASH_NG mode: keep one entry per hash so a single image wired
                            # into multiple node groups (different hashes) still gets an
                            # override section for every hash, not just the first one.
                            hash_value = slot_data_entry.get('hash', '')
                            if hash_value and hash_value not in hash_ng_overrides:
                                hash_ng_overrides[hash_value] = {
                                    'dds_export_name': dds_export_name,
                                    'resource_name': resource_name,
                                    'hash': hash_value,
                                }

                        if node_group_info['inputs']:
                            if ps_value in seen_node_group_keys:
                                # Same ps under this Component: overwrite (keep last)
                                old_index = seen_node_group_keys[ps_value]
                                old_ng = material_info['node_groups'][old_index]
                                self._slot_warnings.append(
                                    f"Duplicate ps={ps_value} on object '{obj_name}' "
                                    f"for Component {obj_component_id}: '{node_group_info['name']}' overwrites '{old_ng['name']}'"
                                )
                                material_info['node_groups'][old_index] = node_group_info
                            else:
                                seen_node_group_keys[ps_value] = len(material_info['node_groups'])
                                material_info['node_groups'].append(node_group_info)

                # Attach material to temp_object
                temp_object.material = material_info

        # Store slot_textures for later use
        self._slot_textures = list(all_images.values())
        # Per-hash texture entries for HASH_NG mode override sections
        self._hash_ng_overrides = list(hash_ng_overrides.values())

        print(f"Slot mode: collected {len(self._slot_textures)} unique textures across {len(self.components)} components")

    @staticmethod
    def fill_missing_data(objects):
        verts_dict, center, scale = None, None, None
        try:
            for object in objects:
                mesh = object.data
                # Fill missing COLOR
                if not mesh.attributes.get('COLOR', None):
                    data = numpy.zeros((len(mesh.loops), 4), dtype=numpy.float32)
                    data[:, 1] = 0.25
                    data[:, 3] = 1.0
                    create_color_attribute(mesh, 'COLOR', data)
                # Fill missing COLOR1
                if not mesh.attributes.get('COLOR1', None):
                    data = numpy.zeros((len(mesh.loops), 4), dtype=numpy.float32)
                    create_color_attribute(mesh, 'COLOR1', data)
                # Fill missing TEXCOORD.xy
                if not mesh.uv_layers.get('TEXCOORD.xy'):
                    create_uv_layer(mesh, 'TEXCOORD.xy')
                # Fill missing TEXCOORD1.xy
                if not mesh.uv_layers.get('TEXCOORD1.xy'):
                    copy_uv_layer(mesh, 'TEXCOORD.xy', 'TEXCOORD1.xy')
                # Fill missing TEXCOORD2.xy
                if not mesh.uv_layers.get('TEXCOORD2.xy'):
                    if verts_dict is None:
                        verts_dict = collect_vertices([object.data for object in objects])
                        # Compute bounding box from all parts
                        center, scale = compute_bounding_box_from_frontal_projection(verts_dict)
                    # Generate UV using pre-collected vertices
                    create_uv_layer_from_frontal_projection(
                        mesh=mesh,
                        verts=verts_dict[mesh],
                        center=center,
                        scale=scale,
                        uv_layer_name='TEXCOORD2.xy'
                    )
        except Exception as e:
            raise ValueError(f"Failed to fill missing data for temp object `{object.name}`: {str(e)}")


# TODO: Add support of export of unhandled semantics from vertex attributes
class ModExporter:
    extracted_object: ExtractedObject
    merged_object: MergedObject
    buffers: Dict[str, NumpyBuffer]
    textures: List[Texture] = {}
    ini: IniMaker
    slot_textures: List[Dict] = None
    _slot_warnings: List[str] = None
    # Extra bones (bone copy / bone displacement) exported from the skeleton object
    bone_copy: Optional[BoneCopyData] = None
    # VG id of an extra bone in the merged object -> bone index stored in its name
    vertex_group_map: Dict[int, int] = {}
    # Unified extra bone name -> auto-assigned bone index collected across all components
    extra_bone_indices: Dict[str, int] = {}

    def __init__(self, context, cfg, excluded_buffers: List[str]):
        self.context = context
        self.cfg = cfg
        self.excluded_buffers = excluded_buffers
        self._slot_warnings = []
        self._hash_ng_overrides = []
        self._shader_texture_usage = None
        self._menu_switches = []

        # {component_id: uv_layer_name} detected from the object sources VB tangents
        # (Tangent = Object Sources mode only)
        self.tangent_uv_map = None

        self.object_source_folder = resolve_path(cfg.object_source_folder)
        self.mod_output_folder = resolve_path(cfg.mod_output_folder)
        self.meshes_path = self.mod_output_folder / 'Meshes'
        self.meshes_path.mkdir(parents=True, exist_ok=True)
        self.textures_path = self.mod_output_folder / 'Textures'
        self.textures_path.mkdir(parents=True, exist_ok=True)
        self.local_mod_logo_path = self.textures_path / 'Logo.dds'

    @property
    def bone_copy_enabled(self) -> bool:
        return (self.cfg.bone_copy_origin_armature is not None
                and self.cfg.bone_copy_target_armature is not None
                and self.cfg.mod_skeleton_type == 'MERGED_INSTANCE')

    def export_mod(self):
    
        self.verify_config()

        start_time = time.time()
        print(f"Mod export started for '{self.cfg.component_collection.name}' object")

        if self.cfg.custom_template_live_update:
            self.cfg.partial_export = False
            self.cfg.write_ini = True

        try:
            self.extracted_object = read_metadata(self.object_source_folder / 'Metadata.json')
        except FileNotFoundError:
            raise ConfigError('object_source_folder', 'Specified folder is missing Metadata.json!')
        except Exception as e:
            raise ConfigError('object_source_folder', f'Failed to load Metadata.json:\n{e}')

        if self.cfg.tangent_source == 'OBJECT_SOURCES':
            try:
                self.tangent_uv_map = self.get_tangent_uv_map()
            except Exception as e:
                raise ConfigError('object_source_folder', f'Failed to detect tangent UV layers:\n{e}')

        user_context = get_user_context(self.context)

        try:
            self.build_merged_object()
        except ConfigError as e:
            raise e
        except Exception as e:
            raise ConfigError('component_collection', f'Failed to create merged object from collection:\n{e}')

        try:
            self.build_data_buffers()
        except Exception as e:
            raise e
        finally:
            if self.cfg.remove_temp_object:
                remove_mesh(self.merged_object.object.data)
            set_user_context(self.context, user_context)

        if not self.cfg.partial_export:
            try:
                # Only dHash mode reads dhash from the filename; SLOT/HASH_NG/DHASH_NG rely
                # on ShaderTextureUsage.json and tolerate old extraction naming.
                self.textures = get_textures(
                    self.object_source_folder, [],
                    strict=self.cfg.texture_mode == 'DHASH',
                )
            except Exception as e:
                raise ConfigError('object_source_folder', f"""
                    Specified sources folder contains textures with unknown or outdated name format!

                    This is required for dHash mode to read texture dhash from filenames.
                    Please extract the object again from a new frame dump with this WWMI Tools version.

                    Error: {e}
                """)

            if self.cfg.write_ini:
                try:
                    self.build_mod_ini()
                except FileNotFoundError:
                    raise ConfigError('custom_template_source', f'Specified custom template file not found!')
                except Exception as e:
                    raise ConfigError('use_custom_template', f'Failed to build mod.ini from ini template:\n{e}')

        if self.cfg.custom_template_live_update:
            print(f'Total live ini template initialization time: {time.time() - start_time :.3f}s')
            return

        try:
            self.write_files()
        except Exception as e:
            raise ConfigError('mod_output_folder', f'Failed to write files to mod folder:\n{e}')

        print(f'Total mod export time: {time.time() - start_time :.3f}s')

    def verify_config(self):
        if self.cfg.component_collection is None:
            raise ConfigError('component_collection', f'Components collection is not specified!')
        if self.cfg.component_collection not in list(get_scene_collections()):
            raise ConfigError('component_collection', f'Collection "{self.cfg.component_collection.name}" is not a member of "Scene Collection"!')
        origin_armature = self.cfg.bone_copy_origin_armature
        target_armature = self.cfg.bone_copy_target_armature
        if origin_armature is not None and target_armature is not None:
            if self.cfg.mod_skeleton_type != 'MERGED_INSTANCE':
                raise ConfigError('bone_copy_target_armature', '骨骼复制模块仅在 Merged Instance 骨架下生效！')
            # The picked global transform object is applied after parent-child calculation, so the
            # Skeleton Merger scale must stay at 1 to avoid conflicting global scales.
            self.cfg.skeleton_scale = 1.0

    @staticmethod
    def _merge_shader_texture_usage(dicts):
        """Merge multiple ShaderTextureUsage dicts. First dict has highest priority.
        For each Component, ps keys from the primary dict take precedence;
        ps keys only present in fallback dicts are added.
        """
        if not dicts:
            return {}
        result = json.loads(json.dumps(dicts[0]))  # deep copy primary
        for fallback in dicts[1:]:
            for comp_key, comp_data in fallback.items():
                if comp_key not in result:
                    result[comp_key] = json.loads(json.dumps(comp_data))
                    continue
                # Collect all ps keys already in result for this component
                existing_ps = set()
                for vs_data in result[comp_key].values():
                    existing_ps.update(vs_data.keys())
                # Add fallback ps entries not already present
                for vs_key, ps_dict in comp_data.items():
                    for ps_key, slot_data in ps_dict.items():
                        if ps_key not in existing_ps:
                            result[comp_key].setdefault(vs_key, {})[ps_key] = slot_data
                            existing_ps.add(ps_key)
        return result

    def _load_and_merge_shader_texture_usage(self):
        """Find all ShaderTextureUsage*.json files, load and merge them.
        ShaderTextureUsage.json has highest priority, others are fallbacks.
        """
        source_folder = self.object_source_folder
        files = sorted(source_folder.glob('ShaderTextureUsage*.json'))
        if not files:
            raise ConfigError('object_source_folder',
                'No ShaderTextureUsage*.json found in object source folder. '
                'ShaderTextureUsage.json is required for slot mode export.')
        # Ensure ShaderTextureUsage.json is first
        primary_path = source_folder / 'ShaderTextureUsage.json'
        primary_files = [f for f in files if f == primary_path]
        other_files = [f for f in files if f != primary_path]
        ordered_files = primary_files + other_files
        if not primary_files:
            raise ConfigError('object_source_folder',
                'ShaderTextureUsage.json not found in object source folder. '
                'This file is required for slot mode export.')
        dicts = []
        for fpath in ordered_files:
            with open(fpath, 'r', encoding='utf-8') as f:
                dicts.append(json.load(f))
        return self._merge_shader_texture_usage(dicts)

    def get_tangent_uv_map(self) -> Dict[int, str]:
        """Detect the UV layer each Component's VB tangents were baked from.

        Results are cached in scene settings by Object Sources folder path, so the
        per-component check is only performed once per folder and project.
        """
        settings = self.context.scene.wwmi_tools_settings
        cache_key = str(self.object_source_folder)

        cache = {}
        if settings.tangent_uv_cache:
            try:
                cache = json.loads(settings.tangent_uv_cache)
            except json.JSONDecodeError:
                cache = {}

        if cache_key in cache:
            print(f'Tangent UV layers loaded from cache for `{cache_key}`')
            return {int(component_id): uv_name for component_id, uv_name in cache[cache_key].items()}

        print(f'Detecting tangent UV layers for `{cache_key}`...')
        detected = detect_tangent_uv_layers(self.object_source_folder)
        cache[cache_key] = {str(component_id): uv_name for component_id, uv_name in detected.items()}
        settings.tangent_uv_cache = json.dumps(cache)
        return detected

    def build_merged_object(self):
        start_time = time.time()
        
        # Read ShaderTextureUsage*.json files for SLOT/HASH_NG/DHASH_NG modes
        shader_texture_usage = None
        if not self.cfg.partial_export and self.cfg.texture_mode in ('SLOT', 'HASH_NG', 'DHASH_NG'):
            shader_texture_usage = self._load_and_merge_shader_texture_usage()
        self._shader_texture_usage = shader_texture_usage

        object_merger = ObjectMergerWWMI(
            extracted_object=self.extracted_object,
            ignore_nested_collections=self.cfg.ignore_nested_collections,
            component_from_collections=self.cfg.component_from_collections,
            ignore_hidden_collections=self.cfg.ignore_hidden_collections,
            ignore_hidden_objects=self.cfg.ignore_hidden_objects,
            ignore_muted_shape_keys=self.cfg.ignore_muted_shape_keys,
            apply_modifiers=self.cfg.apply_all_modifiers,
            context=self.context,
            collection=self.cfg.component_collection,
            skeleton_type=SkeletonType.Merged if self.cfg.mod_skeleton_type in ('MERGED', 'MERGED_INSTANCE') else SkeletonType.PerComponent,
            fill_missing_mesh_data=self.cfg.fill_missing_mesh_data,
            add_missing_vertex_groups=self.cfg.add_missing_vertex_groups,
            bake_tangent_data=self.cfg.tangent_source in ('ACTIVE_UV', 'OBJECT_SOURCES'),
            tangent_uv_map=self.tangent_uv_map,
            keep_extra_bone_vertex_groups=self.bone_copy_enabled,
            extra_bone_armature=self.cfg.bone_copy_target_armature if self.bone_copy_enabled else None,
            texture_mode=self.cfg.texture_mode,
            shader_texture_usage=shader_texture_usage,
        )
        self.merged_object = object_merger.merged_object
        self.vertex_group_map = object_merger.vertex_group_map
        self.extra_bone_indices = object_merger.extra_bone_indices

        # Collect slot_textures and slot_warnings from object_merger
        if not self.cfg.partial_export and self.cfg.texture_mode in ('SLOT', 'HASH_NG', 'DHASH_NG'):
            self.slot_textures = getattr(object_merger, '_slot_textures', [])
            self._slot_warnings = getattr(object_merger, '_slot_warnings', [])
            self._hash_ng_overrides = getattr(object_merger, '_hash_ng_overrides', [])
            self._menu_switches = getattr(object_merger, '_menu_switches', [])
            # "Not Origin" (dHash mode): drop textures loaded from the Object Sources
            # folder so they are neither exported nor written into the ini
            if self.cfg.texture_mode == 'DHASH_NG' and self.cfg.not_origin:
                before = len(self.slot_textures)
                self.slot_textures = [t for t in self.slot_textures
                                      if not self._is_origin_texture(t.get('image'))]
                if before != len(self.slot_textures):
                    print(f'"Not Origin": skipped {before - len(self.slot_textures)} '
                          f'texture(s) from the Object Sources folder')
            
        print(f'Merged object build time: {time.time() - start_time :.3f}s ({self.merged_object.vertex_count} vertices, {self.merged_object.index_count} indices)')

    def build_data_buffers(self):
        start_time = time.time()

        global data_models
        data_model = data_models['WWMI']

        buffers_format = None
        if self.extracted_object.export_format is not None and len(self.extracted_object.export_format) > 0:
            buffers_format = {}
            for buffer_name, buffer_layout in self.extracted_object.export_format.items():
                buffers_format[buffer_name] = buffer_layout.get_layout()

        index_layout = None
        if len(self.merged_object.object.vertex_groups) > 256:
            index_layout = []
            for component in self.merged_object.components:
                index_layout.append(component.index_count)
                
        self.buffers, vertex_count = data_model.get_data(
            context=self.context, 
            collection=self.cfg.component_collection, 
            obj=self.merged_object.object, 
            excluded_buffers=self.excluded_buffers,
            buffers_format=buffers_format,
            mirror_mesh=self.cfg.mirror_mesh,
            mesh_scale=100,
            mesh_rotation=(0, 0, 180),
            object_index_layout=index_layout,
            build_blend_r16=self.cfg.mod_skeleton_type == 'MERGED_INSTANCE',
            vertex_group_map=self.vertex_group_map if self.bone_copy_enabled else None,
            tangent_uv_layer=('TEXCOORD.xy'
                              if self.cfg.tangent_source == 'DEFAULT'
                              else None),
        )

        self.merged_object.vertex_count = vertex_count

        if self.bone_copy_enabled:
            bone_buffers, self.bone_copy = build_bone_buffers(
                extracted_object=self.extracted_object,
                origin_armature=self.cfg.bone_copy_origin_armature,
                target_armature=self.cfg.bone_copy_target_armature,
                mesh_scale=100,
                mesh_rotation=(0, 0, 180),
                mirror_mesh=self.cfg.mirror_mesh,
                global_transform_object=self.cfg.bone_copy_global_transform,
                extra_bone_indices=self.extra_bone_indices,
            )
            self.buffers.update(bone_buffers)

        # Build shapekeys batches metadata
        shapekey_offsets = self.buffers.get('ShapeKeyOffset', None)
        if shapekey_offsets:
            batches_count = int(len(shapekey_offsets.data)/128)

            for batch_id in range(batches_count):
                batch_vertex_count = shapekey_offsets.data[((batch_id+1)*128)-1]
                self.merged_object.shapekeys.batches.append(MergedObjectShapeKeysBatch(
                    vertex_count=batch_vertex_count,
                    vertex_offset=self.merged_object.shapekeys.vertex_count,
                ))
                self.merged_object.shapekeys.vertex_count += batch_vertex_count

            # Ensure offsets sanity
            shapekey_vertex_ids = self.buffers.get('ShapeKeyVertexId', None)
            if self.merged_object.shapekeys.vertex_count != len(shapekey_vertex_ids):
                raise ValueError(f'Total vertex count in ShapeKeyOffset across {batches_count} bathces does not match ShapeKeyVertexId size of {len(shapekey_vertex_ids)}!')

        # Build blend remap system metadata
        remapped_vgs_counts = self.buffers.pop('BlendRemapLayout', None)
        if remapped_vgs_counts is not None:
            remap_id = 0
            for component_id, vg_count in enumerate(remapped_vgs_counts.data.tolist()):
                if vg_count == 0:
                    continue
                component = self.merged_object.components[component_id]
                if vg_count > 256:            
                    raise ConfigError('component_collection', f'Component{component_id} 256 VG limit exceeded!\n'
                                      f'Currently it consists of {len(component.objects)} object(s) using total of {vg_count} VGs with non-zero weights.\n'
                                      f'Please reduce the number of non-empty VGs or split objects between different components.')
                component.blend_remap_id = remap_id
                component.blend_remap_vg_count = vg_count
                remap_id += 1
            self.merged_object.blend_remap_count = remap_id

        print(f'Total mesh data collection time: {time.time() - start_time :.3f}s')

    def build_mod_ini(self):
        start_time = time.time()

        ini_maker = IniMaker(
            cfg=self.cfg,
            mod_info=ModInfo(
                wwmi_tools_version=Version(self.cfg.wwmi_tools_version),
                required_wwmi_version=Version(self.cfg.required_wwmi_version),
                mod_name=self.cfg.mod_name,
                mod_author=self.cfg.mod_author,
                mod_desc=self.cfg.mod_desc,
                mod_link=self.cfg.mod_link,
                mod_logo=self.local_mod_logo_path,
            ),
            extracted_object=self.extracted_object,
            merged_object=self.merged_object,
            buffers=self.buffers,
            textures=self.textures,
            comment_code=self.cfg.comment_ini,
            skeleton_scale=1.0 if self.bone_copy_enabled else self.cfg.skeleton_scale,
            unrestricted_custom_shape_keys=self.cfg.unrestricted_custom_shape_keys,
            slot_textures=self.slot_textures if self.cfg.texture_mode in ('SLOT', 'DHASH_NG') else None,
            hash_ng_textures=self.build_hash_ng_textures() if self.cfg.texture_mode == 'HASH_NG' else None,
            hash_ng_overrides=self.build_hash_ng_overrides() if self.cfg.texture_mode == 'HASH_NG' else [],
            hash_ng=self.build_hash_ng_data() if self.cfg.texture_mode == 'HASH_NG' else None,
            dhash_ng=self.build_dhash_ng_data() if self.cfg.texture_mode == 'DHASH_NG' else None,
            slot_groups=self.build_slot_groups_data() if self.cfg.texture_mode == 'SLOT' else None,
            menu_switches=self._menu_switches,
            bone_copy=self.bone_copy,
        )

        self.ini = ini_maker

        if self.cfg.custom_template_live_update:
            self.ini.start_live_write(self.context, self.cfg)
        else:
            self.ini.build_from_template(self.context, self.cfg, with_checksum=True)

        print(f'Total mod ini build time: {time.time() - start_time :.3f}s')

    def write_files(self):
        start_time = time.time()

        for buffer_name, buffer in self.buffers.items():
            print(f'Writing {buffer_name}.buf...')
            # Bone buffers of the bone module are grouped together with its compute shaders
            buffer_folder = self.mod_output_folder / 'Bones' if buffer_name.startswith('Bone') else self.meshes_path
            buffer_folder.mkdir(parents=True, exist_ok=True)
            with open(buffer_folder / f'{buffer_name}.buf', 'wb') as f:
                f.write(buffer.get_bytes())

        if not self.cfg.partial_export:
            # Write textures
            if self.cfg.copy_textures:
                for texture in self.textures:
                    texture_path = self.textures_path / texture.filename
                    if texture_path.is_file():
                        continue
                    print(f'Copying {texture_path.name}...')
                    shutil.copy(texture.path, texture_path)
            if self.cfg.texture_mode in ('SLOT', 'DHASH_NG') and self.slot_textures:
                self.write_slot_textures()
            elif self.cfg.texture_mode == 'HASH_NG' and self.slot_textures:
                self.write_slot_textures()
            # Write mod logo
            mod_logo_path = resolve_path(self.cfg.mod_logo)
            if mod_logo_path.is_file():
                print(f'Copying {self.local_mod_logo_path.name}...')
                shutil.copy(mod_logo_path, self.local_mod_logo_path)
            # Write mod.ini
            if self.cfg.write_ini:
                self.ini.write(ini_path=self.mod_output_folder / 'mod.ini')
                # self.ini.write(ini_path=self.mod_output_folder / 'mod_old.ini', ini_string=self.ini.build_old())

            # Write compute shaders used by the bone copy / bone displacement module
            if self.bone_copy is not None:
                shaders_path = self.mod_output_folder / 'Bones'
                shaders_path.mkdir(parents=True, exist_ok=True)
                for shader_file in BONE_SHADER_FILES:
                    print(f'Writing {shader_file}...')
                    shutil.copy(BONE_SHADERS_PATH / shader_file, shaders_path / shader_file)

            # Write ListGUI
            if self.cfg.use_list_gui:
                self.ini.write_list_gui(self.mod_output_folder)
                
        print(f'Disk write time: {time.time() - start_time :.3f}s')

    def build_hash_ng_textures(self):
        """Build the ResourceTexture section data for HASH_NG mode.

        Textures are collected from node groups, hash info read from
        ShaderTextureUsage.json per slot.
        """
        result = []
        for st in self.slot_textures or []:
            result.append({
                'filename': st['dds_export_name'],
                'hash': st.get('hash', ''),
                'resource_name': st.get('resource_name', ''),
            })
        return result

    def build_hash_ng_overrides(self):
        """Build per-hash override sections for HASH_NG mode.

        ``slot_textures`` keeps one entry per image, so a single image wired into
        multiple node groups (one hash per slot) would only keep the first hash.
        This method instead returns one entry per hash so every hash gets its own
        ``[TextureOverrideTexture]`` section (all referencing the same exported
        texture). Section names are numbered with the loop index, like HASH mode.
        """
        result = []
        for st in self._hash_ng_overrides or []:
            h = st.get('hash', '')
            if not h:
                continue
            result.append({
                'filename': st['dds_export_name'],
                'hash': h,
                'resource_name': st.get('resource_name', ''),
            })
        return result

    def build_hash_ng_data(self):
        """Build data for HASH_NG mode.

        When multiple objects of the same Component (or across components) share the
        same texture hash, 3DMigoto only fires one override per hash. To pick the
        correct replacement texture per draw call, each Component gets a
        ``$texture_component{N}_count`` variable set to the material group index right
        before its draw group. Objects that share the same material texture mapping
        are grouped together so they need only a single trigger/restore pair.

        Returns a dict with:
          counters: list of component indices that have at least one object with material
          hash_groups: {hash: [{'component_idx', 'group_idx', 'resource_name'}, ...]}
          draw_groups: {component_idx: [{'group_idx', 'objects': [TempObject, ...]}]}
        """
        counters = []
        hash_groups = {}
        draw_groups = {}
        for component_idx, component in enumerate(self.merged_object.components):
            has_material = False
            # Group objects by their material's texture mapping so objects with the
            # same textures can share one trigger/restore pair per draw group.
            groups = []
            group_of_signature = {}
            for obj in component.objects:
                signature = self._material_texture_signature(obj.material)
                if signature not in group_of_signature:
                    group_of_signature[signature] = len(groups)
                    groups.append({'group_idx': len(groups), 'objects': []})
                groups[group_of_signature[signature]]['objects'].append(obj)
            for group in groups:
                seen = set()
                for obj in group['objects']:
                    if obj.material is None:
                        continue
                    has_material = True
                    for node_group in obj.material.get('node_groups', []):
                        for inp in node_group.get('inputs', []):
                            h = inp.get('hash')
                            resource_name = inp.get('resource_name')
                            if not h or not resource_name:
                                continue
                            key = (h, resource_name)
                            if key in seen:
                                continue
                            seen.add(key)
                            hash_groups.setdefault(h, []).append({
                                'component_idx': component_idx,
                                'group_idx': group['group_idx'],
                                'resource_name': resource_name,
                            })
            if has_material:
                counters.append(component_idx)
                draw_groups[component_idx] = [
                    {'group_idx': group['group_idx'], 'objects': group['objects']}
                    for group in groups
                ]
        return {
            'counters': counters,
            'hash_groups': hash_groups,
            'draw_groups': draw_groups,
        }

    @staticmethod
    def _material_texture_signature(material):
        """Return a hashable signature of a material's texture mapping (hash -> resource).

        Two materials with the same mapping produce the same overrides and can safely
        share a draw group in HASH_NG mode. Objects without a material use a
        distinct None signature so they keep drawing with the original textures."""
        if material is None:
            return None
        return frozenset(
            (inp.get('hash'), inp.get('resource_name'))
            for node_group in material.get('node_groups', [])
            for inp in node_group.get('inputs', [])
            if inp.get('hash') and inp.get('resource_name')
        )

    def _is_origin_texture(self, image):
        """Return True if the image was loaded from the Object Sources folder
        (i.e. it is an original game texture referenced by ShaderTextureUsage.json).

        Mirrors the origin check in write_slot_textures: unpacked images whose
        file lives under object_source_folder count as origin textures; packed
        images and user-assigned external images do not."""
        if image is None or image.packed_file is not None:
            return False
        import bpy
        try:
            filepath = bpy.path.abspath(image.filepath)
            if not filepath:
                return False
            Path(filepath).relative_to(self.object_source_folder)
            return True
        except (ValueError, TypeError):
            return False

    def build_dhash_ng_data(self):
        """Build data for DHASH_NG (dHash NodeGroup) mode.

        Textures are matched by content dhash via the new XXMI kernel slot scan:
        before each material group's draw calls the mod snapshots the current ps-t
        textures (built-in SnapshotInitialTextures command), binds filter sections
        via ``ps-t[FilterX] = ref ResourceX`` (the kernel scans PS texture slots and
        binds the replacement where slot content dhash matches ``match_dhash``),
        draws the group, then restores the snapshot (built-in RestoreInitialTextures).
        Unlike HASH_NG this is independent of slot indexes and draw ordering, so it
        works with slot layouts that differ between draw calls.

        Returns a dict with:
          draw_groups: {component_idx: [{'group_idx', 'textures': [{'filter_name',
                        'resource_name', 'dhash', 'format'}], 'objects': [...]}]}
          filters: deduped filter list for [FilterTextureX] sections
        """
        draw_groups = {}
        # Filter sections are identified by the REPLACED SLOT CONTENT (origin
        # dhash + format), not by the replacement resource: several materials
        # may replace slots holding the same original texture with different
        # replacements, and they must share one [FilterTextureXxx] section
        # (each binding line pairs the shared filter with its own resource).
        # If the same resource is wired into slots with different origin
        # content, its name collides and a suffixed section name is generated.
        filters = {}
        filter_keys = {}
        used_filter_names = set()

        for component_idx, component in enumerate(self.merged_object.components):
            groups = []
            group_of_signature = {}
            for obj in component.objects:
                signature = self._material_texture_signature(obj.material)
                if signature not in group_of_signature:
                    group_of_signature[signature] = len(groups)
                    groups.append({'group_idx': len(groups), 'textures': [], 'objects': []})
                groups[group_of_signature[signature]]['objects'].append(obj)

            for group in groups:
                textures = []
                seen_filters = set()
                for obj in group['objects']:
                    if obj.material is None:
                        continue
                    for node_group in obj.material.get('node_groups', []):
                        for inp in node_group.get('inputs', []):
                            resource_name = inp.get('resource_name')
                            dhash = inp.get('dhash', '')
                            # "Not Origin": skip original game textures entirely
                            if self.cfg.not_origin and self._is_origin_texture(inp.get('image')):
                                continue
                            if not resource_name or not dhash:
                                if resource_name and not dhash:
                                    print(f"Warning: no dhash for '{resource_name}' "
                                          f"(Component {component_idx}), its slot scan binding will be skipped. "
                                          f"Regenerate ShaderTextureUsage.json with dhash support.")
                                continue
                            format_str = inp['format'].name if inp.get('format') is not None else None
                            # Resolve the filter section for this replaced slot content;
                            # dedupe by filter (i.e. by slot content), not by resource:
                            # one resource may replace slots with different origin content
                            key = (dhash, format_str)
                            filter_name = filter_keys.get(key)
                            if filter_name is not None and filter_name in seen_filters:
                                continue
                            if filter_name is None:
                                base = f'FilterTexture{resource_name}'
                                filter_name = base
                                if filter_name in used_filter_names:
                                    # Name already used by a different slot content
                                    suffix = 2
                                    while f'{base}_{suffix}' in used_filter_names:
                                        suffix += 1
                                    filter_name = f'{base}_{suffix}'
                                used_filter_names.add(filter_name)
                                filter_keys[key] = filter_name
                                filters[filter_name] = {
                                    'filter_name': filter_name,
                                    'dhash': dhash,
                                    'format': format_str,
                                }
                            seen_filters.add(filter_name)
                            textures.append({
                                'filter_name': filter_name,
                                'resource_name': resource_name,
                                'dhash': dhash,
                            })
                group['textures'] = textures

            draw_groups[component_idx] = [
                {'group_idx': group['group_idx'], 'textures': group['textures'], 'objects': group['objects']}
                for group in groups
            ]

        return {
            'draw_groups': draw_groups,
            'filters': list(filters.values()),
        }

    def build_slot_groups_data(self):
        """Build grouped draw data for SLOT mode.

        Objects sharing the same material texture mapping are grouped so the slot
        judgment runs only once per material group instead of once per object.

        Returns {component_idx: [{'node_groups': [...], 'objects': [TempObject, ...]}]}
        in first-appearance order of each material signature."""
        slot_groups = {}
        for component_idx, component in enumerate(self.merged_object.components):
            groups = []
            group_of_signature = {}
            for obj in component.objects:
                signature = self._material_slot_signature(obj.material)
                if signature not in group_of_signature:
                    group_of_signature[signature] = len(groups)
                    groups.append({
                        'node_groups': obj.material.get('node_groups', []) if obj.material else [],
                        'objects': [],
                    })
                groups[group_of_signature[signature]]['objects'].append(obj)
            if groups:
                slot_groups[component_idx] = groups
        return slot_groups

    @staticmethod
    def _material_slot_signature(material):
        """Return a hashable signature of a material's slot mapping.

        Two materials that render the same slot judgment (same slot and resource
        assignments in the same order) can safely share a draw group in SLOT
        mode. Objects without a material use a distinct None signature."""
        if material is None:
            return None
        return tuple(
            tuple(
                (inp.get('slot'), inp.get('resource_name'))
                for inp in node_group.get('inputs', [])
            )
            for node_group in material.get('node_groups', [])
        )

    def _find_texture_format(self, dds_export_name):
        """Find the target format for a texture from material info. Returns format name string or 'BC7_UNORM'."""
        for component in self.merged_object.components:
            # Simple mode: check component.material
            if component.material:
                for ng in component.material.get('node_groups', []):
                    for inp in ng.get('inputs', []):
                        if inp.get('dds_export_name') == dds_export_name and inp.get('format') is not None:
                            return inp['format'].name
            # Grouped mode: check temp_object.material
            for temp_object in component.objects:
                if temp_object.material is None:
                    continue
                for ng in temp_object.material.get('node_groups', []):
                    for inp in ng.get('inputs', []):
                        if inp.get('dds_export_name') == dds_export_name and inp.get('format') is not None:
                            return inp['format'].name
        return 'BC7_UNORM'

    def write_slot_textures(self):
        """Write textures for slot mode export."""
        import bpy

        if not self.cfg.export_textures:
            return

        texconv_path = Path(os.path.realpath(__file__)).parent.parent / 'DirectXTex' / 'texconv.exe'
        if not texconv_path.is_file():
            raise ConfigError('mod_output_folder', f'texconv.exe not found at {texconv_path}!')

        # Staged TGA -> DDS jobs: (tga_path, dds_export_name, target_format).
        # Blender API calls (save_render) must stay on the main thread, so TGA
        # staging happens first; only the independent texconv subprocesses are
        # run in parallel afterwards.
        texconv_jobs = []

        for slot_texture in self.slot_textures:
            image = slot_texture['image']
            dds_export_name = slot_texture['dds_export_name']
            dest_path = self.textures_path / dds_export_name

            # Check if image file is under Object Sources folder
            image_filepath = bpy.path.abspath(image.filepath)
            src_path = Path(image_filepath)

            if image.packed_file is None and src_path.is_file():
                try:
                    src_path.relative_to(self.object_source_folder)
                    # File is inside Object Sources folder
                    if src_path.suffix.lower() == '.dds':
                        print(f'Copying {dds_export_name}...')
                        shutil.copy(src_path, dest_path)
                        continue
                except ValueError:
                    pass  # Not under Object Sources folder, will convert

            # Image not in Object Sources or not a DDS - save as TGA then convert with texconv
            # Find the format to use for conversion
            target_format = self._find_texture_format(dds_export_name)

            # Save image as TGA RGBA 8-bit
            tga_name = dds_export_name.replace('.dds', '.tga')
            tga_path = self.textures_path / tga_name

            print(f'Converting {dds_export_name} via TGA...')

            # Save as TGA using save_render to force RGBA output
            try:
                scene = bpy.context.scene
                image_settings = scene.render.image_settings
                old_format = image_settings.file_format
                old_color_mode = image_settings.color_mode
                try:
                    image_settings.file_format = 'TARGA'
                    image_settings.color_mode = 'RGBA'
                    image.save_render(filepath=str(tga_path), scene=scene)
                finally:
                    image_settings.file_format = old_format
                    image_settings.color_mode = old_color_mode
            except Exception as e:
                print(f"Warning: Failed to save image '{image.name}' as TGA: {e}")
                continue

            # Nudge the TGA's first pixel alpha in-place (see _nudge_tga_alpha).
            # The old approach read the entire image.pixels array (millions of
            # floats) and wrote it all back just to tweak one value, which also
            # re-uploaded the texture to the GPU and temporarily dirtied the
            # .blend file. Editing the saved file byte keeps the alpha-nudge
            # behavior with near-zero cost.
            self._nudge_tga_alpha(tga_path)

            texconv_jobs.append((tga_path, dds_export_name, target_format))

        # All TGAs are staged. Convert them to DDS in parallel, since each
        # texconv run is an independent subprocess.
        if texconv_jobs:
            self._run_texconv_batch(texconv_path, texconv_jobs)

        # Clean up TGA intermediates
        for tga_path, _, _ in texconv_jobs:
            if tga_path.is_file():
                tga_path.unlink()

    @staticmethod
    def _nudge_tga_alpha(tga_path: Path):
        """Nudge the first pixel's alpha inside an 8-bit RGBA TGA file.

        texconv's BC7 encoder encodes a block with fully uniform alpha=0 using
        an opaque (no-alpha) mode, so the exported DDS loses its alpha channel
        (a fully transparent texture turns opaque). Nudging one pixel by ~13/255
        keeps the visual change invisible while forcing real alpha data through
        compression. The TGA is patched on-disk so Blender's image.pixels (a
        full-array get/set that also re-uploads the texture to the GPU) is never
        touched and the .blend file stays unmodified.

        Blender writes TGA as either type 2 (uncompressed) or type 10 (RLE),
        both 32-bit. For RLE the first packet is split so only pixel 0 is nudged.
        """
        try:
            with open(tga_path, 'r+b') as f:
                data = bytearray(f.read())
                if len(data) < 18:
                    return
                i_type = data[2]
                depth = data[16]
                if depth != 32:
                    return
                off = 18 + data[0]  # byte 0 = image ID length
                if off + 4 > len(data):
                    return

                if i_type == 2:
                    # Uncompressed truecolor: first pixel alpha is directly addressable.
                    _nudge_alpha_byte(data, off + 3)
                    f.seek(0)
                    f.write(data)
                elif i_type == 10:
                    pkt = data[off]
                    count = (pkt & 0x7F) + 1
                    if pkt & 0x80:
                        # RLE run of `count` identical pixels. Split pixel 0 out
                        # so only it carries the nudged alpha; the rest stay as-is.
                        if off + 5 > len(data):
                            return
                        color = data[off + 1: off + 5]  # B,G,R,A of the run color
                        nudged = bytearray(color)
                        _nudge_alpha_byte(nudged, 3)
                        new_packets = bytearray()
                        new_packets.append(0x00)  # raw packet, 1 pixel
                        new_packets += nudged
                        if count > 1:
                            new_packets.append(0x80 | (count - 2))  # RLE, count-1 pixels
                            new_packets += color
                        f.seek(0)
                        f.write(data[:off])
                        f.write(new_packets)
                        f.write(data[off + 5:])
                        f.truncate()
                    else:
                        # Raw packet: first pixel's color follows directly.
                        if off + 5 > len(data):
                            return
                        _nudge_alpha_byte(data, off + 4)
                        f.seek(0)
                        f.write(data)
                    # else: unsupported packet layout, skip silently
        except Exception as e:
            print(f"Warning: Failed to nudge TGA alpha for '{tga_path.name}': {e}")

    def _run_texconv_batch(self, texconv_path, jobs):
        """Run texconv for all staged TGA files in parallel.

        Each texconv invocation is an independent subprocess, so a thread pool
        (which releases the GIL while waiting on subprocesses) is sufficient;
        no Blender API calls are made from worker threads.
        """
        import concurrent.futures

        def convert(job):
            tga_path, dds_export_name, target_format = job
            cmd = [
                str(texconv_path),
                '-f', target_format,
                '-srgb',
                '-m', '1',
                '-y',
                '-o', str(self.textures_path),
                str(tga_path),
            ]
            try:
                result = subprocess.run(cmd, capture_output=True, timeout=60)
                if result.returncode != 0:
                    return dds_export_name, f"texconv failed: {result.stderr.decode('utf-8', errors='replace')}"
            except subprocess.TimeoutExpired:
                return dds_export_name, "texconv timed out"
            except Exception as e:
                return dds_export_name, f"texconv error: {e}"
            return None

        max_workers = min(len(jobs), max(1, os.cpu_count() or 4))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(convert, job) for job in jobs]
            for future in concurrent.futures.as_completed(futures):
                error = future.result()
                if error:
                    dds_export_name, message = error
                    print(f"Warning: {message} for {dds_export_name}")

    def compare_outputs(self, old_path: Path, new_path: Path):

        global data_models
        data_model = data_models['WWMI']

        for buffer_name, layout in data_model.buffers_format.items():

            print(f'Comparing {buffer_name}.buf buffers...')

            with open(old_path / (buffer_name + '.buf'), 'rb') as f1, open(new_path / (buffer_name + '.buf'), 'rb') as f2:
                
                old_buffer = NumpyBuffer(layout)
                old_buffer.import_raw_data(f1.read())

                new_buffer = NumpyBuffer(layout)
                new_buffer.import_raw_data(f2.read())

                for semantic in layout.semantics:

                    old_semantic_data = old_buffer.get_field(semantic.get_name()).tolist()
                    new_semantic_data = new_buffer.get_field(semantic.get_name()).tolist()

                    if old_semantic_data == new_semantic_data:
                        print(f'{buffer_name} {semantic.abstract} matches!')
                    else:
                        # print(f'{buffer_name} {semantic.abstract} differs:')

                        verbose = True
                        if buffer_name == 'Vector':
                            print(f'Comparing {semantic.abstract} in silent mode...')
                            verbose = False
                        else:
                            print(f'Comparing {semantic.abstract} in verbose mode...')

                        num_diffs = 0

                        for i in range(len(old_semantic_data)):
                            old_data = old_semantic_data[i]
                            new_data = new_semantic_data[i]

                            if old_data != new_data:
                                num_diffs += 1
                                if verbose:
                                    print(f'Element {i} diff: {old_data} != {new_data}')

                        print(f'Found {num_diffs} diffs (out of {len(old_semantic_data)} entries)')

def blender_export(operator, context, cfg, excluded_buffers):
    mod_exporter = ModExporter(context, cfg, excluded_buffers)
    mod_exporter.export_mod()

    # Report slot mode warnings
    slot_warnings = getattr(mod_exporter, '_slot_warnings', [])
    if slot_warnings:
        operator.report({'WARNING'}, "Slot mode warnings:\n" + "\n".join(slot_warnings))
