"""Blendy's session-only F1 panel, loaded only by Blendy-launched Blender."""
bl_info = {
    "name": "Blendy Launcher Support",
    "author": "Blendy",
    "version": (1, 0, 0),
    "blender": (3, 6, 0),
    "location": "3D View > Sidebar > Blendy",
    "description": "Session-only Blendy tools. Active only when Blender is launched through Blendy.",
    "category": "3D View",
}
import bpy
import json
import os
import sqlite3
import socketserver
import threading
import queue
import secrets
import math
import mathutils
import sys
import traceback
import importlib.util
import urllib.parse

# The shared helper is bundled beside this bridge in Blendy's one-file build.
_BRIDGE_DIR=os.path.dirname(os.path.abspath(__file__))
# Do not add the PyInstaller extraction directory to Blender's sys.path. It
# contains native extensions for Blendy's bundled Python (for example
# _ssl.pyd), which can conflict with Blender's embedded Python version. The
# helper is loaded directly from its file below and needs no path insertion.
sys.path[:]=[entry for entry in sys.path if os.path.normcase(os.path.abspath(entry or os.curdir))!=os.path.normcase(_BRIDGE_DIR)]
_AI_HELPER_PATH=os.path.join(_BRIDGE_DIR,"blendy_ai.py")
_AI_HELPER_SPEC=importlib.util.spec_from_file_location("_blendy_session_ai",_AI_HELPER_PATH)
if _AI_HELPER_SPEC is None or _AI_HELPER_SPEC.loader is None:
    raise ImportError("Blendy's bundled Assistant helper is missing from this launch session.")
blendy_ai=importlib.util.module_from_spec(_AI_HELPER_SPEC)
_AI_HELPER_SPEC.loader.exec_module(blendy_ai)

DB_PATH = os.environ.get("BLENDY_DB_PATH", "")
PROFILE_NAME = os.environ.get("BLENDY_PROFILE_NAME", "Blender Artist")
ACTIVE_PROFILE_ID = os.environ.get("BLENDY_PROFILE_ID", "main")
_ORIGINAL = {}
_RPC_PORT = int(os.environ.get("BLENDY_MCP_RPC_PORT", "0") or "0")
_RPC_TOKEN = os.environ.get("BLENDY_MCP_RPC_TOKEN", "")
_RPC_QUEUE = queue.Queue()
_RPC_SERVER = None
_SETTINGS_PROPERTY_NAMES = set()
_FESTIVE_ENUM_ITEMS = []
_AI_RESULT_QUEUE = queue.Queue()
_AI_RUNNING = False
_AI_STATUS = "Ready. Add your API key in Blendy Settings → Assistant."
_MOCAP_ACTIVE = None
_MOCAP_STATUS = "Choose a reference video and a humanoid armature to begin."

FESTIVE_PRESETS = {
    "thanksgiving": {"name":"Thanksgiving", "accent":"#D5823E", "base":"#38291F"},
    "halloween": {"name":"Halloween", "accent":"#FF762B", "base":"#302238"},
    "st_patricks": {"name":"St. Patrick’s Day", "accent":"#35B96C", "base":"#20352C"},
    "christmas": {"name":"Christmas", "accent":"#D94A58", "base":"#25372F"},
    "valentines": {"name":"Valentine’s Day", "accent":"#E36A91", "base":"#382630"},
    "easter": {"name":"Easter", "accent":"#A384E8", "base":"#2D2940"},
    "summer": {"name":"Summer", "accent":"#FFD166", "base":"#293747"},
    "new_year": {"name":"New Year", "accent":"#E5C86A", "base":"#272A39"},
}

def _capture_original():
    prefs = bpy.context.preferences
    view = prefs.view
    _ORIGINAL["ui_scale"] = float(view.ui_scale)
    _ORIGINAL["show_tooltips"] = bool(view.show_tooltips)
    _ORIGINAL["use_preferences_save"] = bool(prefs.use_preferences_save)
    screen = getattr(bpy.context, "screen", None)
    _ORIGINAL["show_statusbar"] = getattr(screen, "show_statusbar", True)
    themes = []
    for theme in prefs.themes:
        ui = theme.user_interface
        colors = {}
        for widget_name in ("wcol_regular", "wcol_tool", "wcol_toolbar_item", "wcol_tab", "wcol_radio", "wcol_toggle"):
            widget = getattr(ui, widget_name, None)
            if widget is not None:
                colors[widget_name] = {prop: tuple(getattr(widget, prop)) for prop in ("inner", "inner_sel")}
        colors["editor_outline_active"] = tuple(ui.editor_outline_active)
        themes.append(colors)
    _ORIGINAL["themes"] = themes

def _restore_original(_dummy=None):
    if not _ORIGINAL:
        return
    try:
        prefs = bpy.context.preferences
        prefs.view.ui_scale = _ORIGINAL["ui_scale"]
        prefs.view.show_tooltips = _ORIGINAL["show_tooltips"]
        screen = getattr(bpy.context, "screen", None)
        if screen is not None:
            screen.show_statusbar = _ORIGINAL["show_statusbar"]
        for theme, saved in zip(prefs.themes, _ORIGINAL["themes"]):
            ui = theme.user_interface
            for widget_name, colors in saved.items():
                if widget_name == "editor_outline_active":
                    ui.editor_outline_active = colors
                    continue
                widget = getattr(ui, widget_name, None)
                if widget is not None:
                    for prop, value in colors.items():
                        setattr(widget, prop, value)
    except Exception as exc:
        print("Blendy: couldn't restore temporary Blender appearance:", exc)

def _apply_appearance(data):
    prefs = bpy.context.preferences
    if "blender_ui_scale" in data:
        prefs.view.ui_scale = float(data["blender_ui_scale"])
    if "blender_show_tooltips" in data:
        prefs.view.show_tooltips = bool(data["blender_show_tooltips"])
    screen = getattr(bpy.context, "screen", None)
    if screen is not None and "blender_show_status" in data:
        screen.show_statusbar = bool(data["blender_show_status"])
    accent = data.get("blender_accent_rgb")
    choice = data.get("blender_theme_choice", "DARK")
    if accent:
        accent = tuple(float(v) for v in accent[:3]) + (1.0,)
        base_hex=data.get("blender_festive_base", "")
        if isinstance(base_hex,str) and len(base_hex)==7 and base_hex.startswith("#"):
            try:base=tuple(int(base_hex[i:i+2],16)/255 for i in (1,3,5))+(1.0,)
            except ValueError:base=(0.12, 0.12, 0.14, 1.0) if choice == "DARK" else (0.72, 0.72, 0.75, 1.0)
        else:base=(0.12, 0.12, 0.14, 1.0) if choice == "DARK" else (0.72, 0.72, 0.75, 1.0)
        for theme in prefs.themes:
            ui = theme.user_interface
            for widget_name in ("wcol_regular", "wcol_tool", "wcol_toolbar_item", "wcol_tab", "wcol_radio", "wcol_toggle"):
                widget = getattr(ui, widget_name, None)
                if widget is not None:
                    widget.inner = base
                    widget.inner_sel = accent
            ui.editor_outline_active = accent

def _permission(key):
    permissions=_read().get("mcp_permissions",{})
    return bool(permissions.get(key,key=="scene_read")) if isinstance(permissions,dict) else key=="scene_read"

def _palette_items(self,context):
    if not DB_PATH:return [("","No palettes saved","")]
    try:
        with sqlite3.connect(DB_PATH) as db:rows=db.execute("SELECT name FROM profile_palettes WHERE profile_id=? ORDER BY name",(ACTIVE_PROFILE_ID,)).fetchall()
        return [(name,name,"Apply saved palette "+name) for (name,) in rows] or [("","No palettes saved","")]
    except sqlite3.Error:return [("","No palettes saved","")]

def _profile_items(self,context):
    try:
        with sqlite3.connect(DB_PATH) as db:rows=db.execute("SELECT id,name FROM profiles ORDER BY created_at,id").fetchall()
        return [(pid,name,"Use profile "+name) for pid,name in rows] or [(ACTIVE_PROFILE_ID,PROFILE_NAME,"Current profile")]
    except sqlite3.Error:return [(ACTIVE_PROFILE_ID,PROFILE_NAME,"Current profile")]

def _all_festive_presets():
    presets={key:dict(value) for key,value in FESTIVE_PRESETS.items()}
    custom=_read().get("blender_festive_presets",{})
    if isinstance(custom,dict):
        for key,value in custom.items():
            if isinstance(value,dict) and value.get("name") and value.get("accent") and value.get("base"):
                presets[str(key)]=dict(value)
    return presets

def _festive_items(self,context):
    presets=_all_festive_presets()
    # Blender retains strings returned by dynamic enum callbacks. Keep the tuple
    # objects alive to avoid flaky/empty dropdowns after redraws.
    _FESTIVE_ENUM_ITEMS[:] = [(key,str(value["name"]),"Apply the "+str(value["name"])+" Blender theme") for key,value in presets.items()]
    return _FESTIVE_ENUM_ITEMS or [("thanksgiving","Thanksgiving","Apply Thanksgiving")]

def _palette_names():
    return [item[0] for item in _palette_items(None,None) if item[0]]

def _hex_from_color(color):
    return "#"+"".join(f"{int(max(0,min(1,c))*255+0.5):02X}" for c in color[:3])

def _update_from_hex(self,context):
    try:
        value=self.accent_hex.strip().lstrip("#")
        if len(value)!=6: return
        rgb=tuple(int(value[i:i+2],16)/255 for i in (0,2,4)); self.accent=rgb
    except ValueError:pass

def _vector(value, label, low=-1_000_000, high=1_000_000):
    if not isinstance(value,(list,tuple)) or len(value)!=3:raise ValueError(label+" must be a three-number vector")
    result=tuple(float(v) for v in value)
    if not all(math.isfinite(v) and low<=v<=high for v in result):raise ValueError(label+" values are outside the supported range")
    return result

