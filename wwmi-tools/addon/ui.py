import subprocess
import re

import bpy

from textwrap import dedent

from bpy.props import BoolProperty, StringProperty, PointerProperty, IntProperty, FloatProperty, CollectionProperty

from .. import bl_info
from .. import addon_updater_ops

from .exceptions import clear_error, ConfigError

from ..migoto_io.blender_interface.objects import *
from ..migoto_io.blender_interface.collections import *
from ..migoto_io.blender_interface.utility import *

from ..blender_import.blender_import import blender_import
from ..blender_export.blender_export import blender_export
from ..blender_export.ini_maker import IniMaker
from ..extract_frame_data.extract_frame_data import extract_frame_data
from ..extract_frame_data.metadata_format import read_metadata

from .modules.toolbox.ui import *


def add_row_with_error_handler(layout, cfg, setting_names):
    if not cfg.last_error_setting_name or cfg.last_error_setting_name not in setting_names:
        return layout.row()
    else:
        layout.alert = True
        row = layout.row()
        error_lines = cfg.last_error_text.split('\n')
        
        if len(error_lines) == 1:
            error_row = layout.row()
            error_row.alignment = 'CENTER'
            error_row.label(text=error_lines[0], icon='ERROR')
        else:
            error_box = layout.box()
            error_box.label(text=error_lines[0], icon='ERROR')
            for line in error_lines[1:]:
                if not line.strip():
                    continue
                error_box.label(text=line, icon='BLANK1') 
        layout.alert = False
        return row


