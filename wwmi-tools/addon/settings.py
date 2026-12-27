import bpy

from bpy.props import BoolProperty, StringProperty, PointerProperty, IntProperty, FloatProperty, CollectionProperty

from .. import bl_info
from .. import __name__ as package_name
from .. import addon_updater_ops

from .modules.ini_toggles.props import IniToggles

from .exceptions import clear_error


class WWMI_Settings(bpy.types.PropertyGroup):

    def on_update_clear_error(self, property_name):
        if self.last_error_setting_name == property_name:
            clear_error(self)

    def on_update_bone_copy_armature(self, property_name):
        self.on_update_clear_error('bone_copy_origin_armature')
        self.on_update_clear_error('bone_copy_target_armature')
        if self.bone_copy_origin_armature is not None and self.bone_copy_target_armature is not None:
            # The picked object transform is applied as a global bone transform instead of the
            # Skeleton Merger scale, which would be applied during deformation matrix collection.
            self.skeleton_scale = 1.0

    def on_copy_textures_toggled(self, context):
        if self.copy_textures:
            self.export_textures = False

    def on_export_textures_toggled(self, context):
        if self.export_textures:
            self.copy_textures = False

    def on_component_from_collections_toggled(self, context):
        if self.component_from_collections:
            self.ignore_nested_collections = False

    def on_ignore_nested_collections_toggled(self, context):
        if self.ignore_nested_collections:
            self.component_from_collections = False

    wwmi_tools_version: bpy.props.StringProperty(
        name = "WWMI Tools Version",
        default = '.'.join(map(str, bl_info["version"]))
    ) # type: ignore

    required_wwmi_version: bpy.props.StringProperty(
        name = "Required WWMI Version",
        default = '.'.join(map(str, bl_info["wwmi_version"]))
    ) # type: ignore

    vertex_ids_cache: bpy.props.StringProperty(
        name = "Vertex Ids Cache",
        default = ""
    ) # type: ignore

    index_data_cache: bpy.props.StringProperty(
        name = "Index Data Cache",
        default = ""
    ) # type: ignore
    
    vertex_ids_cached_collection: PointerProperty(
        name="Loop Data Cached Components",
        type=bpy.types.Collection,
    ) # type: ignore

    tool_mode: bpy.props.EnumProperty(
        name="Mode",
        description="Defines list of available actions",
        items=[
            ('EXPORT_MOD', 'Export Mod', 'Export selected collection as WWMI mod'),
            ('IMPORT_OBJECT', 'Import Object', 'Import .ib ad .vb files from selected directory'),
            ('EXTRACT_FRAME_DATA', 'Extract Objects From Dump', 'Extract components of all WWMI-compatible objects from the selected frame dump directory'),
            ('TOOLS_MODE', 'Toolbox', 'Bunch of useful object actions'),
        ],
        update=lambda self, context: clear_error(self),
        default='EXTRACT_FRAME_DATA',
    ) # type: ignore

    ########################################
    # Extract Frame Data
    ########################################

    frame_dump_folder: StringProperty(
        name="Frame Dump",
        description="Frame dump files directory",
        default='',
        subtype="DIR_PATH",
        update=lambda self, context: self.on_update_clear_error('frame_dump_folder'),
    ) # type: ignore

    skip_small_textures: BoolProperty(
        name="Textures Filtering: Skip Small",
        description="Skip texture smaller than specified size",
        default=False,
    ) # type: ignore

    skip_small_textures_size: IntProperty(
        name="Min Size (KB)",
        description="Minimal texture size in KB. Default is 256KB",
        default=256,
    ) # type: ignore

    skip_jpg_textures: BoolProperty(
        name="Textures Filtering: Skip .jpg",
        description="Skip texture with .jpg extension. These textures are mostly gradients and other masks",
        default=False,
    ) # type: ignore

    skip_same_slot_hash_textures: BoolProperty(
        name="Textures Filtering: Skip Same Slot-Hash",
        description="Skip texture if its hash is found in same slot of all components. May filter out useful textures!",
        default=False,
    ) # type: ignore

    extract_output_folder: StringProperty(
        name="Output Folder",
        description="Extracted WWMI objects export directory",
        default='',
        subtype="DIR_PATH",
    ) # type: ignore

    ########################################
    # Object Import
    ########################################

    object_source_folder: StringProperty(
        name="Object Sources",
        description="Directory with components and textures of WWMI object",
        default='',
        subtype="DIR_PATH",
        update=lambda self, context: self.on_update_clear_error('object_source_folder'),
    ) # type: ignore

    color_storage: bpy.props.EnumProperty(
        name="Vertex Colors",
        description="Controls how color data is handled",
        items=[
            ('LINEAR', 'Linear', 'Display vertex colors as they actually are and store them with full float precision. Handle colors via `color_attributes`'),
            ('LEGACY', 'sRGB (legacy)', 'Display vertex colors as sRGB shifted and store them with 8-bit float precision. Handle colors via deprecated `vertex_colors`'),
        ],
        default='LINEAR',
    ) # type: ignore

    import_skeleton_type: bpy.props.EnumProperty(
        name="Skeleton",
        description="Controls the way of Vertex Groups handling",
        items=[
            ('MERGED', 'Merged', 'Imported mesh will have unified list of Vertex Groups, allowing to weight any vertex of any component to any bone. Mod Upsides: easy to weight, custom skeleton scale support, advanced weighting support (i.e. long hair to cape). Mod Downsides: model will be updated with 1 frame delay, mod will pause while there are more than one of same modded object on screen. Suggested usage: new modders, character or echo mods with complex weights.'),
            ('COMPONENT', 'Per-Component', 'Imported mesh will have its Vertex Groups split into per component lists, restricting weighting of any vertex only to its parent component. Mod Upsides: no 1-frame delay for model updates, minor performance gain. Mod downsides: hard to weight, very limited weighting options, no custom skeleton scale support. Suggested usage: weapon mods and simple retextures.'),
        ],
        default=0,
    ) # type: ignore

    skip_empty_vertex_groups: BoolProperty(
        name="Skip Empty Vertex Groups",
        description="Automatically remove zero-weight Vertex Groups from imported components. This way VG list of each component will contain only actually used VGs",
        default=False,
    ) # type: ignore

    mirror_mesh: BoolProperty(
        name="Mirror Mesh",
        description="Automatically mirror mesh to match actual in-game left-right. Transformation applies to the data itself and does not affect Scale X of Transform section in Object Properties",
        default=True,
    ) # type: ignore

    ########################################
    # Mod Export
    ########################################
    
    # General

    component_collection: PointerProperty(
        name="Components",
        description="Collection with WWMI object's components named like `Component 0` or `Component_1 RedHat` or `Dat Gas cOmPoNENT- 3 OMG` (lookup RegEx: r'.*component[_ -]*(\d+).*')",
        type=bpy.types.Collection,
        update=lambda self, context: self.on_update_clear_error('component_collection'),
        # default=False
    ) # type: ignore

    mod_output_folder: StringProperty(
        name="Mod Folder",
        description="Mod export directory to place mod.ini and Meshes&Textures folders into",
        default='',
        subtype="DIR_PATH",
        update=lambda self, context: self.on_update_clear_error('mod_output_folder'),
    ) # type: ignore

    texture_mode: bpy.props.EnumProperty(
        name="Texture",
        description="Controls how textures are referenced in exported mod.ini",
        items=[
            ('DHASH', 'dHash', 'Matches textures by content dhash via ps-t[Filter] slot scan (requires new XXMI kernel)\nRequires re-extracted frame dump (c= f= t= d= filenames)\n按贴图内容 dhash 匹配槽位（需新版 XXMI 内核，dump 需重新提取）'),
            ('SLOT', 'Slot (NodeGroup)', 'Requires ShaderTextureUsage.json\nReads materials per object for texture slot overrides.\n读取物体的材质信息用于纹理槽位覆盖'),
            ('HASH_NG', 'Hash (NodeGroup)', 'Reference textures by hash\nRequires ShaderTextureUsage.json\n按槽位记录的 hash 匹配纹理'),
            ('DHASH_NG', 'dHash (NodeGroup)', 'Requires ShaderTextureUsage.json with dhash data (new XXMI kernel)\nMatches texture slots by content dhash via ps-t[Filter] slot scan\n(SnapshotInitialTextures/RestoreInitialTextures)\n按贴图内容 dhash 匹配槽位（需新版 XXMI 内核支持）'),
        ],
        default='SLOT',
        update=lambda self, context: setattr(self, 'copy_textures', False) if self.texture_mode in ('SLOT', 'DHASH_NG') else None,
    ) # type: ignore

    max_ps_t: IntProperty(
        name="Max PS-T",
        description="控制模板中ps-t槽位的最大编号（如设置为7则最多到ps-t7）。影响CommandListTriggerResourceOverrides、ResourceBackup_ps-t、CommandListBackupTexture、CommandListRestoreTexture",
        default=11,
        min=1,
    ) # type: ignore

    mod_skeleton_type: bpy.props.EnumProperty(
        name="Skeleton",
        description="Select the same skeleton type that was used for import! Defines logic of exported mod.ini.",
        items=[
            ('MERGED', 'Merged', 'Mesh with this skeleton should have unified list of Vertex Groups'),
            ('MERGED_INSTANCE', 'Merged Instance', 'Merged skeleton with support for multiple instances of the same object on screen (uses 16-bit blend indices, export Blend_R16.buf)'),
            ('COMPONENT', 'Per-Component', 'Mesh with this skeleton should have its Vertex Groups split into per-component lists.'),
        ],
        default='MERGED_INSTANCE',
    ) # type: ignore

    mod_merged_instance_count: IntProperty(
        name="Instance Count",
        description="Number of simultaneous instances of the modded object to support. Defines how many skeleton merge slots (merge_status_id, pools, etc.) are generated in the exported mod.ini",
        default=3,
        min=1,
        max=16,
    ) # type: ignore

    bone_copy_origin_armature: PointerProperty(
        name="Origin Skeleton",
        description="额外功能，非必选项。Skeleton extracted from the game, never modified. Used as the reference to detect bones moved in the target skeleton",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == 'ARMATURE',
        update=lambda self, context: self.on_update_bone_copy_armature('bone_copy_origin_armature'),
    ) # type: ignore

    bone_copy_target_armature: PointerProperty(
        name="Target Skeleton",
        description="额外功能，非必选项。Modified skeleton. Bones beyond the original skeleton range are extra bones and get indices assigned automatically (names can be arbitrary like `extra-a`; names ending with `copy <source index>` repeat that original bone's motion, legacy names like `553 copy 67` are also accepted with the leading index ignored). Bones whose rest transform differs from the origin skeleton are displaced. Leave empty to disable the module",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == 'ARMATURE',
        update=lambda self, context: self.on_update_bone_copy_armature('bone_copy_target_armature'),
    ) # type: ignore

    bone_copy_global_transform: PointerProperty(
        name="整体变换",
        description="可选对象。读取该对象的物体变换作为骨骼的整体变换，在父子级形变计算完成后叠加（可使用空物体控制整体缩放/位移）",
        type=bpy.types.Object,
        update=lambda self, context: self.on_update_clear_error('bone_copy_global_transform'),
    ) # type: ignore

    apply_all_modifiers: BoolProperty(
        name="Apply All Modifiers",
        description="Automatically apply all visible modifiers to temporary copies of each object",
        default=False,
    ) # type: ignore

    tangent_source: bpy.props.EnumProperty(
        name="Tangent",
        description="用于计算切线的 UV 层",
        items=[
            ('DEFAULT', 'Default', '从 TEXCOORD.xy 生成切线'),
            ('ACTIVE_UV', 'Active UV', '合并前逐物体按各自的活动 UV 层生成切线并烘焙到网格属性，不新增 UV 层'),
            ('OBJECT_SOURCES', 'Object Sources', '逐个 Component 校验原始 VB 中的切线数据，反推其使用的 UV 层；结果按 Object Sources 缓存'),
        ],
        default='OBJECT_SOURCES',
    ) # type: ignore

    tangent_uv_cache: bpy.props.StringProperty(
        name="Tangent UV Cache",
        description="Cache of detected tangent source UV layers per Object Sources folder (JSON)",
        default="",
    ) # type: ignore

    copy_textures: BoolProperty(
        name="Copy Textures",
        description="Copy texture files to export folder",
        default=False,
        update=lambda self, context: self.on_copy_textures_toggled(context),
    ) # type: ignore

    export_textures: BoolProperty(
        name="Export Textures",
        description="Export textures in slot mode (convert non-DDS textures to DDS format)",
        default=True,
        update=lambda self, context: self.on_export_textures_toggled(context),
    ) # type: ignore

    not_origin: BoolProperty(
        name="Not Origin",
        description="dHash mode: skip textures from the Object Sources folder\n源文件夹（Object Sources）中的原始纹理不导出也不写入 ini",
        default=False,
    ) # type: ignore

    # UI state: Branch Options drawer (instance count / texture export options / component by collection / List GUI)
    show_branch_features: BoolProperty(
        name="Show Branch Features",
        description="展开「Branch Options/分支选项」抽屉（实例数量、导出纹理等分支相关设置）",
        default=False,
    ) # type: ignore

    write_ini: BoolProperty(
        name="Write Mod INI",
        description="Write new .ini to export folder",
        default=True,
    ) # type: ignore

    comment_ini: BoolProperty(
        name="Comment INI code",
        description="Add comments to INI code, useful if you want to get better idea how it works",
        default=False,
    ) # type: ignore
    
    ignore_nested_collections: BoolProperty(
        name="Ignore Nested Collections",
        description="If enabled, objects inside nested collections inside Components collection won't be exported",
        default=True,
        update=lambda self, context: self.on_ignore_nested_collections_toggled(context),
    ) # type: ignore

    component_from_collections: BoolProperty(
        name="Component By Collection",
        description="将 Components 集合下的子集合视为 Component：子集合名中的第一个数字即 Component 编号（`C0_帽子` → Component 0、`Component 1` → Component 1），该子集合（含更深层嵌套）下的所有物体都归入此 Component。根集合及非 Component 子集合下的物体仍按物体名匹配。与 `Ignore Nested Collections` 互斥",
        default=False,
        update=lambda self, context: self.on_component_from_collections_toggled(context),
    ) # type: ignore

    ignore_hidden_collections: BoolProperty(
        name="Ignore Hidden Collections",
        description="If enabled, objects from hidden nested collections inside Components collection won't be exported",
        default=True,
    ) # type: ignore
    
    ignore_hidden_objects: BoolProperty(
        name="Ignore Hidden Objects",
        description="If enabled, hidden objects inside Components collection won't be exported",
        default=False,
    ) # type: ignore
    
    ignore_muted_shape_keys: BoolProperty(
        name="Ignore Muted Shape Keys",
        description="If enabled, muted (unchecked) shape keys won't be exported",
        default=True,
    ) # type: ignore

    # Advanced
    
    add_missing_vertex_groups: BoolProperty(
        name="Add Missing Vertex Groups",
        description="Fill gaps in Vertex Groups list based on VG names (i.e. add group '1' between '0' and '2' if it's missing)",
        default=False,
    ) # type: ignore
    
    fill_missing_mesh_data: BoolProperty(
        name="Fill Missing Mesh Data",
        description="Automatically generate missing COLOR (fill with [0, 0.25, 0, 1.0]), COLOR1 (black), TEXCOORD.xy (empty UV), TEXCOORD1.xy (copy of TEXCOORD.xy) and TEXCOORD2.xy (frontal projection)",
        default=False,
    ) # type: ignore

    unrestricted_custom_shape_keys: BoolProperty(
        name="Unrestricted Custom Shape Keys",
        description="Allows to use Custom Shape Keys for components that don't have them by default. Generates extra mod.ini logic",
        default=False,
    ) # type: ignore

    skeleton_scale: FloatProperty(
        name="Skeleton Scale",
        description="Scales model in-game (default is 1.0). Not supported for Per-Component Skeleton",
        default=1.0,
    ) # type: ignore

    partial_export: BoolProperty(
        name="Partial Export",
        description="For advanced usage only. Allows to export only selected buffers. Speeds up export when you're sure that there were no changes to certain data since previous export. Disables INI generation and assets copying",
        default=False,
    ) # type: ignore

    # Partial Export

    export_index: BoolProperty(
        name="Index Buffer",
        description="Contains data that associates vertices with faces",
        default=True,
    ) # type: ignore

    export_positions: BoolProperty(
        name="Position Buffer",
        description="Contains coordinates of each vertex",
        default=True,
    ) # type: ignore

    export_blends: BoolProperty(
        name="Blend Buffer",
        description="Contains VG ids and weights of each vertex",
        default=True,
    ) # type: ignore

    export_vectors: BoolProperty(
        name="Vector Buffer",
        description="Contains normals and tangents",
        default=True,
    ) # type: ignore

    export_colors: BoolProperty(
        name="Color Buffer",
        description="Contains vertex color attribute named COLOR",
        default=True,
    ) # type: ignore

    export_texcoords: BoolProperty(
        name="TexCoord Buffer",
        description="Contains UVs and vertex color attribute named COLOR1",
        default=True,
    ) # type: ignore

    export_shapekeys: BoolProperty(
        name="Shape Keys Buffers",
        description="Contains shape keys data",
        default=True,
    ) # type: ignore

    # Mod Info

    mod_name: StringProperty(
        name="Mod Name",
        description="Name of mod to be displayed in user notifications and mod managers",
        default='Unnamed Mod',
    ) # type: ignore

    mod_author: StringProperty(
        name="Author Name",
        description="Name of mod author to be displayed in user notifications and mod managers",
        default='Unknown Author',
    ) # type: ignore

    mod_desc: StringProperty(
        name="Mod Description",
        description="Short mod description to be displayed in user notifications and mod managers",
        default='',
    ) # type: ignore

    mod_link: StringProperty(
        name="Mod Link",
        description="Link to mod web page to be displayed in user notifications and mod managers",
        default='',
    ) # type: ignore

    mod_logo: StringProperty(
        name="Mod Logo",
        description="Texture with 512x512 size and .dds extension (BC7 SRGB) to be displayed in user notifications and mod managers, will be placed to /Textures/Logo.dds",
        default='',
        subtype="FILE_PATH",
    ) # type: ignore

    # Ini Template

    use_custom_template: BoolProperty(
        name="Use Custom Template",
        description="Use configured jinja2 template to build fully custom mod.ini.",
        default=False,
        update=lambda self, context: self.on_update_clear_error('use_custom_template'),
    ) # type: ignore

    custom_template_live_update: BoolProperty(
        name="Template Live Updates",
        description="Controls state of live ini generation thread.",
        default=False,
    ) # type: ignore

    custom_template_source: bpy.props.EnumProperty(
        name="Storage",
        description="Select custom template storage type.",
        items=[
            ('INTERNAL', 'Built-in Editor', 'Use Blender scripting tab file as custom template.'),
            ('EXTERNAL', 'External File', 'Use specified file as custom template.'),
        ],
        default=0,
        update=lambda self, context: self.on_update_clear_error('use_custom_template'),
    ) # type: ignore

    custom_template_path: StringProperty(
        name="Custom Template File",
        description="Path to mod.ini template file.\nTo create new file, copy template text from built-in editor to new text file.",
        default='',
        subtype="FILE_PATH",
        update=lambda self, context: self.on_update_clear_error('custom_template_path'),
    ) # type: ignore

    # Ini Toggles

    use_ini_toggles: BoolProperty(
        name="Use Ini Toggles",
        description="Add configured Ini Toggles logic to mod.ini",
        default=False,
    ) # type: ignore

    use_list_gui: BoolProperty(
        name="List GUI",
        description="Generate GUI folder with ListGUI.ini, UI images and hlsl shader for in-game object toggle menu",
        default=False,
        # One-way sync: toggling List GUI also toggles Use Ini Toggles (not vice versa)
        update=lambda self, context: setattr(self, 'use_ini_toggles', self.use_list_gui),
    ) # type: ignore

    ini_toggles: bpy.props.PointerProperty(
        type=IniToggles,
    ) # type: ignore

    # Debug

    allow_missing_shapekeys: BoolProperty(
        name="Extract Objects With Missing Shapekeys",
        description="Do not skip extraction of objects with missing shapekeys data (normally user should re-dump during some facial animation).",
        default=False,
    ) # type: ignore

    remove_temp_object: BoolProperty(
        name="Remove Temp Object",
        description="Remove temporary object built from merged components after export. May be useful to uncheck for debug purposes",
        default=True,
    ) # type: ignore

    export_on_reload: BoolProperty(
        name="Export On Reload",
        description="Trigger mod export on addon reload. Useful for export debugging.",
        default=False,
    ) # type: ignore

    # Service

    last_error_setting_name: StringProperty(
        name="Last Error Setting Name",
        description="Name of setting property which was cause of last error.",
        default='component_collection',
    ) # type: ignore

    last_error_text: StringProperty(
        name="Last Error Text",
        description="Text of last error.",
        default='Collection must be filled!',
    ) # type: ignore


