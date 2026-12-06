"""Offline RGB pose extraction worker used by Blendy's Blender bridge.

This module is intentionally imported only in the launcher's worker mode. It
must never be imported by Blender's embedded Python interpreter.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import traceback
import urllib.request
from pathlib import Path


MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/pose_landmarker/"
    "pose_landmarker_lite/float16/1/pose_landmarker_lite.task"
)
MAX_MODEL_BYTES = 100 * 1024 * 1024
MAX_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
MAX_DURATION_SECONDS = 180
MAX_SAMPLES = 5400
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8")
    os.replace(temp, path)


def _status(path: Path, state: str, message: str, percent: int = 0, **extra) -> None:
    _write_json(path, {"state": state, "message": message, "percent": percent, **extra})


def _model_path() -> Path:
    packaged = Path(getattr(sys, "_MEIPASS", "")) / "pose_landmarker_lite.task"
    if packaged.is_file():
        return packaged
    root = Path(os.environ.get("APPDATA", Path.home())) / "Blendy" / "models"
    target = root / "pose_landmarker_lite.task"
    if target.is_file() and 0 < target.stat().st_size <= MAX_MODEL_BYTES:
        return target
    root.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".task.download")
    try:
        request = urllib.request.Request(MODEL_URL, headers={"User-Agent": "BlendyLauncher/1.0"})
        with urllib.request.urlopen(request, timeout=45) as response, partial.open("wb") as output:
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_MODEL_BYTES:
                raise ValueError("The pose model download exceeds the supported size.")
            written = 0
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                written += len(block)
                if written > MAX_MODEL_BYTES:
                    raise ValueError("The pose model download exceeds the supported size.")
                output.write(block)
        if written < 1024 * 1024:
            raise ValueError("The pose model download was incomplete.")
        os.replace(partial, target)
    finally:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def _landmark_row(landmark) -> list[float]:
    values = [float(landmark.x), float(landmark.y), float(landmark.z), float(getattr(landmark, "visibility", 1.0))]
    if not all(math.isfinite(value) for value in values):
        return [0.0, 0.0, 0.0, 0.0]
    values[3] = max(0.0, min(1.0, values[3]))
    return values


def run_worker(video_path: Path, output_path: Path, status_path: Path, sample_fps: int, max_seconds: int) -> None:
    if video_path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError("Choose a video file: MP4, MOV, AVI, MKV, WebM, or M4V.")
    if not video_path.is_file():
        raise FileNotFoundError("The selected reference video could not be found.")
    if video_path.stat().st_size <= 0 or video_path.stat().st_size > MAX_VIDEO_BYTES:
        raise ValueError("The video is empty or exceeds Blendy's 2 GB limit.")
    if not 4 <= sample_fps <= 30:
        raise ValueError("Sample rate must be between 4 and 30 frames per second.")
    if not 1 <= max_seconds <= MAX_DURATION_SECONDS:
        raise ValueError("Video duration limit must be between 1 and 180 seconds.")

    import cv2
    import mediapipe as mp
    from mediapipe.tasks import python as mp_python
    from mediapipe.tasks.python import vision

    cv2.setNumThreads(2)
    _status(status_path, "working", "Preparing the on-device pose model…", 1)
    model_path = _model_path()
    capture = cv2.VideoCapture(str(video_path))
    if not capture.isOpened():
        raise ValueError("Blendy couldn't decode this video. Try H.264 MP4 or another supported video.")
    source_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
    if not math.isfinite(source_fps) or source_fps < 1.0 or source_fps > 240.0:
        source_fps = 30.0
    total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = total_frames / source_fps if total_frames > 0 else 0.0
    if duration > max_seconds or duration > MAX_DURATION_SECONDS:
        capture.release()
        raise ValueError(f"Video is {duration:.0f} seconds long. The limit is {min(max_seconds, MAX_DURATION_SECONDS)} seconds.")
    step = max(1, int(round(source_fps / sample_fps)))
    actual_sample_fps = source_fps / step
    expected_samples = min(MAX_SAMPLES, max(1, int(math.ceil((duration or max_seconds) / step * source_fps))))
    samples = []
    frame_index = 0
    last_timestamp = -1
    _status(status_path, "working", "Tracking body landmarks locally…", 3, frames=0, total=expected_samples)
    try:
        options = vision.PoseLandmarkerOptions(
            base_options=mp_python.BaseOptions(model_asset_path=str(model_path)),
            running_mode=vision.RunningMode.VIDEO,
            num_poses=1,
            min_pose_detection_confidence=0.45,
            min_pose_presence_confidence=0.45,
            min_tracking_confidence=0.45,
        )
        with vision.PoseLandmarker.create_from_options(options) as landmarker:
            while len(samples) < MAX_SAMPLES:
                ok, frame = capture.read()
                if not ok:
                    break
                if frame_index / source_fps > max_seconds:
                    break
                if frame_index % step == 0:
                    timestamp_ms = max(last_timestamp + 1, int(frame_index * 1000.0 / source_fps))
                    last_timestamp = timestamp_ms
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    result = landmarker.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), timestamp_ms)
                    image_pose = result.pose_landmarks[0] if result.pose_landmarks else None
                    world_pose = result.pose_world_landmarks[0] if result.pose_world_landmarks else None
                    pose = None
                    if image_pose and world_pose and len(image_pose) >= 33 and len(world_pose) >= 33:
                        pose = {"image": [_landmark_row(item) for item in image_pose[:33]],
                                "world": [_landmark_row(item) for item in world_pose[:33]]}
                    samples.append({"time": round(frame_index / source_fps, 4), "pose": pose})
                    if len(samples) % 8 == 0:
                        percent = min(95, 3 + int(92 * frame_index / max(1, total_frames))) if total_frames else 3
                        _status(status_path, "working", f"Tracking video ({len(samples)} sampled frames)…", percent,
                                frames=len(samples), total=expected_samples)
                frame_index += 1
    finally:
        capture.release()

    detected = sum(sample["pose"] is not None for sample in samples)
    if detected < 2:
        raise ValueError("Blendy couldn't detect a full-body pose. Use a bright, unobstructed video with the whole person visible.")
    result = {
        "format": "blendy-mocap-v1",
        "source_name": video_path.name,
        "source_fps": source_fps,
        "sample_fps": actual_sample_fps,
        "duration": round(frame_index / source_fps, 4),
        "frame_count": len(samples),
        "detected_frames": detected,
        "samples": samples,
        "limitations": "Single RGB camera pose estimate; depth and occluded joints are approximate.",
    }
    _write_json(output_path, result)
    _status(status_path, "complete", f"Pose tracking complete: {detected} frames have a detected pose.", 100,
            frames=len(samples), total=len(samples), detected=detected)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="Blendy motion capture worker")
    parser.add_argument("--blendy-mocap-worker", action="store_true")
    parser.add_argument("--video", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--status", required=True)
    parser.add_argument("--sample-fps", type=int, default=12)
    parser.add_argument("--max-seconds", type=int, default=120)
    args = parser.parse_args(argv)
    status_path = Path(args.status)
    try:
        run_worker(Path(args.video), Path(args.output), status_path, args.sample_fps, args.max_seconds)
        return 0
    except Exception as exc:
        message = str(exc)[:500] or type(exc).__name__
        try:
            _status(status_path, "error", message, 0)
        except OSError:
            pass
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