class WWMI_TOOLS_PT_SIDEBAR(bpy.types.Panel):
    """
    Wuthering Waves modding toolkit
    """

    bl_idname = "WWMI_TOOLS_PT_SIDEBAR"
    bl_label = "WWMI Tools"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "WWMI Tools"
    # bl_context = "objectmode"

    # @classmethod
    # def poll(cls, context):
    #     return (context.object is not None)

    def draw_header(self, context):
        layout = self.layout
        row = layout.row()
        row.alignment = 'RIGHT'
        row.label(text="v"+".".join(str(i) for i in bl_info.get('version', (0, 0, 0)))+" xqfa branch")


    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        cfg = context.scene.wwmi_tools_settings
        layout = self.layout

        if bpy.app.version[:2] == (4, 2):
            layout.alert = True
            layout.label(text="Blender 4.2 is not supported!", icon="ERROR")
            layout.label(text="This Blender version cannot handle custom split normals properly due to regression.")
            layout.alert = False
            return

        layout.row().prop(cfg, 'tool_mode')

        if cfg.tool_mode == 'TOOLS_MODE':
            self.draw_menu_tools_mode(context)

        if cfg.tool_mode == 'EXPORT_MOD':
            self.draw_menu_export_mod(context)

        elif cfg.tool_mode == 'IMPORT_OBJECT':
            self.draw_menu_import_object(context)

        elif cfg.tool_mode == 'EXTRACT_FRAME_DATA':
            self.draw_menu_extract_frame_data(context)

    def draw_menu_tools_mode(self, context):
        cfg = context.scene.wwmi_tools_settings
        layout = self.layout

        layout.label(text='Vertex Groups Operations:')

        layout.row().operator(WWMI_MergeVertexGroups.bl_idname)
        layout.row().operator(WWMI_RemoveUnusedVertexGroups.bl_idname)
        layout.row().operator(WWMI_RemoveAllVertexGroups.bl_idname)
        layout.row().operator(WWMI_FillGapsInVertexGroups.bl_idname)

        layout.label(text='Multi Sculpt (cross-object):')

        layout.row().operator(WWMI_CreateMergedObject.bl_idname)
        layout.row().operator(WWMI_ApplyMergedObjectSculpt.bl_idname)
        layout.row().operator(WWMI_ApplyMergedObjectSculptWithShapekeys.bl_idname)

        layout.label(text='Utility:')

        layout.row().operator(WWMI_FillMissingMeshData.bl_idname)
        layout.row().operator(WWMI_ApplyModifierForObjectWithShapeKeysOperator.bl_idname)
        layout.row().operator(WWMI_ConvertVertexColors.bl_idname)

    def draw_menu_export_mod(self, context):
        cfg = context.scene.wwmi_tools_settings
        layout = self.layout
        
        layout.row()
        
        row = add_row_with_error_handler(layout, cfg, 'component_collection')
        row.prop(cfg, 'component_collection')

        row = add_row_with_error_handler(layout, cfg, 'object_source_folder')
        row.prop(cfg, 'object_source_folder')

        row = add_row_with_error_handler(layout, cfg, 'mod_output_folder')
        row.prop(cfg, 'mod_output_folder')
        
        layout.row().prop(cfg, 'mod_skeleton_type')
        layout.row().prop(cfg, 'texture_mode')

        # Branch Options drawer: header + content inside one box (whole header row is clickable)
        box = layout.box()
        row = box.row()
        row.prop(cfg, 'show_branch_features', text='Branch Options', emboss=False,
                 icon='TRIA_DOWN' if cfg.show_branch_features else 'TRIA_RIGHT')

        if cfg.show_branch_features:
            # Instance Count is always shown, but only active for Merged Instance skeleton
            row = box.row()
            row.enabled = cfg.mod_skeleton_type == 'MERGED_INSTANCE'
            row.prop(cfg, 'mod_merged_instance_count')

            box.row().prop(cfg, 'tangent_source')

        if not cfg.partial_export:

            if cfg.show_branch_features:
                if cfg.texture_mode in ('SLOT', 'DHASH_NG'):
                    row = box.row()
                    row.prop(cfg, 'export_textures')
                    if cfg.texture_mode == 'DHASH_NG':
                        row.prop(cfg, 'not_origin')
                elif cfg.texture_mode == 'HASH_NG':
                    box.row().prop(cfg, 'export_textures')
                    box.row().prop(cfg, 'max_ps_t')

                row = add_row_with_error_handler(box, cfg, 'component_from_collections')
                row.prop(cfg, 'component_from_collections')
                if cfg.component_from_collections:
                    row.operator(WWMI_AddComponentCollections.bl_idname)

                box.row().prop(cfg, 'use_list_gui')

                # Bone copy module: selecting both skeletons enables it, only supported by Merged Instance
                row = add_row_with_error_handler(box, cfg, 'bone_copy_origin_armature')
                row.enabled = cfg.mod_skeleton_type == 'MERGED_INSTANCE'
                row.prop(cfg, 'bone_copy_origin_armature', icon='ARMATURE_DATA')

                row = add_row_with_error_handler(box, cfg, 'bone_copy_target_armature')
                row.enabled = cfg.mod_skeleton_type == 'MERGED_INSTANCE'
                row.prop(cfg, 'bone_copy_target_armature', icon='ARMATURE_DATA')

                row = add_row_with_error_handler(box, cfg, 'bone_copy_global_transform')
                row.enabled = cfg.mod_skeleton_type == 'MERGED_INSTANCE'
                row.prop(cfg, 'bone_copy_global_transform', icon='OBJECT_DATA')

            layout.separator()

            layout.row().prop(cfg, 'mirror_mesh')
            layout.row().prop(cfg, 'apply_all_modifiers')
            layout.row().prop(cfg, 'copy_textures')

            col = layout.column(align=True)
            grid = col.grid_flow(columns=2, align=True)
            grid.alignment = 'LEFT'
            grid.prop(cfg, 'write_ini')
            if cfg.write_ini:
                grid.prop(cfg, 'comment_ini')
                    
            layout.row()
            layout.row()

            if bpy.app.version >= (3, 5):
                row = add_row_with_error_handler(layout, cfg, 'ignore_nested_collections')
                row.prop(cfg, 'ignore_nested_collections')
                if not cfg.ignore_nested_collections:
                    row.prop(cfg, 'ignore_hidden_collections')
                
            layout.row().prop(cfg, 'ignore_hidden_objects')
            layout.row().prop(cfg, 'ignore_muted_shape_keys')


    def draw_menu_import_object(self, context):
        cfg = context.scene.wwmi_tools_settings
        layout = self.layout
        
        layout.row()

        row = add_row_with_error_handler(layout, cfg, 'object_source_folder')
        row.prop(cfg, 'object_source_folder')

        layout.row().prop(cfg, 'color_storage')
        layout.row().prop(cfg, 'import_skeleton_type')
        if cfg.import_skeleton_type == 'MERGED':
            layout.row().prop(cfg, 'skip_empty_vertex_groups')
        layout.row().prop(cfg, 'mirror_mesh')

        layout.row()

        layout.row().operator(WWMI_Import.bl_idname)

    def draw_menu_extract_frame_data(self, context):
        cfg = context.scene.wwmi_tools_settings
        layout = self.layout
        
        layout.row()

        row = add_row_with_error_handler(layout, cfg, 'frame_dump_folder')
        row.prop(cfg, 'frame_dump_folder')

        layout.row().prop(cfg, 'extract_output_folder')

        layout.row()

        col = layout.column(align=True)
        grid = col.grid_flow(columns=2, align=True)
        grid.alignment = 'LEFT'
        grid.prop(cfg, 'skip_small_textures')
        if cfg.skip_small_textures:
            grid.prop(cfg, 'skip_small_textures_size')

        layout.row().prop(cfg, 'skip_jpg_textures')
        layout.row().prop(cfg, 'skip_same_slot_hash_textures')

        layout.row()

        layout.row().operator(WWMI_ExtractFrameData.bl_idname)