def _execute_tool(name,args):
    if not isinstance(args,dict):raise ValueError("Tool arguments must be an object")
    scene=bpy.context.scene
    if name=="scene_summary":
        return {"scene":scene.name,"frame":scene.frame_current,"render_engine":scene.render.engine,"objects":len(scene.objects),"object_types":{kind:sum(obj.type==kind for obj in scene.objects) for kind in sorted({obj.type for obj in scene.objects})}}
    if name=="list_objects":
        return [{"name":o.name,"type":o.type,"location":list(o.location),"rotation_degrees":[math.degrees(v) for v in o.rotation_euler],"scale":list(o.scale)} for o in scene.objects]
    if name=="get_object":
        obj=bpy.data.objects.get(str(args.get("name","")))
        if obj is None:raise ValueError("Object not found")
        return {"name":obj.name,"type":obj.type,"location":list(obj.location),"rotation_degrees":[math.degrees(v) for v in obj.rotation_euler],"scale":list(obj.scale),"materials":[m.name if m else None for m in getattr(getattr(obj,"data",None),"materials",[])]}
    if name=="list_materials":
        return [{"name":m.name,"users":m.users,"nodes":bool(m.use_nodes)} for m in bpy.data.materials]
    if name=="create_primitive":
        primitive=str(args.get("primitive","CUBE")); location=_vector(args.get("location",[0,0,0]),"location")
        operations={"CUBE":bpy.ops.mesh.primitive_cube_add,"UV_SPHERE":bpy.ops.mesh.primitive_uv_sphere_add,"CYLINDER":bpy.ops.mesh.primitive_cylinder_add,"CONE":bpy.ops.mesh.primitive_cone_add,"TORUS":bpy.ops.mesh.primitive_torus_add,"PLANE":bpy.ops.mesh.primitive_plane_add}
        if primitive not in operations:raise ValueError("Unsupported primitive")
        operations[primitive](location=location); obj=bpy.context.object
        if args.get("name"):obj.name=str(args["name"])[:64]
        return {"name":obj.name,"type":obj.type,"location":list(obj.location)}
    if name=="set_transform":
        obj=bpy.data.objects.get(str(args.get("name","")))
        if obj is None:raise ValueError("Object not found")
        changed=[]
        if "location" in args:obj.location=_vector(args["location"],"location"); changed.append("location")
        if "rotation_degrees" in args:obj.rotation_euler=tuple(math.radians(v) for v in _vector(args["rotation_degrees"],"rotation",-360000,360000)); changed.append("rotation")
        if "scale" in args:
            scale=_vector(args["scale"],"scale",0.001,1000); obj.scale=scale; changed.append("scale")
        if not changed:raise ValueError("Provide at least one transform to change")
        return {"name":obj.name,"updated":changed}
    if name=="create_material":
        obj=bpy.data.objects.get(str(args.get("object_name","")))
        if obj is None or not hasattr(obj.data,"materials"):raise ValueError("Target object not found or cannot use materials")
        color=args.get("color")
        if not isinstance(color,(list,tuple)) or len(color)!=4:raise ValueError("Color must be an RGBA vector")
        color=tuple(float(v) for v in color)
        if not all(math.isfinite(v) and 0<=v<=1 for v in color):raise ValueError("Color values must be between 0 and 1")
        mat=bpy.data.materials.new(str(args.get("name","Blendy Material"))[:64]); mat.diffuse_color=color; mat.use_nodes=True
        bsdf=mat.node_tree.nodes.get("Principled BSDF")
        if bsdf:bsdf.inputs["Base Color"].default_value=color
        obj.data.materials.append(mat)
        return {"material":mat.name,"assigned_to":obj.name,"color":list(color)}
    if name=="create_light":
        kind=str(args.get("type","AREA"));
        if kind not in ("POINT","AREA","SUN","SPOT"):raise ValueError("Unsupported light type")
        loc=_vector(args.get("location",[4,-4,5]),"location"); energy=float(args.get("energy",1000))
        if not math.isfinite(energy) or not 0<=energy<=100000:raise ValueError("Light energy must be between 0 and 100000")
        data=bpy.data.lights.new(str(args.get("name","Blendy Light"))[:64],kind); data.energy=energy
        if "color" in args:
            color=tuple(float(v) for v in args["color"])
            if len(color)!=3 or not all(math.isfinite(v) and 0<=v<=1 for v in color):raise ValueError("Light RGB values must be between 0 and 1")
            data.color=color
        obj=bpy.data.objects.new(data.name,data); scene.collection.objects.link(obj); obj.location=loc
        return {"name":obj.name,"type":kind,"energy":energy,"location":list(loc)}
    if name=="create_camera":
        loc=_vector(args.get("location",[7,-7,5]),"location"); rot=tuple(math.radians(v) for v in _vector(args.get("rotation_degrees",[63,0,46]),"rotation",-360000,360000))
        lens=float(args.get("lens",50))
        if not math.isfinite(lens) or not 1<=lens<=500:raise ValueError("Lens must be between 1 and 500 mm")
        data=bpy.data.cameras.new(str(args.get("name","Blendy Camera"))[:64]); data.lens=lens
        obj=bpy.data.objects.new(data.name,data); scene.collection.objects.link(obj); obj.location=loc; obj.rotation_euler=rot; scene.camera=obj
        return {"name":obj.name,"lens":lens,"active_camera":True}
    if name=="keyframe_transform":
        obj=bpy.data.objects.get(str(args.get("name","")))
        if obj is None:raise ValueError("Object not found")
        frame=int(args.get("frame",scene.frame_current))
        if not 0<=frame<=1_000_000:raise ValueError("Frame must be between 0 and 1,000,000")
        old=scene.frame_current; scene.frame_set(frame)
        for prop in ("location","rotation_euler","scale"):obj.keyframe_insert(data_path=prop,frame=frame)
        scene.frame_set(old)
        return {"name":obj.name,"frame":frame,"keyed":["location","rotation","scale"]}
    raise ValueError("Tool is not in the Blender session allowlist")

def _drain_rpc_queue():
    while True:
        try:request=_RPC_QUEUE.get_nowait()
        except queue.Empty:break
        try:request["response"]={"ok":True,"result":_execute_tool(request["tool"],request["arguments"])}
        except Exception as exc:request["response"]={"ok":False,"error":str(exc)}
        finally:request["event"].set()
    return 0.03

def _start_rpc_server():
    global _RPC_SERVER
    if not _RPC_PORT or not _RPC_TOKEN:return
    bridge_token=_RPC_TOKEN
    class RequestHandler(socketserver.StreamRequestHandler):
        def handle(self):
            if self.client_address[0] not in ("127.0.0.1","::1"):return
            line=self.rfile.readline(1_000_001)
            if len(line)>1_000_000:return
            try:
                request=json.loads(line)
                if not secrets.compare_digest(str(request.get("token","")),bridge_token):raise ValueError("Unauthorized local session")
                tool=request.get("tool"); args=request.get("arguments",{})
                if tool=="session_status":response={"ok":True,"result":{"status":"ready","profile":PROFILE_NAME}}
                else:
                    item={"tool":tool,"arguments":args,"event":threading.Event(),"response":{}}
                    _RPC_QUEUE.put(item)
                    if not item["event"].wait(35):raise TimeoutError("Blender did not complete this operation in time")
                    response=item["response"]
                self.wfile.write(json.dumps(response,ensure_ascii=False).encode("utf-8")+b"\n")
            except Exception as exc:
                self.wfile.write(json.dumps({"ok":False,"error":str(exc)}).encode()+b"\n")
    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address=True
        daemon_threads=True
    _RPC_SERVER=Server(("127.0.0.1",_RPC_PORT),RequestHandler)
    threading.Thread(target=_RPC_SERVER.serve_forever,name="BlendyLocalRPC",daemon=True).start()
    if not bpy.app.timers.is_registered(_drain_rpc_queue):bpy.app.timers.register(_drain_rpc_queue,first_interval=0.03)

def _stop_rpc_server():
    global _RPC_SERVER
    if _RPC_SERVER:
        _RPC_SERVER.shutdown(); _RPC_SERVER.server_close(); _RPC_SERVER=None

def _read():
    try:
        with sqlite3.connect(DB_PATH, timeout=5) as db:
            rows=db.execute("SELECT key,value FROM profile_settings WHERE profile_id=?",(ACTIVE_PROFILE_ID,)).fetchall()
            return {key:_decode(key,value) for key,value in rows}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {}

def _decode(key,value):
    if key in ("blender_accent_rgb","mcp_permissions","recent_projects","blender_festive_presets","blendy_ai_usage"):
        try:return json.loads(value)
        except (ValueError,TypeError):return value
    if key in ("blender_show_status", "blender_show_tooltips"):
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if key == "blender_ui_scale":
        try:return float(value)
        except (ValueError,TypeError):return 1.0
    return value

def _write(data):
    if not DB_PATH:
        return
    try:
        with sqlite3.connect(DB_PATH, timeout=5) as db:
            db.executemany("INSERT INTO profile_settings(profile_id,key,value) VALUES(?,?,?) ON CONFLICT(profile_id,key) DO UPDATE SET value=excluded.value",[(ACTIVE_PROFILE_ID,key,json.dumps(value) if isinstance(value,(dict,list,tuple)) else str(value)) for key,value in data.items()])
            if "username" in data:db.execute("UPDATE profiles SET name=? WHERE id=?",(str(data["username"])[:40],ACTIVE_PROFILE_ID))
    except sqlite3.Error as exc: print("Blendy: couldn't save profile settings:", exc)

def _get(key, default):
    return _read().get(key, default)

