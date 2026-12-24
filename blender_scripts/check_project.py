"""Runs inside Blender on the manager: reads the settings of a project and looks
for things that would come out wrong on another laptop."""
import json
import os
import sys

import bpy

blend, project, out, sound_file, wishes = sys.argv[sys.argv.index("--") + 1:]
wishes = json.loads(wishes)


def outside_files():
    """Files the project needs that would not travel with it."""
    unused = set()
    for block in list(bpy.data.images) + list(bpy.data.sounds):
        if block.users == 0:
            unused.add(os.path.normpath(bpy.path.abspath(block.filepath, library=block.library)))
    base = os.path.realpath(project) + os.sep
    # Sound is only needed here, on the manager, and only once.
    heard = {os.path.normpath(bpy.path.abspath(s.filepath, library=s.library)) for s in bpy.data.sounds
             if s.packed_file or os.path.exists(bpy.path.abspath(s.filepath, library=s.library))}
    lost = set()
    for path in bpy.utils.blend_paths(absolute=True, packed=False, local=False):
        path = os.path.normpath(path)
        # Blender's own brushes and assets exist on every laptop.
        if path in unused or path in heard or "<builtin>" in path or "/datafiles/assets/" in path.replace("\\", "/"):
            continue
        inside = os.path.realpath(path).startswith(base)
        there = os.path.exists(os.path.dirname(path) if "<" in os.path.basename(path) else path)
        if not (inside and there):
            lost.add(os.path.basename(path.replace("\\", "/")) or path)
    return sorted(lost)


def unbaked():
    """Simulations need every earlier frame, but laptops render frames out of order."""
    names = set()

    def look(cache, name):
        if cache is not None and not cache.is_baked:
            names.add(name)

    for ob in bpy.context.scene.objects:
        for mod in ob.modifiers:
            if mod.type in {"CLOTH", "SOFT_BODY"}:
                look(mod.point_cache, f"{ob.name} ({mod.name})")
            elif mod.type == "FLUID" and mod.fluid_type == "DOMAIN":
                d = mod.domain_settings
                if not (d.has_cache_baked_data or d.has_cache_baked_mesh):
                    names.add(f"{ob.name} ({mod.name})")
        for ps in ob.particle_systems:
            if ps.settings.physics_type not in {"NO"} and ps.settings.type != "HAIR":
                look(ps.point_cache, f"{ob.name} ({ps.name})")
    world = bpy.context.scene.rigidbody_world
    if world and world.enabled and world.collection and len(world.collection.objects):
        look(world.point_cache, "rigid bodies")
    return sorted(names)


def simulation_nodes():
    return sorted(t.name for t in bpy.data.node_groups
                  if any(n.bl_idname == "GeometryNodeSimulationOutput" for n in t.nodes))


def extra_outputs():
    """File Output nodes write next to the project, on whichever laptop rendered."""
    scene = bpy.context.scene
    tree = getattr(scene, "compositing_node_group", None) or getattr(scene, "node_tree", None)
    return bool(tree) and any(n.type == "OUTPUT_FILE" and not n.mute for n in tree.nodes)


def memory():
    """A rough guess of the memory a render needs, in MB: textures and geometry."""
    size = 0
    for image in bpy.data.images:
        if image.users and image.source in {"FILE", "SEQUENCE", "TILED"}:
            width, height = image.size
            size += width * height * 4 * (4 if image.is_float else 1) * max(1, len(image.tiles))
    graph = bpy.context.evaluated_depsgraph_get()
    counted = set()
    for item in graph.object_instances:
        ob = item.object
        if ob.type in {"MESH", "CURVE", "SURFACE", "FONT", "META"} and ob.data and ob.data.name not in counted:
            counted.add(ob.data.name)
            if ob.type == "MESH":
                size += len(ob.data.loops) * 200    # corners, plus the structure rays are traced in
    return round(size / 1e6)


def has_sound():
    editor = bpy.context.scene.sequence_editor
    strips = []
    if editor:
        strips = getattr(editor, "strips_all", None) or getattr(editor, "sequences_all", None) or []
    return any(s.type == "SOUND" and not s.mute for s in strips) or any(
        ob.type == "SPEAKER" and ob.data.sound and not ob.data.muted for ob in bpy.context.scene.objects)


def save_sound(start, end):
    """The project's own sound, for the part that is rendered."""
    scene = bpy.context.scene
    scene.frame_start, scene.frame_end = start, end
    try:
        bpy.ops.sound.mixdown(filepath=sound_file, check_existing=False, container="FLAC", codec="FLAC", format="S16")
    except Exception as problem:
        print("No sound:", problem)
    return os.path.exists(sound_file) and os.path.getsize(sound_file) > 0


result = {"warnings": []}
try:
    bpy.ops.wm.open_mainfile(filepath=blend, load_ui=False, use_scripts=False)
    scene = bpy.context.scene
    r = scene.render
    engine = r.engine
    result.update(
        start=scene.frame_start, end=scene.frame_end, step=scene.frame_step,
        fps=r.fps, fps_base=r.fps_base, width=r.resolution_x, height=r.resolution_y,
        percent=r.resolution_percentage, engine=engine,
        samples=scene.cycles.samples if engine == "CYCLES" else getattr(scene.eevee, "taa_render_samples", None))
    warn = result["warnings"].append

    if scene.camera is None and not any(m.camera for m in scene.timeline_markers):
        result["error"] = "This project has no camera, so there is nothing to render."
    lost = outside_files()
    if lost:
        more = f" and {len(lost) - 8} more" if len(lost) > 8 else ""
        warn("These files are not inside the project, so other laptops cannot see them: "
             + ", ".join(lost[:8]) + more
             + ". In Blender choose File > External Data > Pack Resources, save, and add it again.")
    sims = unbaked()
    if sims:
        warn("These simulations are not baked and would jump between frames: "
             + ", ".join(sims[:8]) + ". Bake them in Blender, save, and add the project again.")
    nodes = simulation_nodes()
    if nodes:
        warn("Geometry Nodes simulations must be baked and packed first: " + ", ".join(nodes[:8]) + ".")
    if tuple(bpy.data.version[:2]) > tuple(bpy.app.version[:2]):
        warn("This project was saved in Blender %d.%d, which is newer than the farm's %d.%d. Parts of it may be lost. "
             "Install the newer version on the manager and the laptops." % (*bpy.data.version[:2], *bpy.app.version[:2]))
    if extra_outputs():
        warn("File Output nodes in the compositor save files that stay on each laptop. Only the main picture comes back.")
    if r.use_multiview:
        warn("3D stereo output is not supported. Only one view will be rendered.")
    if "error" not in result:
        try:
            result["memory"] = memory()
        except Exception as problem:        # only a guess, so never a reason to stop
            print("No memory guess:", problem)
        if has_sound() and scene.frame_step == 1:
            result["has_sound"] = save_sound(wishes.get("start", scene.frame_start), wishes.get("end", scene.frame_end))
except Exception as problem:
    result["error"] = f"Blender could not open this project: {str(problem).strip()}"

with open(out, "w", encoding="utf-8") as f:
    json.dump(result, f)