class WWMI_TOOLS_PT_SidePanelPartialExport(bpy.types.Panel):
    bl_label = "Partial Export"
    bl_parent_id = "WWMI_TOOLS_PT_SIDEBAR"
    # bl_options = {'DEFAULT_CLOSED'}
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WWMI Tools"
    bl_options = {'HIDE_HEADER'}
    bl_idname = 'wwmi_1'
    bl_order = 12

    @classmethod
    def poll(cls, context):
        cfg = context.scene.wwmi_tools_settings
        return cfg.tool_mode == 'EXPORT_MOD' and cfg.partial_export

    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings
        box = layout.box()
        box.row().prop(cfg, 'export_index')
        box.row().prop(cfg, 'export_positions')
        box.row().prop(cfg, 'export_blends')
        box.row().prop(cfg, 'export_vectors')
        box.row().prop(cfg, 'export_colors')
        box.row().prop(cfg, 'export_texcoords')
        box.row().prop(cfg, 'export_shapekeys')


class WWMI_TOOLS_PT_SidePanelAdvancedExport(bpy.types.Panel):
    bl_label = "Advanced"
    bl_parent_id = "WWMI_TOOLS_PT_SIDEBAR"
    # bl_options = {'DEFAULT_CLOSED'}
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WWMI Tools"
    bl_order = 10

    @classmethod
    def poll(cls, context):
        cfg = context.scene.wwmi_tools_settings
        return cfg.tool_mode == 'EXPORT_MOD'

    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings

        if not cfg.partial_export:
            layout.row().prop(cfg, 'add_missing_vertex_groups')
            layout.row().prop(cfg, 'fill_missing_mesh_data')
            layout.row().prop(cfg, 'unrestricted_custom_shape_keys')
            if cfg.mod_skeleton_type in ('MERGED', 'MERGED_INSTANCE'):
                row = layout.row()
                row.enabled = not (cfg.bone_copy_origin_armature is not None
                                   and cfg.bone_copy_target_armature is not None)
                row.prop(cfg, 'skeleton_scale')

        layout.row().prop(cfg, 'partial_export')


