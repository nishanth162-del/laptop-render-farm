"""Runs inside the Unreal editor on a laptop: renders a run of frames with Movie
Render Queue, then closes the editor. Not used for Blender projects."""
import json
import os

import unreal

with open(os.environ["FARM_UNREAL_PLAN"], encoding="utf-8") as f:
    plan = json.load(f)


def report(error=""):
    with open(plan["report"], "w", encoding="utf-8") as f:
        json.dump({"error": error}, f)


def asset(path):
    """/Game/Films/Shot becomes /Game/Films/Shot.Shot, as Unreal wants it."""
    return unreal.SoftObjectPath(path if "." in path.rsplit("/", 1)[-1] else f"{path}.{path.rsplit('/', 1)[-1]}")


def finished(_executor, success):
    report("" if success else "Unreal's Movie Render Queue reported a problem.")
    unreal.EditorPythonScripting.set_keep_python_script_alive(False)
    unreal.SystemLibrary.quit_editor()


try:
    queue_system = unreal.get_editor_subsystem(unreal.MoviePipelineQueueSubsystem)
    queue = queue_system.get_queue()
    queue.delete_all_jobs()
    job = queue.allocate_new_job(unreal.MoviePipelineExecutorJob)
    job.map = asset(plan["map"])
    job.sequence = asset(plan["sequence"])
    config = job.get_configuration()
    config.find_or_add_setting_by_class(unreal.MoviePipelineDeferredPassBase)
    config.find_or_add_setting_by_class(unreal.MoviePipelineImageSequenceOutput_PNG)
    out = config.find_or_add_setting_by_class(unreal.MoviePipelineOutputSetting)
    out.output_directory = unreal.DirectoryPath(plan["folder"])
    out.file_name_format = "frame_{frame_number}"
    out.zero_pad_frame_numbers = 6
    out.output_resolution = unreal.IntPoint(plan["width"], plan["height"])
    out.use_custom_playback_range = True
    out.custom_start_frame = plan["first"]
    out.custom_end_frame = plan["last"] + 1     # Unreal stops before this one

    # Rendering goes on after this script ends, so ask the editor to stay open.
    unreal.EditorPythonScripting.set_keep_python_script_alive(True)
    executor = unreal.MoviePipelinePIEExecutor()
    executor.on_executor_finished_delegate.add_callable_unique(finished)
    queue_system.render_queue_with_executor_instance(executor)
except Exception as problem:
    report(str(problem))
    unreal.SystemLibrary.quit_editor()