def _preview_settings(self, context):
    """Apply live F1 appearance edits without persisting them prematurely."""
    data=_read()
    data.update({"blender_accent_rgb":list(self.accent),"blender_ui_scale":self.ui_scale,
        "blender_theme_choice":self.theme_choice,"blender_show_status":self.show_status,
        "blender_show_tooltips":self.show_tooltips})
    _apply_appearance(data)

def _preview_festive(self, context):
    """Preview the selected seasonal colors in Blender before saving them."""
    preset=_all_festive_presets().get(str(self.festive_choice))
    if not preset:return
    try:
        accent=[int(preset["accent"][i:i+2],16)/255 for i in (1,3,5)]
        base=preset["base"]
        if len(preset["accent"])!=7 or len(base)!=7 or not base.startswith("#"):return
    except (ValueError,TypeError,KeyError,IndexError):
        return
    data=_read(); data.update({"blender_accent_rgb":accent,"blender_festive_base":base})
    _apply_appearance(data)

def _preview_custom_festive(self, context):
    data=_read(); data.update({"blender_accent_rgb":list(self.festive_accent),
        "blender_festive_base":_rgb_hex(self.festive_base)})
    _apply_appearance(data)

class BLENDY_OT_settings(bpy.types.Operator):
    bl_idname = "blendy.settings"
    bl_label = "Blendy Settings"
    bl_description = "Settings for the active Blendy profile"
    bl_options = {'REGISTER'}

    tab: bpy.props.EnumProperty(items=[(x, x.title(), "") for x in
        ("overview", "appearance", "profiles", "customization", "festive", "motion_capture", "assistant", "addons", "preferences", "about")],
        name="Section", default="appearance")
    accent: bpy.props.FloatVectorProperty(name="Accent color", subtype='COLOR', size=3,
        min=0, max=1, default=tuple(_get("blender_accent_rgb", [0.54, 0.36, 1.0])), update=_preview_settings)
    accent_hex: bpy.props.StringProperty(name="HEX", default=_hex_from_color(_get("blender_accent_rgb",[0.54,0.36,1.0])), update=_update_from_hex)
    ui_scale: bpy.props.FloatProperty(name="Interface scale", min=0.7, max=1.5,
        default=float(_get("blender_ui_scale", 1.0)), update=_preview_settings)
    profile_name: bpy.props.StringProperty(name="Profile name", default=PROFILE_NAME)
    profile_bio: bpy.props.StringProperty(name="Bio", default=str(_get("blender_profile_bio", "")))
    theme_choice: bpy.props.EnumProperty(name="Theme", items=[('DARK','Dark',''),('LIGHT','Light','')],
        default=str(_get("blender_theme_choice", "DARK")), update=_preview_settings)
    show_status: bpy.props.BoolProperty(name="Show status bar", default=bool(_get("blender_show_status", True)))
    show_tooltips: bpy.props.BoolProperty(name="Show tooltips", default=bool(_get("blender_show_tooltips", True)))
    search: bpy.props.StringProperty(name="Search", description="Filter settings sections")
    # Blender requires an integer default for EnumProperty items supplied by a callback.
    # invoke() assigns the active profile's string identifier after registration.
    profile_selection: bpy.props.EnumProperty(name="Active profile", items=_profile_items)
    palette_name: bpy.props.StringProperty(name="New palette name", default="My palette")
    palette_selection: bpy.props.EnumProperty(name="Saved palette", items=_palette_items)
    festive_choice: bpy.props.EnumProperty(name="Seasonal preset", items=_festive_items, update=_preview_festive)
    festive_name: bpy.props.StringProperty(name="Your preset name", default="My festive theme")
    festive_accent: bpy.props.FloatVectorProperty(name="Festive accent", subtype='COLOR', size=3, min=0, max=1, default=(0.9,0.35,0.18), update=_preview_custom_festive)
    festive_base: bpy.props.FloatVectorProperty(name="Festive panel color", subtype='COLOR', size=3, min=0, max=1, default=(0.15,0.12,0.12), update=_preview_custom_festive)
    allow_scene_read: bpy.props.BoolProperty(name="Read scene data",default=_permission("scene_read"))
    allow_object_write: bpy.props.BoolProperty(name="Create and transform objects",default=_permission("object_write"))
    allow_material_write: bpy.props.BoolProperty(name="Create and assign materials",default=_permission("material_write"))
    allow_lighting_write: bpy.props.BoolProperty(name="Create lights",default=_permission("lighting_write"))
    allow_camera_write: bpy.props.BoolProperty(name="Create cameras",default=_permission("camera_write"))
    allow_animation_write: bpy.props.BoolProperty(name="Add animation keyframes",default=_permission("animation_write"))

    def invoke(self, context, event):
        self.tab = 'appearance'
        self.profile_selection=ACTIVE_PROFILE_ID
        self.festive_choice=_read().get("blender_festive_selected","thanksgiving")
        selected=_all_festive_presets().get(self.festive_choice)
        if selected:
            self.festive_name=selected["name"]
            self.festive_accent=tuple(int(selected["accent"][i:i+2],16)/255 for i in (1,3,5))
            self.festive_base=tuple(int(selected["base"][i:i+2],16)/255 for i in (1,3,5))
        return context.window_manager.invoke_props_dialog(self, width=900)

    def draw(self, context):
        layout=self.layout
        root=layout.column(align=False)
        masthead=root.box(); mast_row=masthead.row(align=True); logo=mast_row.row(); logo.scale_y=1.25; logo.label(text="BLENDY  /  SETTINGS",icon='PREFERENCES'); mast_row.separator(factor=1.0); mast_row.label(text=PROFILE_NAME,icon='USER')
        search_row=root.row(align=True); search_row.prop(self,"search",text="",icon='VIEWZOOM')
        status=root.box(); status_row=status.row(align=True); status_row.label(text="BLENDY-LAUNCHED SESSION",icon='LINKED'); status_row.separator(factor=1.0); status_row.label(text="MCP ready" if _RPC_PORT else "MCP off",icon='PLUGIN' if _RPC_PORT else 'UNLINKED')
        split=root.split(factor=.27); nav_col=split.column(align=False); content=split.column(align=False)
        nav_box=nav_col.box(); nav_box.label(text="NAVIGATION",icon='HOME'); nav=nav_box.column(align=True)
        sections=(("overview","Overview"),("appearance","Appearance"),("profiles","Profiles"),("customization","Customization"),("festive","Festive"),("motion_capture","Motion Capture"),("assistant","Assistant"),("addons","Add-ons"),("preferences","Preferences"),("about","About Blendy"))
        for ident,label in sections:
            item=nav.row(align=True); item.scale_y=1.12; item.prop_enum(self,"tab",ident,text=label)
        title={"overview":"Overview","appearance":"Appearance","profiles":"Profiles","customization":"Customization","festive":"Festive","motion_capture":"Motion Capture","assistant":"Blendy Assistant","addons":"Add-ons","preferences":"Preferences","about":"About Blendy"}[self.tab]
        description={"overview":"Session controls and profile overview","appearance":"Theme and interface appearance","profiles":"Choose the Blendy profile used in this session","customization":"Colors and saved palettes","festive":"Seasonal looks for your Blender workspace","motion_capture":"Animate a humanoid rig from a local RGB reference video","assistant":"AI scene creation and animation","addons":"Controlled scene tools available to connected MCP clients","preferences":"Blender session preferences","about":"Blendy desktop and Blender integration"}[self.tab]
        heading=content.box(); heading_row=heading.row(align=True); heading_row.scale_y=1.2; heading_row.label(text=title,icon='SETTINGS'); heading.label(text=description)
        body=content.column(align=False); body.use_property_split=True; body.use_property_decorate=False
        term=self.search.strip().lower()
        def show(label):return not term or term in label.lower() or term in self.tab
        if self.tab=="overview":
            overview=body.box(); overview.label(text="This session",icon='INFO')
            overview.label(text="Blender settings apply only to this Blendy-launched process.")
            overview.label(text="Your original Blender preferences are isolated from this profile.")
            broker=body.box(); broker.label(text="MCP connection",icon='PLUGIN'); broker.label(text="Connected to the local Blendy broker" if _RPC_PORT else "Disabled for this session",icon='LINKED' if _RPC_PORT else 'UNLINKED')
        elif self.tab=="appearance":
            if show("Theme dark light"):
                panel=body.box(); panel.label(text="Theme",icon='WORLD'); row=panel.row(align=True); row.prop(self,"theme_choice",expand=True)
            if show("Accent color color picker brightness"):
                panel=body.box(); panel.label(text="Accent color",icon='COLOR'); panel.template_color_picker(self,"accent",value_slider=True); panel.prop(self,"accent",text="RGB")
            if show("Interface scale"):
                panel=body.box(); panel.label(text="Interface",icon='PREFERENCES'); panel.prop(self,"ui_scale")
        elif self.tab=="profiles":
            panel=body.box(); panel.label(text="Active profile",icon='USER'); panel.prop(self,"profile_selection",text="Profile"); panel.separator(); panel.prop(self,"profile_name"); panel.prop(self,"profile_bio")
            panel.label(text="Profile changes are saved when you press OK.",icon='INFO')
        elif self.tab=="customization":
            panel=body.box(); panel.label(text="Color studio",icon='COLOR'); panel.template_color_picker(self,"accent",value_slider=True); panel.prop(self,"accent_hex",text="HEX"); panel.prop(self,"accent",text="RGB")
            save_panel=body.box(); save_panel.label(text="Save a palette",icon='ADD'); save_panel.prop(self,"palette_name")
            save_op=save_panel.operator("blendy.save_palette",text="Save current palette",icon='ADD'); save_op.palette_name=self.palette_name; save_op.color=list(self.accent)
            names=_palette_names()
            if names:
                palette=body.box(); palette.label(text="Saved palettes",icon='FILE_FOLDER'); palette.prop(self,"palette_selection"); apply_op=palette.operator("blendy.apply_palette",text="Apply selected palette",icon='CHECKMARK'); apply_op.palette_name=self.palette_selection
            else:body.label(text="No palettes saved for this profile yet.",icon='INFO')
            body.label(text="Manage launcher backgrounds and profile images in the Blendy desktop app.",icon='IMAGE_DATA')
        elif self.tab=="festive":
            panel=body.box(); panel.label(text="Seasonal themes",icon='COLOR'); panel.label(text="Choose a preset or create one for this Blendy profile.")
            panel.prop(self,"festive_choice",text="Preset")
            apply_op=panel.operator("blendy.apply_festive",text="Apply festive preset",icon='CHECKMARK'); apply_op.preset_id=self.festive_choice
            custom=body.box(); custom.label(text="Create a custom preset",icon='ADD'); custom.prop(self,"festive_name"); custom.prop(self,"festive_accent",text="Accent"); custom.prop(self,"festive_base",text="Panel")
            save_op=custom.operator("blendy.save_festive",text="Save custom preset",icon='FILE_TICK'); save_op.preset_name=self.festive_name; save_op.accent=list(self.festive_accent); save_op.base=list(self.festive_base)
            body.label(text="Presets change supported Blender interface colors for this session only.",icon='INFO')
        elif self.tab=="motion_capture":
            panel=body.box(); panel.label(text="RGB video to Blender action",icon='ARMATURE_DATA')
            panel.label(text="Choose a humanoid armature, then select a video.")
            panel.prop(context.scene,"blendy_mocap_armature",text="Armature")
            panel.label(text="Video processing runs locally; MediaPipe may send usage metrics.")
            panel.operator("blendy.motion_capture",text="Choose video and capture motion",icon='FILE_MOVIE')
            panel.label(text=_MOCAP_STATUS,icon='TIME' if _MOCAP_ACTIVE else 'INFO')
            body.label(text="One camera estimates depth. Occluded joints and full 3D movement may be inaccurate.",icon='ERROR')
        elif self.tab=="assistant":
            usage=_assistant_usage(); panel=body.box(); panel.label(text="Blendy Assistant",icon='INFO')
            panel.label(text="Configure your provider, model, and API key in desktop Settings → Assistant.")
            panel.label(text="Open the 3D Viewport sidebar with N → Blendy after launching Blender through Blendy.")
            counts=body.row(align=True)
            for label,value in (("MESSAGES",f"{usage['messages']}/{blendy_ai.MESSAGE_LIMIT}"),("MODELS + ANIMATIONS",f"{usage['builds']}/{blendy_ai.BUILD_LIMIT}"),("SCENES",f"{usage['scenes']}/{blendy_ai.SCENE_LIMIT}")):
                box=counts.box(); box.label(text=label); box.label(text=value)
            body.label(text="Review each validated, data-only plan before applying it to your scene.",icon='CHECKMARK')
        elif self.tab=="addons":
            panel=body.box(); panel.label(text="Blendy MCP",icon='PLUGIN'); panel.label(text="Running for this Blender session" if _RPC_PORT else "Disabled for this session",icon='LINKED' if _RPC_PORT else 'UNLINKED')
            panel.label(text="Permissions are profile-specific. Every scene edit still asks for your approval.")
            permissions=body.box(); permissions.label(text="Tool permissions",icon='PREFERENCES'); columns=permissions.split(factor=.5)
            left=columns.column(align=True); right=columns.column(align=True)
            permission_names=("allow_scene_read","allow_object_write","allow_material_write","allow_lighting_write","allow_camera_write","allow_animation_write")
            missing=[]
            for index,prop in enumerate(permission_names):
                target=left if index<3 else right
                if prop in _SETTINGS_PROPERTY_NAMES:target.prop(self,prop)
                else:missing.append(prop)
            if missing:body.label(text="Restart Blender through Blendy to refresh permission controls.",icon='ERROR')
        elif self.tab=="preferences":
            panel=body.box(); panel.label(text="Interface preferences",icon='PREFERENCES'); panel.prop(self,"show_status"); panel.prop(self,"show_tooltips"); panel.label(text="These options affect this Blendy-launched session only.",icon='INFO')
        else:
            panel=body.box(); panel.label(text="Blendy",icon='PREFERENCES'); panel.label(text="A Blender launcher with profile-scoped settings and controlled local MCP tools.")
            panel.label(text="F1 is active only in Blendy-launched sessions. Blender's F4 behavior is unchanged.")

    def execute(self, context):
        global ACTIVE_PROFILE_ID, PROFILE_NAME
        if self.tab == "festive":
            preset=_all_festive_presets().get(self.festive_choice)
            if not preset:
                self.report({'WARNING'},"Choose an available festive preset")
                return {'CANCELLED'}
            try:
                accent=[int(preset["accent"][i:i+2],16)/255 for i in (1,3,5)]
                base=preset["base"]
                if len(preset["accent"])!=7 or len(base)!=7 or not base.startswith("#"):raise ValueError()
            except (ValueError,TypeError,KeyError,IndexError):
                self.report({'WARNING'},"This festive preset has invalid colors")
                return {'CANCELLED'}
            data=_read()
            data.update({"blender_accent_rgb":accent,"blender_festive_base":base,"blender_festive_selected":self.festive_choice})
            _write(data); _apply_appearance(data)
            self.report({'INFO'},"Applied "+str(preset["name"])+" to this Blendy profile")
            return {'FINISHED'}
        if self.profile_selection!=ACTIVE_PROFILE_ID:
            ACTIVE_PROFILE_ID=self.profile_selection
            try:
                with sqlite3.connect(DB_PATH) as db:
                    row=db.execute("SELECT name FROM profiles WHERE id=?",(ACTIVE_PROFILE_ID,)).fetchone()
                    if row:PROFILE_NAME=row[0]; db.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES('active_profile',?)",(ACTIVE_PROFILE_ID,))
            except sqlite3.Error:pass
            self.report({'INFO'},"Active Blendy profile switched"); _apply_appearance(_read()); return {'FINISHED'}
        data = _read()
        data.update({"blender_accent_rgb": list(self.accent), "blender_ui_scale": self.ui_scale,
            "blender_profile_name": self.profile_name, "blender_profile_bio": self.profile_bio,
            "blender_theme_choice": self.theme_choice, "blender_show_status": self.show_status,
            "blender_show_tooltips": self.show_tooltips})
        previous=data.get("mcp_permissions",{})
        data["mcp_permissions"]={"scene_read":bool(getattr(self,"allow_scene_read",previous.get("scene_read",True))),
            "object_write":bool(getattr(self,"allow_object_write",previous.get("object_write",False))),
            "material_write":bool(getattr(self,"allow_material_write",previous.get("material_write",False))),
            "lighting_write":bool(getattr(self,"allow_lighting_write",previous.get("lighting_write",False))),
            "camera_write":bool(getattr(self,"allow_camera_write",previous.get("camera_write",False))),
            "animation_write":bool(getattr(self,"allow_animation_write",previous.get("animation_write",False)))}
        _write(data)
        _apply_appearance(data)
        PROFILE_NAME=self.profile_name
        self.report({'INFO'}, "Blendy settings applied and saved to this profile")
        return {'FINISHED'}

    def cancel(self,context):
        _apply_appearance(_read())