class WWMI_TOOLS_PT_SidePanelModInfo(bpy.types.Panel):
    bl_label = "Mod Info"
    bl_parent_id = "WWMI_TOOLS_PT_SIDEBAR"
    # bl_options = {'DEFAULT_CLOSED'}
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WWMI Tools"
    bl_order = 13

    @classmethod
    def poll(cls, context):
        cfg = context.scene.wwmi_tools_settings
        return cfg.tool_mode == 'EXPORT_MOD' and not cfg.partial_export

    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings
        layout.row().prop(cfg, 'mod_name')
        layout.row().prop(cfg, 'mod_author')
        layout.row().prop(cfg, 'mod_desc')
        layout.row().prop(cfg, 'mod_link')
        layout.row().prop(cfg, 'mod_logo')


class WWMI_TOOLS_PT_SidePanelIniTemplate(bpy.types.Panel):
    bl_label = "Ini Template"
    bl_idname = "WWMI_TOOLS_PT_INI_TEMPLATE"
    bl_parent_id = "WWMI_TOOLS_PT_SIDEBAR"
    bl_options = {'DEFAULT_CLOSED'}
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WWMI Tools"
    bl_order = 80

    @classmethod
    def poll(cls, context):
        cfg = context.scene.wwmi_tools_settings
        return cfg.tool_mode == 'EXPORT_MOD' and not cfg.partial_export
    
    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings
    
        row = add_row_with_error_handler(layout, cfg, ['use_custom_template', 'custom_template_source'])

        split = row.split(factor=0.5)

        col_left = split.column()
        col_left.prop(cfg, 'use_custom_template')

        col_left = split.column()
        col_left.prop(cfg, 'custom_template_source')
        
        if cfg.custom_template_source == 'INTERNAL':
            layout.row().operator(WWMI_OpenIniTemplateEditor.bl_idname)

        elif cfg.custom_template_source == 'EXTERNAL':
            row = add_row_with_error_handler(layout, cfg, 'custom_template_path')
            row.prop(cfg, 'custom_template_path')

            row = layout.row()
            split = row.split(factor=0.5)

            col_left = split.column()
            col_left.operator(WWMI_OpenIniTemplateEditor.bl_idname)
            
            col_right = split.column()
            if cfg.custom_template_live_update:
                col_right.operator(WWMI_IniTemplateEditor_ToggleLiveUpdates.bl_idname, text="Stop Ini Updates")
            else:
                col_right.operator(WWMI_IniTemplateEditor_ToggleLiveUpdates.bl_idname, text="Start Ini Updates")


class WWMI_TOOLS_PT_SidePanelExportFooter(bpy.types.Panel):
    bl_label = "Export"
    bl_parent_id = "WWMI_TOOLS_PT_SIDEBAR"
    # bl_options = {'DEFAULT_CLOSED'}
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "WWMI Tools"
    bl_options = {'HIDE_HEADER'}
    bl_order = 99

    @classmethod
    def poll(cls, context):
        cfg = context.scene.wwmi_tools_settings
        return cfg.tool_mode == 'EXPORT_MOD'
    
    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings
        if cfg.custom_template_live_update:
            layout.operator(WWMI_IniTemplateEditor_ToggleLiveUpdates.bl_idname, text="Stop Ini Updates")
        else:
            layout.row().operator(WWMI_Export.bl_idname)


# @orientation_helper(axis_forward='-Z', axis_up='Y')
class WWMI_Import(bpy.types.Operator):
    """
    Import object extracted from frame dump data with WWMI
    """
    bl_idname = "wwmi_tools.import_object"
    bl_label = "Import Object"
    bl_description = "Import object extracted from frame dump data with WWMI"

    bl_options = {'UNDO'}

    def execute(self, context):
        try:
            cfg = context.scene.wwmi_tools_settings

            clear_error(cfg)

            cfg.mod_skeleton_type = cfg.import_skeleton_type
            
            blender_import(self, context, cfg)

        except ConfigError as e:
            self.report({'ERROR'}, str(e))
        
        return {'FINISHED'}