class Preferences(bpy.types.AddonPreferences):
    """Preferences updater"""
    bl_idname = package_name
    # Addon updater preferences.

    auto_check_update: BoolProperty(
        name="Auto-check for Update",
        description="If enabled, auto-check for updates using an interval",
        default=True) # type: ignore

    updater_interval_months: IntProperty(
        name='Months',
        description="Number of months between checking for updates",
        default=0,
        min=0) # type: ignore

    updater_interval_days: IntProperty(
        name='Days',
        description="Number of days between checking for updates",
        default=1,
        min=0,
        max=31) # type: ignore

    updater_interval_hours: IntProperty(
        name='Hours',
        description="Number of hours between checking for updates",
        default=0,
        min=0,
        max=23) # type: ignore

    updater_interval_minutes: IntProperty(
        name='Minutes',
        description="Number of minutes between checking for updates",
        default=0,
        min=0,
        max=59) # type: ignore

    def draw(self, context):
        layout = self.layout
        print(addon_updater_ops.get_user_preferences(context))
        # Works best if a column, or even just self.layout.
        mainrow = layout.row()
        col = mainrow.column()
        # Updater draw function, could also pass in col as third arg.
        addon_updater_ops.update_settings_ui(self, context)

        # Alternate draw function, which is more condensed and can be
        # placed within an existing draw function. Only contains:
        #   1) check for update/update now buttons
        #   2) toggle for auto-check (interval will be equal to what is set above)
        # addon_updater_ops.update_settings_ui_condensed(self, context, col)

        # Adding another column to help show the above condensed ui as one column
        # col = mainrow.column()
        # col.scale_y = 2
        # ops = col.operator("wm.url_open","Open webpage ")
        # ops.url=addon_updater_ops.updater.website