class BLENDY_OT_toggle_addon(bpy.types.Operator):
    bl_idname = "blendy.toggle_addon"
    bl_label = "Disable add-on"
    module: bpy.props.StringProperty()
    def execute(self, context):
        try:
            bpy.ops.preferences.addon_disable(module=self.module)
            self.report({'INFO'}, "Disabled " + self.module)
        except Exception as exc:
            self.report({'WARNING'}, str(exc))
        return {'FINISHED'}

class BLENDY_OT_save_palette(bpy.types.Operator):
    bl_idname="blendy.save_palette"; bl_label="Save Blendy palette"
    palette_name:bpy.props.StringProperty()
    color:bpy.props.FloatVectorProperty(size=3,subtype='COLOR',min=0,max=1)
    def execute(self,context):
        name=self.palette_name.strip()[:40]
        if not name:return {'CANCELLED'}
        with sqlite3.connect(DB_PATH) as db:
            db.execute("INSERT OR REPLACE INTO profile_palettes(profile_id,name,colors) VALUES(?,?,?)",(ACTIVE_PROFILE_ID,name,json.dumps(list(self.color))))
        self.report({'INFO'},"Palette saved to active Blendy profile"); return {'FINISHED'}

class BLENDY_OT_apply_palette(bpy.types.Operator):
    bl_idname="blendy.apply_palette"; bl_label="Apply saved Blendy palette"
    palette_name:bpy.props.StringProperty()
    def execute(self,context):
        with sqlite3.connect(DB_PATH) as db:row=db.execute("SELECT colors FROM profile_palettes WHERE profile_id=? AND name=?",(ACTIVE_PROFILE_ID,self.palette_name)).fetchone()
        if not row:self.report({'WARNING'},"Palette no longer exists"); return {'CANCELLED'}
        color=json.loads(row[0]); data=_read(); data["blender_accent_rgb"]=color; _write(data); _apply_appearance(data)
        self.report({'INFO'},"Palette applied to this Blender session"); return {'FINISHED'}

def _rgb_hex(color):
    return "#"+"".join(f"{int(max(0,min(1,float(component)))*255+0.5):02X}" for component in color[:3])