class WWMI_AddComponentCollections(bpy.types.Operator):
    """
    Create sub-collections of Components collection, one per component of imported object
    """
    bl_idname = "wwmi_tools.add_component_collections"
    bl_label = "Add Collections"
    bl_description = "在 Components 集合下自动创建子集合 `C<序号>`，序号数量由 Object Sources 文件夹中 Metadata.json 的 Component 数量决定（已存在的序号会跳过）。\n" \
        "根集合下名字以 `C<序号>` 开头（或符合原版 `component N` 规则）的物体，会被移动到对应的集合内"

    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.wwmi_tools_settings

        clear_error(cfg)

        try:
            created_count, moved_count, skipped_count = self.add_component_collections(cfg)
        except ConfigError as e:
            self.report({'ERROR'}, str(e))
            return {'FINISHED'}

        message = f'Created {created_count} collection(s), moved {moved_count} object(s)'
        if skipped_count > 0:
            self.report({'WARNING'}, message + f', skipped {skipped_count} object(s) with component id out of range')
        else:
            self.report({'INFO'}, message)

        return {'FINISHED'}

    @staticmethod
    def get_component_id_from_object_name(object_name):
        """Component id from `C<序号>` name prefix or default `component N` markup, or None."""
        prefix_match = re.match(r'c(\d+)', object_name, re.IGNORECASE)
        if prefix_match is not None:
            return int(prefix_match.group(1))

        component_match = re.findall(r'.*component[_ -]*(\d+).*', object_name.lower())
        if len(component_match) == 0:
            return None
        return int(component_match[0])

    def add_component_collections(self, cfg):
        """Returns (number of created collections, number of moved objects, number of skipped objects)."""
        components_collection = cfg.component_collection
        if components_collection is None:
            raise ConfigError('component_collection', 'Components collection is not specified!')

        if not cfg.object_source_folder:
            raise ConfigError('object_source_folder', 'Object Sources folder is not specified!')
        object_source_folder = resolve_path(cfg.object_source_folder)
        if not object_source_folder.is_dir():
            raise ConfigError('object_source_folder', f'Object Sources folder "{object_source_folder}" does not exist!')

        try:
            extracted_object = read_metadata(object_source_folder / 'Metadata.json')
        except Exception as e:
            raise ConfigError('object_source_folder', f'Failed to read Metadata.json in Object Sources folder:\n{e}')

        # Sub-collections of Components collection by component id marked in their names
        component_collections = {}
        for collection in components_collection.children:
            match = re.search(r'\d+', collection.name)
            if match is not None:
                component_collections.setdefault(int(match.group()), collection)

        created_count = 0
        for component_id in range(len(extracted_object.components)):
            if component_id in component_collections:
                continue
            collection = new_collection(f'C{component_id}', col_parent=components_collection)
            collection.color_tag = 'COLOR_05'  # Blue
            component_collections[component_id] = collection
            created_count += 1

        # Move objects of Components collection to their component sub-collections
        moved_count = 0
        skipped_count = 0
        for obj in list(components_collection.objects):
            component_id = self.get_component_id_from_object_name(obj.name)
            if component_id is None:
                continue
            component_collection = component_collections.get(component_id)
            if component_collection is None:
                skipped_count += 1
                continue
            component_collection.objects.link(obj)
            components_collection.objects.unlink(obj)
            moved_count += 1

        return created_count, moved_count, skipped_count


class WWMI_Export(bpy.types.Operator):
    """
    Export object as WWMI mod
    """
    bl_idname = "wwmi_tools.export_mod"
    bl_label = "Export Mod"
    bl_description = "Export object as WWMI mod"

    def get_excluded_buffers(self, context):
        """
        Calculates list of exported buffers and processed semantics based on partial export settings
        Speeds up export of single buffer up to 5 times compared to full export
        """
        cfg = context.scene.wwmi_tools_settings

        if cfg.partial_export:
            # Loop data is used to create list of exported vertices, so there are only two options for partial export:
            # 1. Recalculate each time whenever Index / Vector / Color / TexCoord buffers is selected
            # 2. Load from cache if there is no Index / Vector / Color / TexCoord buffers selected
            exclude_buffers = []

            if not cfg.export_index:
                exclude_buffers.append('Index')
            if not cfg.export_positions:
                exclude_buffers.append('Position')
            if not cfg.export_blends:
                exclude_buffers.append('Blend')
            if not cfg.export_vectors:
                exclude_buffers.append('Vector')
            if not cfg.export_colors:
                exclude_buffers.append('Color')
            if not cfg.export_texcoords:
                exclude_buffers.append('TexCoord')
            if not cfg.export_shapekeys:
                exclude_buffers.append('ShapeKeyOffset')
                exclude_buffers.append('ShapeKeyVertexId')
                exclude_buffers.append('ShapeKeyVertexOffset')
                
            return exclude_buffers
    
        else:

            return []

    def execute(self, context):
        try:
            cfg = context.scene.wwmi_tools_settings

            clear_error(cfg)

            excluded_buffers = self.get_excluded_buffers(context)

            blender_export(self, context, cfg, excluded_buffers)
            
        except ConfigError as e:
            self.report({'ERROR'}, str(e))
            
        return {'FINISHED'}


class WWMI_ExtractFrameData(bpy.types.Operator):
    """
    Extract objects from frame dump
    """
    bl_idname = "wwmi_tools.extract_frame_data"
    bl_label = "Extract Objects From Dump"
    bl_description = "Extract objects from frame dump"

    def execute(self, context):
        try:
            cfg = context.scene.wwmi_tools_settings

            clear_error(cfg)

            output = extract_frame_data(cfg)
            
            objects_missing_shapekeys = []
            for object_hash, object_data in output.objects.items():
                if object_data.shapekeys.offsets_hash and not object_data.shapekeys.shapekey_offsets:
                    objects_missing_shapekeys.append(object_hash)
            if len(objects_missing_shapekeys) > 0:
                self.report({'WARNING'}, dedent(f"""
                    Objects {', '.join(objects_missing_shapekeys)} were skipped:
                    Frame dump is missing shapekeys data!
                    Try to make another dump with ongoing facial animation.
                """).strip())
            
        except ConfigError as e:
            self.report({'ERROR'}, str(e))
            
        return {'FINISHED'}


class WWMI_OpenIniTemplateEditor(bpy.types.Operator):
    """
    Open current custom template in internal or external editor.
    """
    bl_idname = "wwmi_tools.open_ini_template_editor"
    bl_label = "Edit Template"
    bl_description = "Open current custom template file in internal or external editor."

    def execute(self, context):
        cfg = context.scene.wwmi_tools_settings

        if cfg.custom_template_source == 'EXTERNAL':
            template_path = resolve_path(cfg.custom_template_path)
            if not template_path.is_file():
                raise ValueError(f'Custom ini template file not found: `{template_path}`!')
            subprocess.Popen([f'{str(template_path)}'], shell=True)
            return {'FINISHED'}

        text_name = "CustomIniTemplate"

        if text_name in bpy.data.texts:
            text = bpy.data.texts[text_name]
        else:
            text = bpy.data.texts.new(text_name)
        
        if not text.as_string().strip():
            text.clear()
            text.write(IniMaker.get_default_template(context, cfg, remove_code_comments=True))
            text.cursor_set(0)

        new_window = bpy.ops.wm.window_new()
        
        new_window_context = bpy.context.window_manager.windows[-1]

        # Switch the area to TEXT_EDITOR and assign the text
        for area in new_window_context.screen.areas:
            area.type = 'TEXT_EDITOR'
            text_area = area
            for space in area.spaces:
                if space.type == 'TEXT_EDITOR':
                    space.text = text

        # Toggle Tools sidebar
        if text_area:
            for region in text_area.regions:
                if region.type == 'UI':
                    bpy.ops.wm.context_toggle(data_path="space_data.show_region_ui")
                    break
        
        return {'FINISHED'}