class BLENDY_OT_apply_festive(bpy.types.Operator):
    bl_idname="blendy.apply_festive"; bl_label="Apply Blendy festive preset"
    preset_id:bpy.props.StringProperty()
    def execute(self,context):
        preset=_all_festive_presets().get(self.preset_id)
        if not preset:self.report({'WARNING'},"That festive preset is no longer available"); return {'CANCELLED'}
        try:
            color=preset["accent"]; base=preset["base"]
            if len(color)!=7 or len(base)!=7:raise ValueError()
            accent=[int(color[i:i+2],16)/255 for i in (1,3,5)]
        except (ValueError,TypeError,IndexError):self.report({'WARNING'},"This festive preset has invalid colors"); return {'CANCELLED'}
        data=_read(); data.update({"blender_accent_rgb":accent,"blender_festive_base":base,"blender_festive_selected":self.preset_id})
        _write(data); _apply_appearance(data)
        self.report({'INFO'},"Applied "+str(preset["name"])+" to this Blendy session"); return {'FINISHED'}

class BLENDY_OT_save_festive(bpy.types.Operator):
    bl_idname="blendy.save_festive"; bl_label="Save custom Blendy festive preset"
    preset_name:bpy.props.StringProperty(name="Preset name")
    accent:bpy.props.FloatVectorProperty(size=3,subtype='COLOR',min=0,max=1)
    base:bpy.props.FloatVectorProperty(size=3,subtype='COLOR',min=0,max=1)
    def execute(self,context):
        name=self.preset_name.strip()[:40]
        if not name:self.report({'WARNING'},"Enter a name for your preset"); return {'CANCELLED'}
        data=_read(); custom=data.get("blender_festive_presets",{})
        if not isinstance(custom,dict):custom={}
        key=next((key for key,item in custom.items() if isinstance(item,dict) and str(item.get("name","")).casefold()==name.casefold()),"custom_"+secrets.token_hex(4))
        custom[key]={"name":name,"accent":_rgb_hex(self.accent),"base":_rgb_hex(self.base)}
        data["blender_festive_presets"]=custom; data["blender_accent_rgb"]=list(self.accent); data["blender_festive_base"]=_rgb_hex(self.base); data["blender_festive_selected"]=key
        _write(data); _apply_appearance(data)
        self.report({'INFO'},"Saved and applied "+name+" to this Blendy profile"); return {'FINISHED'}

def _mocap_armature_poll(self, obj):
    return obj is not None and getattr(obj, "type", None) == 'ARMATURE'

_MOCAP_PENDING_ARMATURE_NAME = ""

def _mocap_resolve_armature(context):
    # Keep the selected object on Scene, not on the file-browser operator. Some
    # Blender 5.x builds omit custom pointer fields from the file selector op.
    global _MOCAP_PENDING_ARMATURE_NAME
    candidates=[]
    if _MOCAP_PENDING_ARMATURE_NAME:
        candidates.append(bpy.data.objects.get(_MOCAP_PENDING_ARMATURE_NAME))
    scene=getattr(context,"scene",None)
    if scene is not None:
        candidates.append(getattr(scene,"blendy_mocap_armature",None))
    candidates.append(getattr(context,"object",None))
    for candidate in candidates:
        if candidate is not None and getattr(candidate,"type",None)=="ARMATURE":
            return candidate
    return None

def _mocap_unregister_properties():
    scene_type=bpy.types.Scene
    if hasattr(scene_type,"blendy_mocap_armature"):
        delattr(scene_type,"blendy_mocap_armature")

def _mocap_normalize_bone_name(value):
    name=str(value).split(":")[-1].lower()
    for prefix in ("mixamorig", "def", "org", "mch"):
        if name.startswith(prefix):name=name[len(prefix):]
    return "".join(character for character in name if character.isalnum())

_MOCAP_BONE_TRACKS = (
    ("neck", {"neck", "neck01"}, (11, 12), (0,)),
    ("spine", {"spine", "spine1", "spine01", "chest", "torso"}, (23, 24), (11, 12)),
    ("upper_arm.L", {"upperarml", "leftarm", "arml"}, (11,), (13,)),
    ("lower_arm.L", {"lowerarml", "forearml", "leftforearm"}, (13,), (15,)),
    ("hand.L", {"handl", "lefthand"}, (15,), (19,)),
    ("upper_arm.R", {"upperarmr", "rightarm", "armr"}, (12,), (14,)),
    ("lower_arm.R", {"lowerarmr", "forearmr", "rightforearm"}, (14,), (16,)),
    ("hand.R", {"handr", "righthand"}, (16,), (20,)),
    ("thigh.L", {"thighl", "leftupleg", "uplegl", "legl"}, (23,), (25,)),
    ("shin.L", {"shinl", "calfl", "leftleg", "lowerlegl"}, (25,), (27,)),
    ("foot.L", {"footl", "leftfoot"}, (27,), (31,)),
    ("thigh.R", {"thighr", "rightupleg", "uplegr", "legr"}, (24,), (26,)),
    ("shin.R", {"shinr", "calfr", "rightleg", "lowerlegr"}, (26,), (28,)),
    ("foot.R", {"footr", "rightfoot"}, (28,), (32,)),
)

def _mocap_progress_redraw():
    for window in bpy.context.window_manager.windows:
        screen=getattr(window,"screen",None)
        if screen:
            for area in screen.areas:
                if area.type in {'VIEW_3D','PROPERTIES'}:area.tag_redraw()

def _mocap_average(points, indexes, world=True):
    vectors=[]
    key="world" if world else "image"
    for index in indexes:
        try:
            row=points[key][index]
            if row[3]>=0.2:
                vectors.append(mathutils.Vector((row[0],-row[2],row[1]) if world else (row[0],0.0,-row[1])))
        except (KeyError,IndexError,TypeError):pass
    if not vectors:return None
    return sum(vectors,mathutils.Vector((0.0,0.0,0.0)))/len(vectors)

def _mocap_smoothed_samples(samples, radius):
    if radius<=0:return samples
    result=[]
    for index,sample in enumerate(samples):
        pose=sample.get("pose")
        if not pose:
            result.append(sample); continue
        blended={"image":[],"world":[]}
        start=max(0,index-radius); end=min(len(samples),index+radius+1)
        for space in ("image","world"):
            for landmark_index,row in enumerate(pose[space]):
                values=[]; confidence=[]
                for neighbor in samples[start:end]:
                    try:
                        other=neighbor["pose"][space][landmark_index]
                        if other[3]>=0.2:values.append(other[:3]); confidence.append(other[3])
                    except (TypeError,KeyError,IndexError):pass
                if values:
                    blended[space].append([sum(v[axis] for v in values)/len(values) for axis in range(3)]+[sum(confidence)/len(confidence)])
                else:blended[space].append(row)
        result.append({"time":sample["time"],"pose":blended})
    return result

def _mocap_depth(bone):
    depth=0; parent=bone.parent
    while parent is not None and depth<100:
        depth+=1; parent=parent.parent
    return depth

def _mocap_apply_result(payload, active):
    samples=payload.get("samples")
    armature=bpy.data.objects.get(active["armature"])
    if not isinstance(samples,list) or armature is None or armature.type!='ARMATURE':
        raise ValueError("The selected armature or tracked pose data is no longer available.")
    samples=_mocap_smoothed_samples(samples,int(active["smoothing"]))
    bone_tracks={}
    for pose_bone in armature.pose.bones:
        normalized=_mocap_normalize_bone_name(pose_bone.name)
        for _label,aliases,start_indexes,end_indexes in _MOCAP_BONE_TRACKS:
            if normalized in aliases:
                bone_tracks.setdefault(pose_bone.name,(start_indexes,end_indexes)); break
    if len(bone_tracks)<3:
        raise ValueError("Blendy found fewer than three supported humanoid bones. Use a Mixamo or Rigify-style armature with named arms and legs.")
    bones=sorted(armature.data.bones,key=_mocap_depth)
    pose_bones=armature.pose.bones
    tracks={name:next((track for track in _MOCAP_BONE_TRACKS if _mocap_normalize_bone_name(name) in track[1]),None) for name in bone_tracks}
    rest_rotation={bone.name:bone.matrix_local.to_quaternion() for bone in bones}
    rest_local={}
    for bone in bones:
        rest_local[bone.name]=rest_rotation[bone.parent.name].inverted() @ rest_rotation[bone.name] if bone.parent else rest_rotation[bone.name].copy()
    root_name=next((pose_bone.name for pose_bone in pose_bones if _mocap_normalize_bone_name(pose_bone.name) in {"hips","hip","pelvis","root"}),None)
    first_hip=None
    if active["root_motion"]:
        for sample in samples:
            if sample.get("pose"):
                first_hip=_mocap_average(sample["pose"],(23,24),world=False)
                if first_hip is not None:break
        if root_name is None:raise ValueError("Root motion is enabled, but the armature has no Hips, Pelvis, or Root bone.")
        if first_hip is None:raise ValueError("No hip landmarks were detected for root motion.")
    scene=bpy.context.scene
    fps=float(scene.render.fps)/max(0.001,float(scene.render.fps_base))
    start_frame=int(active["start_frame"])
    action_name="Blendy Mocap - "+str(payload.get("source_name","Video"))[:48]
    action=bpy.data.actions.new(action_name)
    animation_data=armature.animation_data_create()
    previous_action=animation_data.action
    animation_data.action=action
    for pose_bone in pose_bones:
        pose_bone.location=(0.0,0.0,0.0); pose_bone.rotation_mode='QUATERNION'
        pose_bone.rotation_quaternion=(1.0,0.0,0.0,0.0); pose_bone.scale=(1.0,1.0,1.0)
    previous_frame=scene.frame_current
    applied=0
    try:
        for sample in samples:
            pose=sample.get("pose")
            if not pose:continue
            frame=start_frame+round(float(sample.get("time",0.0))*fps)
            if frame<0 or frame>1_000_000:raise ValueError("The generated animation exceeds Blender's supported frame range.")
            pose_global={}
            target_directions={}
            for bone_name,(start_indexes,end_indexes) in bone_tracks.items():
                track=tracks[bone_name]
                if not track:continue
                a=_mocap_average(pose,start_indexes,world=True); b=_mocap_average(pose,end_indexes,world=True)
                if a is not None and b is not None and (b-a).length>1e-4:target_directions[bone_name]=(b-a).normalized()
            for bone in bones:
                parent_pose=pose_global.get(bone.parent.name,mathutils.Quaternion()) if bone.parent else mathutils.Quaternion()
                base=rest_rotation[bone.name]
                target=target_directions.get(bone.name)
                if target is not None and bone.name in bone_tracks:
                    rest_direction=bone.vector.copy()
                    if rest_direction.length>1e-5:
                        desired=(rest_direction.normalized().rotation_difference(target) @ base).normalized()
                        local=(rest_local[bone.name].inverted() @ parent_pose.inverted() @ desired).normalized()
                        pose_bone=pose_bones[bone.name]; pose_bone.rotation_mode='QUATERNION'; pose_bone.rotation_quaternion=local
                        pose_bone.keyframe_insert(data_path="rotation_quaternion",frame=frame,group=bone.name)
                        pose_global[bone.name]=(parent_pose @ rest_local[bone.name] @ local).normalized()
                        applied+=1
                        continue
                if bone.name in bone_tracks:
                    pose_bone=pose_bones[bone.name]; pose_bone.rotation_mode='QUATERNION'
                    pose_bone.rotation_quaternion=(1.0,0.0,0.0,0.0)
                    pose_bone.keyframe_insert(data_path="rotation_quaternion",frame=frame,group=bone.name)
                pose_global[bone.name]=(parent_pose @ rest_local[bone.name]).normalized()
            if active["root_motion"] and root_name:
                hip=_mocap_average(pose,(23,24),world=False)
                if hip is not None:
                    offset=mathutils.Vector(((hip.x-first_hip.x)*float(active["root_scale"]),0.0,(hip.z-first_hip.z)*float(active["root_scale"])))
                    root=pose_bones[root_name]; root.location=offset; root.keyframe_insert(data_path="location",frame=frame,group=root_name)
        if applied<3:raise ValueError("Not enough visible armature movement was detected to create an animation.")
        scene.frame_set(start_frame)
        bpy.context.view_layer.update()
        return action,applied,len(samples)
    except Exception:
        animation_data.action=previous_action
        bpy.data.actions.remove(action)
        scene.frame_set(previous_frame)
        raise

def _mocap_poll():
    global _MOCAP_ACTIVE,_MOCAP_STATUS
    active=_MOCAP_ACTIVE
    if not active:return None
    try:
        if active["status_path"].is_file():
            with active["status_path"].open("r",encoding="utf-8") as stream:status=json.load(stream)
            if status.get("state")=="working":_MOCAP_STATUS=f"{status.get('message','Tracking video…')} {int(status.get('percent',0))}%"
        code=active["process"].poll()
        if code is None:
            _mocap_progress_redraw(); return 0.6
        if code!=0:
            try:status=json.loads(active["status_path"].read_text(encoding="utf-8")); message=status.get("message","Motion capture worker failed.")
            except Exception:message="Motion capture worker failed. See the log at "+str(active["log_path"])
            raise RuntimeError(message)
        payload=json.loads(active["output_path"].read_text(encoding="utf-8"))
        action,keys,frames=_mocap_apply_result(payload,active)
        _MOCAP_STATUS=f"Created new action '{action.name}' ({frames} sampled frames, {keys} bone keys)."
    except Exception as exc:
        _MOCAP_STATUS="Motion capture failed: "+str(exc)[:350]
        print("Blendy Motion Capture:",traceback.format_exc())
    finally:
        if active["process"].poll() is not None:
            _MOCAP_ACTIVE=None; _mocap_progress_redraw(); return None
    _mocap_progress_redraw()
    return 0.6

class BLENDY_OT_motion_capture(bpy.types.Operator):
    bl_idname="blendy.motion_capture"; bl_label="Capture motion from video"; bl_description="Estimate a humanoid pose from a local video and create a new Blender action"
    bl_options={'REGISTER'}
    filepath:bpy.props.StringProperty(name="Reference video",subtype='FILE_PATH')
    filter_glob:bpy.props.StringProperty(default="*.mp4;*.mov;*.avi;*.mkv;*.webm;*.m4v",options={'HIDDEN'})
    sample_fps:bpy.props.IntProperty(name="Tracking rate",description="Lower rates are faster; frames are interpolated by Blender",default=12,min=4,max=30)
    max_seconds:bpy.props.IntProperty(name="Maximum video duration",default=120,min=1,max=180,subtype='TIME')
    start_frame:bpy.props.IntProperty(name="Start frame",default=1,min=0,max=1_000_000)
    smoothing:bpy.props.IntProperty(name="Smoothing",description="Average this many neighboring samples to reduce tracking jitter",default=2,min=0,max=5)
    root_motion:bpy.props.BoolProperty(name="Apply 2D root movement",description="Animate the Hips/Pelvis/Root bone from the person's movement across the image",default=False)
    root_scale:bpy.props.FloatProperty(name="Root movement multiplier",default=3.0,min=0.1,max=20.0)
    def invoke(self,context,event):
        global _MOCAP_PENDING_ARMATURE_NAME
        _MOCAP_PENDING_ARMATURE_NAME=""
        armature=_mocap_resolve_armature(context)
        _MOCAP_PENDING_ARMATURE_NAME=armature.name if armature else ""
        context.window_manager.fileselect_add(self); return {'RUNNING_MODAL'}
    def execute(self,context):
        global _MOCAP_ACTIVE,_MOCAP_STATUS,_MOCAP_PENDING_ARMATURE_NAME
        if _MOCAP_ACTIVE:self.report({'WARNING'},"A motion capture job is already running"); return {'CANCELLED'}
        armature=_mocap_resolve_armature(context)
        if armature is None:
            _MOCAP_PENDING_ARMATURE_NAME=""
            self.report({'WARNING'},"Choose a character armature in the Blendy panel or make it active"); return {'CANCELLED'}
        _MOCAP_PENDING_ARMATURE_NAME=""
        video=os.path.abspath(bpy.path.abspath(self.filepath.strip())) if self.filepath else ""
        if not video or not os.path.isfile(video):self.report({'WARNING'},"Choose an existing video file"); return {'CANCELLED'}
        if os.path.splitext(video)[1].lower() not in {".mp4",".mov",".avi",".mkv",".webm",".m4v"}:self.report({'WARNING'},"Choose MP4, MOV, AVI, MKV, WebM, or M4V video"); return {'CANCELLED'}
        launcher=os.environ.get("BLENDY_LAUNCHER_PATH",""); source=os.environ.get("BLENDY_LAUNCHER_SOURCE","")
        if not launcher or not os.path.isfile(launcher):self.report({'ERROR'},"Restart Blender from Blendy to use its isolated video tracking worker"); return {'CANCELLED'}
        root=Path(DB_PATH).parent/"profiles"/ACTIVE_PROFILE_ID/"mocap"
        root.mkdir(parents=True,exist_ok=True)
        run_id=secrets.token_hex(8); output_path=root/(run_id+".json"); status_path=root/(run_id+".status.json"); log_path=root/(run_id+".log")
        frozen=os.environ.get("BLENDY_LAUNCHER_FROZEN")=="1"
        command=[launcher]
        if not frozen:
            if not source or not os.path.isfile(source):self.report({'ERROR'},"The Blendy source worker entry point is missing"); return {'CANCELLED'}
            command.append(source)
        command.extend(["--blendy-mocap-worker","--video",video,"--output",str(output_path),"--status",str(status_path),"--sample-fps",str(self.sample_fps),"--max-seconds",str(self.max_seconds)])
        env=os.environ.copy()
        for variable in ("PYTHONHOME","PYTHONPATH","PYTHONEXECUTABLE","PYTHONUSERBASE","PYTHONPLATLIBDIR","QT_PLUGIN_PATH","QT_QPA_PLATFORM_PLUGIN_PATH"):
            env.pop(variable,None)
        try:
            log_stream=log_path.open("ab")
            kwargs={"cwd":str(Path(launcher).parent),"env":env,"stdout":log_stream,"stderr":subprocess.STDOUT,"close_fds":True}
            if os.name=="nt":kwargs["creationflags"]=getattr(subprocess,"CREATE_NO_WINDOW",0)
            process=subprocess.Popen(command,**kwargs)
            log_stream.close()
        except Exception as exc:
            try:log_stream.close()
            except Exception:pass
            self.report({'ERROR'},"Could not start local tracking: "+str(exc)[:160]); return {'CANCELLED'}
        _MOCAP_ACTIVE={"process":process,"output_path":output_path,"status_path":status_path,"log_path":log_path,
            "armature":armature.name,"smoothing":self.smoothing,"start_frame":self.start_frame,
            "root_motion":self.root_motion,"root_scale":self.root_scale}
        _MOCAP_STATUS="Starting local pose tracking…"
        if not bpy.app.timers.is_registered(_mocap_poll):bpy.app.timers.register(_mocap_poll,first_interval=0.6)
        self.report({'INFO'},"Motion capture is tracking locally; Blender remains responsive")
        return {'FINISHED'}

class BLENDY_OT_motion_capture_cancel(bpy.types.Operator):
    bl_idname="blendy.motion_capture_cancel"; bl_label="Cancel motion capture"
    def execute(self,context):
        global _MOCAP_STATUS,_MOCAP_ACTIVE
        if _MOCAP_ACTIVE:
            try:_MOCAP_ACTIVE["process"].terminate()
            except Exception:pass
            _MOCAP_STATUS="Motion capture canceled."
            _MOCAP_ACTIVE=None
            if bpy.app.timers.is_registered(_mocap_poll):
                try:bpy.app.timers.unregister(_mocap_poll)
                except Exception:pass
        return {'FINISHED'}