class WWMI_IniTemplateEditor_ToggleLiveUpdates(bpy.types.Operator):
    bl_idname = "wwmi_tools.ini_template_start_live_updates"
    bl_label = "Start Ini Updates"
    bl_description = "Once started, WWMI Tools will run export with current settings and start writing mod.ini on each template edit.\n"
    "Warning! Mod export will be blocked until live updates are stopped!"

    def execute(self, context):
        cfg = context.scene.wwmi_tools_settings
        if cfg.custom_template_live_update:
            cfg.custom_template_live_update = False
        else:
            cfg.custom_template_live_update = True
            bpy.ops.wwmi_tools.export_mod()
        return {'FINISHED'}
    
    @classmethod
    def poll(cls, context):
        cfg = context.scene.wwmi_tools_settings
        return cfg.use_custom_template


class WWMI_IniTemplateEditor_Reset(bpy.types.Operator):
    bl_idname = "wwmi_tools.ini_template_editor_reset"
    bl_label = "Reset Template"
    bl_description = "Warning! This action will reset custom template to default!"

    def execute(self, context):
        cfg = context.scene.wwmi_tools_settings
        
        text_name = "CustomIniTemplate"

        if text_name in bpy.data.texts:
            text = bpy.data.texts[text_name]
        else:
            text = bpy.data.texts.new(text_name)
        
        text.clear()
        text.write(IniMaker.get_default_template(context, cfg, remove_code_comments=True))
        text.cursor_set(0)

        return {'FINISHED'}
    
    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)
    

class WWMI_TOOLS_PT_TEXT_EDITOR_IniTemplate(bpy.types.Panel):
    bl_label = "Ini Template - WWMI Tools"
    bl_space_type = "TEXT_EDITOR"
    bl_region_type = "UI"
    bl_category = "Text"

    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings
        
        if cfg.custom_template_live_update:
            layout.operator(WWMI_IniTemplateEditor_ToggleLiveUpdates.bl_idname, text="Stop Ini Updates")
        else:
            layout.operator(WWMI_IniTemplateEditor_ToggleLiveUpdates.bl_idname, text="Start Ini Updates")

        layout.operator(WWMI_IniTemplateEditor_Reset.bl_idname)


class UpdaterPanel(bpy.types.Panel):
    """Update Panel"""
    bl_label = "Update Settings"
    bl_idname = "WWMI_TOOLS_PT_UpdaterPanel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    # bl_context = "objectmode"
    bl_category = "WWMI Tools"
    bl_order = 99
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout

        # Call to check for update in background.
        # Note: built-in checks ensure it runs at most once, and will run in
        # the background thread, not blocking or hanging blender.
        # Internally also checks to see if auto-check enabled and if the time
        # interval has passed.
        addon_updater_ops.check_for_update_background()
        col = layout.column()
        col.scale_y = 0.7
        # Could also use your own custom drawing based on shared variables.
        if addon_updater_ops.updater.update_ready:
            layout.label(text="There's a new update available!", icon="INFO")

        # Call built-in function with draw code/checks.
        addon_updater_ops.update_notice_box_ui(self, context)
        addon_updater_ops.update_settings_ui(self, context)


class DebugPanel(bpy.types.Panel):
    """Debug Panel"""
    bl_label = "Debug Settings"
    bl_idname = "WWMI_TOOLS_PT_DebugPanel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    # bl_context = "objectmode"
    bl_category = "WWMI Tools"
    bl_order = 80
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        cfg = context.scene.wwmi_tools_settings

        layout.row().prop(cfg, 'allow_missing_shapekeys')
        layout.row().prop(cfg, 'remove_temp_object')
        layout.row().prop(cfg, 'export_on_reload')