class BLENDY_PT_motion_capture(bpy.types.Panel):
    bl_label="Blendy Motion Capture"; bl_idname="BLENDY_PT_motion_capture"
    bl_space_type='VIEW_3D'; bl_region_type='UI'; bl_category="Blendy"
    def draw(self,context):
        layout=self.layout
        layout.label(text="Animate a humanoid from RGB video",icon='ARMATURE_DATA')
        layout.prop(context.scene,"blendy_mocap_armature",text="Armature")
        layout.operator("blendy.motion_capture",text="Choose video and capture",icon='FILE_MOVIE')
        layout.label(text=_MOCAP_STATUS,icon='TIME' if _MOCAP_ACTIVE else 'INFO')
        if _MOCAP_ACTIVE:layout.operator("blendy.motion_capture_cancel",text="Cancel tracking",icon='CANCEL')
        note=layout.box(); note.label(text="Video stays on this PC; MediaPipe may send usage metrics.")
        note.label(text="Depth and hidden joints are estimated from one camera.")

def _assistant_scene_context(max_objects=40):
    scene=bpy.context.scene
    objects=[]
    try:max_objects=max(1,min(40,int(max_objects)))
    except (TypeError,ValueError,OverflowError):max_objects=10
    for obj in list(bpy.context.selected_objects)[:max_objects]:
        objects.append({"name":obj.name,"type":obj.type,"location":[round(float(v),3) for v in obj.location],"rotation":[round(float(v),3) for v in obj.rotation_euler],"scale":[round(float(v),3) for v in obj.scale]})
    return json.dumps({"scene":scene.name,"frame":int(scene.frame_current),"selected_objects":objects},ensure_ascii=False)

def _assistant_usage():
    return blendy_ai.usage_for_today(_read().get("blendy_ai_usage",{}))

def _assistant_poll():
    global _AI_RUNNING,_AI_STATUS
    try: kind,payload=_AI_RESULT_QUEUE.get_nowait()
    except queue.Empty:
        if _AI_RUNNING:return 0.35
        return None
    wm=bpy.context.window_manager
    if kind=="error":
        _AI_STATUS=str(payload)[:500]
        if hasattr(wm,"blendy_ai_result"):wm.blendy_ai_result=""
    else:
        result=payload.get("result",{})
        task=payload.get("task",getattr(wm,"blendy_ai_task","scene"))
        wm.blendy_ai_result=result.get("reply","")
        wm.blendy_ai_polished=result.get("polished_prompt","")
        wm.blendy_ai_plan_json=json.dumps(result.get("plan"),ensure_ascii=False) if result.get("plan") is not None else ""
        data=_read(); data["blendy_ai_usage"]=blendy_ai.record_usage(data.get("blendy_ai_usage",{}),task); _write(data)
        _AI_STATUS="Plan ready. Review the polished prompt and preview, then choose Apply to Blender."
    _AI_RUNNING=False
    for window in bpy.context.window_manager.windows:
        screen=getattr(window,"screen",None)
        if screen:
            for area in screen.areas:
                if area.type=="VIEW_3D":area.tag_redraw()
    return None

class BLENDY_OT_assistant_generate(bpy.types.Operator):
    bl_idname="blendy.assistant_generate"; bl_label="Ask Blendy Assistant"; bl_description="Polish your prompt and generate a validated Blender plan"
    @classmethod
    def poll(cls,context):return not _AI_RUNNING
    def execute(self,context):
        global _AI_RUNNING,_AI_STATUS
        wm=context.window_manager; task=wm.blendy_ai_task; prompt=wm.blendy_ai_prompt.strip()
        data=_read(); usage=_assistant_usage(); limit=blendy_ai.quota_error(usage,task)
        if limit:self.report({'WARNING'},limit); _AI_STATUS=limit; return {'CANCELLED'}
        try:
            response_mode=blendy_ai.normalize_response_mode(getattr(wm,"blendy_ai_response_mode",blendy_ai.DEFAULT_RESPONSE_MODE))
            response_profile=blendy_ai.response_profile(response_mode)
            api_format=blendy_ai.normalize_api_format(str(data.get("ai_api_format",blendy_ai.API_FORMAT_OPENAI)))
            endpoint=str(data.get("ai_api_endpoint",blendy_ai.DEFAULT_ENDPOINT)); model=str(data.get("ai_model",blendy_ai.DEFAULT_MODEL))
            timeout_seconds=blendy_ai.normalize_timeout_seconds(data.get("ai_timeout_seconds",blendy_ai.DEFAULT_TIMEOUT_SECONDS))
            api_key=blendy_ai.reveal_secret(str(data.get("ai_api_key_enc","")))
            image_path=str(getattr(wm,"blendy_ai_reference_image","") or "").strip()
            if image_path:
                try:
                    if os.path.getsize(image_path)>8*1024*1024:raise blendy_ai.AssistantError("Reference images must be 8 MB or smaller.")
                except OSError:raise blendy_ai.AssistantError("The selected reference image could not be found. Choose it again.") from None
            # Validate URL/prompt locally before consuming the request allowance.
            blendy_ai._provider_url(endpoint,api_format,model)
            blendy_ai.validate_api_key(endpoint,api_key,api_format)
            if not prompt:raise blendy_ai.AssistantError("Type a request for Blendy Assistant first.")
            if not api_key:raise blendy_ai.AssistantError("Add your own API key in Blendy Settings → Assistant first.")
        except Exception as exc:
            blendy_ai._LOGGER.exception("Blendy Assistant preflight failed")
            self.report({'WARNING'},str(exc)[:180]); _AI_STATUS=str(exc); return {'CANCELLED'}
        preset=blendy_ai.MASTER_PROMPTS.get(str(wm.blendy_ai_master_preset),"")
        extra=str(wm.blendy_ai_master_prompt).strip()
        master_prompt=(preset+(("\n" if preset else "")+extra if extra else ""))[:4000]
        scene_context=_assistant_scene_context(response_profile["scene_objects"])
        _AI_RUNNING=True; _AI_STATUS=f"Sending a {response_mode} request to the configured API…"; wm.blendy_ai_result=""; wm.blendy_ai_polished=""; wm.blendy_ai_plan_json=""
        def request_worker():
            try:
                result=blendy_ai.request_generation(endpoint,model,api_key,prompt,task,scene_context,master_prompt,api_format,timeout_seconds=timeout_seconds,response_mode=response_mode,image_path=image_path)
                _AI_RESULT_QUEUE.put(("ok",{"result":result,"task":task}))
            except blendy_ai.AssistantError as exc:
                blendy_ai._LOGGER.error("Blendy Assistant request failed: %s",exc)
                _AI_RESULT_QUEUE.put(("error",str(exc)))
            except Exception as exc:
                blendy_ai._LOGGER.exception("Unhandled Blendy Assistant worker failure")
                _AI_RESULT_QUEUE.put(("error",f"Unexpected {type(exc).__name__}. See the Blendy Assistant log for details."))
        threading.Thread(target=request_worker,name="BlendyAssistantAPI",daemon=True).start()
        if not bpy.app.timers.is_registered(_assistant_poll):bpy.app.timers.register(_assistant_poll,first_interval=0.35)
        self.report({'INFO'},"Blendy Assistant is working in the background"); return {'FINISHED'}

class BLENDY_OT_assistant_choose_image(bpy.types.Operator):
    bl_idname="blendy.assistant_choose_image"; bl_label="Choose reference image"; bl_description="Attach a local PNG, JPEG, GIF, or WebP image to the next Assistant request"
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default="*.png;*.jpg;*.jpeg;*.gif;*.webp", options={'HIDDEN'})
    def invoke(self,context,event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}
    def execute(self,context):
        path=os.path.abspath(os.path.expanduser(self.filepath))
        if not os.path.isfile(path):
            self.report({'WARNING'},"Choose an image file that exists.")
            return {'CANCELLED'}
        try:size=os.path.getsize(path)
        except OSError:size=0
        if size<=0 or size>8*1024*1024:
            self.report({'WARNING'},"Reference images must be between 1 byte and 8 MB.")
            return {'CANCELLED'}
        context.window_manager.blendy_ai_reference_image=path
        return {'FINISHED'}

class BLENDY_OT_assistant_clear_image(bpy.types.Operator):
    bl_idname="blendy.assistant_clear_image"; bl_label="Remove reference image"; bl_description="Remove the image from the next Assistant request"
    def execute(self,context):
        context.window_manager.blendy_ai_reference_image=""
        return {'FINISHED'}

class BLENDY_OT_assistant_apply(bpy.types.Operator):
    bl_idname="blendy.assistant_apply"; bl_label="Apply generated plan to Blender"; bl_description="Apply the reviewed plan using supported Blender data and mesh operations"
    @classmethod
    def poll(cls,context):return bool(getattr(context.window_manager,"blendy_ai_plan_json","")) and not _AI_RUNNING
    def invoke(self,context,event):return context.window_manager.invoke_confirm(self,event)
    def execute(self,context):
        wm=context.window_manager
        try:
            plan=json.loads(wm.blendy_ai_plan_json); result=blendy_ai.apply_plan(bpy,plan,wm.blendy_ai_task)
        except Exception as exc:self.report({'ERROR'},str(exc)[:200]); return {'CANCELLED'}
        global _AI_STATUS
        _AI_STATUS=f"Applied {result['created']} new Blender object(s)."; wm.blendy_ai_result=_AI_STATUS
        self.report({'INFO'},_AI_STATUS); return {'FINISHED'}

class BLENDY_PT_assistant(bpy.types.Panel):
    bl_label="Blendy Assistant"; bl_idname="BLENDY_PT_assistant"
    bl_space_type='VIEW_3D'; bl_region_type='UI'; bl_category="Blendy"
    def draw(self,context):
        layout=self.layout; wm=context.window_manager; usage=_assistant_usage()
        layout.label(text="AI-powered Blender creation",icon='PREFERENCES')
        data=_read(); endpoint=str(data.get("ai_api_endpoint",blendy_ai.DEFAULT_ENDPOINT)); model=str(data.get("ai_model",blendy_ai.DEFAULT_MODEL))
        host=urllib.parse.urlsplit(endpoint.strip()).hostname or "check API endpoint"
        layout.label(text=f"Provider: {host} · {model[:36]}",icon='WORLD')
        layout.label(text=f"Messages {usage['messages']}/{blendy_ai.MESSAGE_LIMIT}")
        layout.label(text=f"Models/animations {usage['builds']}/{blendy_ai.BUILD_LIMIT} · Scenes {usage['scenes']}/{blendy_ai.SCENE_LIMIT}")
        layout.prop(wm,"blendy_ai_task",text="Task"); layout.prop(wm,"blendy_ai_response_mode",text="Response speed"); layout.prop(wm,"blendy_ai_prompt",text="")
        image_row=layout.row(align=True); image_row.enabled=not _AI_RUNNING; image_row.operator("blendy.assistant_choose_image",text="Add reference image…",icon='IMAGE_DATA')
        if getattr(wm,"blendy_ai_reference_image",""):
            image_row.operator("blendy.assistant_clear_image",text="Remove",icon='X')
            image_label=layout.row(); image_label.scale_y=0.8; image_label.label(text=os.path.basename(wm.blendy_ai_reference_image)[:64],icon='IMAGE_DATA')
        image_note=layout.row(); image_note.scale_y=0.8; image_note.label(text="Optional PNG/JPEG/GIF/WebP · up to 8 MB · needs a vision-capable model")
        layout.prop(wm,"blendy_ai_master_preset",text="Master prompt")
        layout.prop(wm,"blendy_ai_master_prompt",text="Extra guidance")
        note=layout.column(); note.scale_y=0.8; note.label(text="Your prompt and selected object transforms go to your API.")
        row=layout.row(); row.enabled=not _AI_RUNNING; row.operator("blendy.assistant_generate",text="Generate with Blendy Assistant",icon='PLAY')
        layout.label(text=_AI_STATUS,icon='INFO' if not _AI_RUNNING else 'TIME')
        if getattr(wm,"blendy_ai_polished",""):
            box=layout.box(); box.label(text="Prompt polish",icon='TEXT'); box.label(text=wm.blendy_ai_polished[:180])
        if getattr(wm,"blendy_ai_result",""):
            box=layout.box(); box.label(text="Assistant",icon='INFO'); box.label(text=wm.blendy_ai_result[:180])
        if getattr(wm,"blendy_ai_plan_json",""):
            layout.label(text="Generated plan is data-only and validated; no AI code runs.",icon='CHECKMARK')
            layout.operator("blendy.assistant_apply",text="Apply plan to Blender",icon='IMPORT')

def _assistant_unregister_properties():
    wm=bpy.types.WindowManager
    for name in ("blendy_ai_task","blendy_ai_response_mode","blendy_ai_prompt","blendy_ai_result","blendy_ai_polished","blendy_ai_plan_json","blendy_ai_master_preset","blendy_ai_master_prompt","blendy_ai_reference_image"):
        if hasattr(wm,name):delattr(wm,name)

def _save_ai_response_mode(self, context):
    data=_read(); data["blendy_ai_response_mode"]=blendy_ai.normalize_response_mode(self.blendy_ai_response_mode); _write(data)

_CLASSES = (BLENDY_OT_settings, BLENDY_OT_toggle_addon, BLENDY_OT_save_palette, BLENDY_OT_apply_palette,
    BLENDY_OT_apply_festive, BLENDY_OT_save_festive, BLENDY_OT_assistant_generate,
    BLENDY_OT_assistant_choose_image, BLENDY_OT_assistant_clear_image, BLENDY_OT_assistant_apply, BLENDY_PT_assistant, BLENDY_OT_motion_capture,
    BLENDY_OT_motion_capture_cancel, BLENDY_PT_motion_capture)
_KEYMAPS = []
_ORIGINAL_F1_ITEMS = []

def register():
    global _SETTINGS_PROPERTY_NAMES
    if os.environ.get("BLENDY_LAUNCHED") != "1":
        print("Blendy support is inactive in normal Blender sessions. Launch Blender through Blendy to enable it.")
        return
    _assistant_unregister_properties()
    _mocap_unregister_properties()
    bpy.types.Scene.blendy_mocap_armature=bpy.props.PointerProperty(name="Character armature",type=bpy.types.Object,poll=_mocap_armature_poll)
    wm_type=bpy.types.WindowManager
    wm_type.blendy_ai_task=bpy.props.EnumProperty(name="Task",items=[("ask","Ask","Answer a question"),("model","Model","Create a mesh model from Blender primitives"),("animation","Animation","Create keyframes for scene objects"),("scene","Scene","Create a complete scene")],default="scene")
    try:saved_response_mode=blendy_ai.normalize_response_mode(_read().get("blendy_ai_response_mode",blendy_ai.DEFAULT_RESPONSE_MODE))
    except blendy_ai.AssistantError:saved_response_mode=blendy_ai.DEFAULT_RESPONSE_MODE
    wm_type.blendy_ai_response_mode=bpy.props.EnumProperty(name="Response speed",items=[("fast","Fast","Shorter prompt and response; less scene context"),("balanced","Balanced","Moderate response detail and context"),("detailed","Detailed","More scene context and a larger response budget")],default=saved_response_mode,update=_save_ai_response_mode)
    wm_type.blendy_ai_prompt=bpy.props.StringProperty(name="Request",description="Describe what you want Blender to make",maxlen=6000)
    wm_type.blendy_ai_result=bpy.props.StringProperty(name="Assistant response")
    wm_type.blendy_ai_polished=bpy.props.StringProperty(name="Polished prompt")
    wm_type.blendy_ai_plan_json=bpy.props.StringProperty(name="Generated plan",options={'HIDDEN'})
    wm_type.blendy_ai_reference_image=bpy.props.StringProperty(name="Reference image",subtype='FILE_PATH',options={'HIDDEN'})
    wm_type.blendy_ai_master_preset=bpy.props.EnumProperty(name="Master prompt",items=[("none","None","No preset"),("cinematic","Cinematic scene","Balanced composition and lighting"),("low_poly","Low-poly asset","Readable low-poly model style"),("product","Product render","Product lighting and camera"),("diorama","Stylized diorama","Layered miniature scene")],default="none")
    wm_type.blendy_ai_master_prompt=bpy.props.StringProperty(name="Extra guidance",description="Additional creative direction for this request",maxlen=4000)
    # Blender can execute this file again from its Python console or after a
    # Text Editor reload. Remove an earlier registration by RNA class name so
    # stale operator properties cannot shadow the definitions below.
    for cls in reversed(_CLASSES):
        old_cls=getattr(bpy.types,cls.__name__,None)
        if old_cls is not None:
            try:bpy.utils.unregister_class(old_cls)
            except Exception:pass
    # Blender's default Window keymap binds F1 to Open. Disable only that
    # session-local binding so the Blendy dialog wins, and restore it on exit.
    active = bpy.context.window_manager.keyconfigs.active
    if active:
        window_map = active.keymaps.get('Window')
        if window_map:
            for item in window_map.keymap_items:
                if item.type == 'F1' and item.value == 'PRESS' and item.active:
                    try:
                        _ORIGINAL_F1_ITEMS.append((item, item.active))
                        item.active = False
                    except Exception:
                        pass
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    expected={"allow_scene_read","allow_object_write","allow_material_write","allow_lighting_write","allow_camera_write","allow_animation_write"}
    registered={p.identifier for p in bpy.ops.blendy.settings.get_rna_type().properties}
    _SETTINGS_PROPERTY_NAMES=registered
    if not expected.issubset(registered):
        raise RuntimeError("Blendy MCP permission controls were not registered: "+", ".join(sorted(expected-registered)))
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name='Window', space_type='EMPTY')
        kmi = km.keymap_items.new('blendy.settings', type='F1', value='PRESS')
        _KEYMAPS.append((km, kmi))
    _capture_original()
    # Keep Blendy appearance changes scoped to this Blender process. Profile JSON
    # is the persistent store; Blender's ordinary user preferences are untouched.
    bpy.context.preferences.use_preferences_save = False
    _apply_appearance(_read())
    exit_handlers = getattr(bpy.app.handlers, "exit_pre", None)
    if exit_handlers is not None and _restore_original not in exit_handlers:
        exit_handlers.append(_restore_original)
    print("Blendy session customization loaded: F1 opens Blendy Settings; F4 is untouched.")
    _start_rpc_server()

def unregister():
    if bpy.app.timers.is_registered(_assistant_poll):
        try:bpy.app.timers.unregister(_assistant_poll)
        except Exception:pass
    exit_handlers = getattr(bpy.app.handlers, "exit_pre", None)
    if exit_handlers is not None and _restore_original in exit_handlers:
        exit_handlers.remove(_restore_original)
    _restore_original()
    _stop_rpc_server()
    for km, kmi in _KEYMAPS:
        km.keymap_items.remove(kmi)
    _KEYMAPS.clear()
    for item, was_active in _ORIGINAL_F1_ITEMS:
        try:item.active = was_active
        except Exception:pass
    _ORIGINAL_F1_ITEMS.clear()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    _assistant_unregister_properties()
    _mocap_unregister_properties()

if os.environ.get("BLENDY_LAUNCHED") == "1":
    try:
        register()
    except Exception as exc:
        print("Blendy session customization failed to load:", exc)
