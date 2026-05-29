import os
import uuid
import json
import time
from datetime import datetime, timezone as dt_timezone
import urllib.request
import urllib.error
from pathlib import Path

import cv2
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.http import HttpResponseBadRequest, JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from ultralytics import YOLO

# Load the model once when the server starts.
model = YOLO(settings.MODEL_PATH)

CLASS_NAMES = {
    0: "car",
    1: "bus",
    2: "truck",
    3: "motor",
    4: "bike",
}

STREAM_STATE = {}


def _traffic_level(count: int) -> str:
    if count <= 10:
        return "Thap"
    if count <= 20:
        return "Vua"
    return "Cao"


def _get_stream_state(session_key: str) -> dict:
    if session_key not in STREAM_STATE:
        STREAM_STATE[session_key] = {
            "line_y": 0.6,
            "counts": {name: 0 for name in CLASS_NAMES.values()},
            "current_counts": {name: 0 for name in CLASS_NAMES.values()},
            "current_total": 0,
            "tracks": {},
            "next_id": 1,
            "last_points": [],
            "last_powerbi_push": 0,
            "last_stats_write": 0,
        }
    return STREAM_STATE[session_key]


def _build_stats_payload(state: dict, total_count: int, session_key: str) -> dict:
    current_counts = state.get("current_counts") or state.get("counts", {})
    current_total = state.get("current_total", total_count)
    return {
        "timestamp": datetime.now(dt_timezone.utc).isoformat(),
        "total": current_total,
        "traffic_level": _traffic_level(current_total),
        "counts": current_counts,
        "session_id": session_key,
    }


def _write_stats_file(payload: dict, session_key: str) -> Path:
    timestamp = datetime.now(dt_timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"traffic_stats_{session_key}_{timestamp}.json"
    output_dir = Path(settings.STATS_OUTPUT_DIR)
    os.makedirs(output_dir, exist_ok=True)
    output_path = output_dir / filename
    output_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
    return output_path


def _maybe_write_stats(state: dict, session_key: str, force: bool = False) -> None:
    interval = getattr(settings, "STATS_WRITE_INTERVAL_SECONDS", 300)
    now = time.time()
    last_write = state.get("last_stats_write", 0)
    if not force and now - last_write < interval:
        return

    total_count = sum(state.get("counts", {}).values())
    payload = _build_stats_payload(state, total_count, session_key)
    _write_stats_file(payload, session_key)
    state["last_stats_write"] = now


def _build_powerbi_payload(state: dict, total_count: int) -> list:
    counts = state.get("counts", {})
    return [
        {
            "timestamp": datetime.now(dt_timezone.utc).isoformat(),
            "total": total_count,
            "traffic_level": _traffic_level(total_count),
            **counts,
        }
    ]


def _push_powerbi_payload(payload: list) -> bool:
    if not settings.POWERBI_ENABLED or not settings.POWERBI_PUSH_URL:
        return False

    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            settings.POWERBI_PUSH_URL,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5):
            return True
    except (urllib.error.URLError, ValueError):
        return False


def _maybe_push_powerbi(state: dict, total_count: int) -> None:
    interval = getattr(settings, "POWERBI_PUSH_INTERVAL_SECONDS", 20)
    now = time.time()
    last_push = state.get("last_powerbi_push", 0)
    if now - last_push < interval:
        return

    payload = _build_powerbi_payload(state, total_count)
    if _push_powerbi_payload(payload):
        state["last_powerbi_push"] = now


def _assign_tracks(detections, tracks, line_y, frame_h, distance_thresh=60):
    assigned = set()
    for det in detections:
        best_id = None
        best_dist = distance_thresh
        for track_id, track in tracks.items():
            if track_id in assigned:
                continue
            if track["class_id"] != det["class_id"]:
                continue
            dx = track["cx"] - det["cx"]
            dy = track["cy"] - det["cy"]
            dist = (dx * dx + dy * dy) ** 0.5
            if dist < best_dist:
                best_dist = dist
                best_id = track_id

        if best_id is None:
            track_id = max(tracks.keys(), default=0) + 1
            tracks[track_id] = {
                "class_id": det["class_id"],
                "cx": det["cx"],
                "cy": det["cy"],
                "missed": 0,
                "last_side": "below" if det["cy"] > frame_h * line_y else "above",
            }
            det["track_id"] = track_id
            assigned.add(track_id)
        else:
            track = tracks[best_id]
            track["cx"] = det["cx"]
            track["cy"] = det["cy"]
            track["missed"] = 0
            det["track_id"] = best_id
            assigned.add(best_id)

    for track_id, track in list(tracks.items()):
        if track_id not in assigned:
            track["missed"] += 1
            if track["missed"] > 8:
                tracks.pop(track_id, None)


def _ensure_dirs(*paths: Path) -> None:
    for path in paths:
        os.makedirs(path, exist_ok=True)


def _get_youtube_stream_url(url: str) -> dict:
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        return {"ok": False, "error": "Thieu thu vien yt-dlp. Hay cai dat de tai video."}

    ydl_opts = {
        "format": "best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }

    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if "entries" in info:
        info = next((entry for entry in info["entries"] if entry), None)
        if not info:
            return {"ok": False, "error": "Khong lay duoc thong tin video."}

    stream_url = info.get("url")
    if not stream_url:
        return {"ok": False, "error": "Khong lay duoc link stream tu YouTube."}

    return {"ok": True, "stream_url": stream_url}


def _stream_frames(source: str, session_key: str) -> bytes:
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        return

    state = _get_stream_state(session_key)

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break

            results = model.predict(
                source=frame, conf=0.25, imgsz=320, device="cpu", verbose=False
            )
            result = results[0]
            annotated = result.plot()

            frame_h, frame_w = annotated.shape[:2]
            line_y = state["line_y"]
            line_px = int(frame_h * line_y)
            cv2.line(annotated, (0, line_px), (frame_w - 1, line_px), (80, 220, 255), 2)

            detections = []
            for box in result.boxes:
                class_id = int(box.cls[0])
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                detections.append(
                    {
                        "class_id": class_id,
                        "cx": (x1 + x2) / 2,
                        "cy": (y1 + y2) / 2,
                    }
                )

            if frame_w and frame_h:
                state["last_points"] = [
                    {"x": det["cx"] / frame_w, "y": det["cy"] / frame_h}
                    for det in detections
                ]

            current_counts = {name: 0 for name in CLASS_NAMES.values()}
            for det in detections:
                label = CLASS_NAMES.get(det["class_id"], str(det["class_id"]))
                current_counts[label] = current_counts.get(label, 0) + 1
            state["current_counts"] = current_counts
            state["current_total"] = sum(current_counts.values())

            _assign_tracks(detections, state["tracks"], line_y, frame_h)

            for det in detections:
                track = state["tracks"].get(det["track_id"])
                if not track:
                    continue
                current_side = "below" if det["cy"] > frame_h * line_y else "above"
                if track["last_side"] != current_side:
                    label = CLASS_NAMES.get(track["class_id"], str(track["class_id"]))
                    state["counts"][label] += 1
                    track["last_side"] = current_side

            total_count = sum(state["counts"].values())
            level = _traffic_level(total_count)
            cv2.putText(
                annotated,
                f"Traffic: {level} | Total: {total_count}",
                (16, 32),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.9,
                (255, 200, 80),
                2,
                cv2.LINE_AA,
            )
            success, buffer = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if not success:
                continue

            _maybe_write_stats(state, session_key)

            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + buffer.tobytes() + b"\r\n"
            )
    finally:
        _maybe_write_stats(state, session_key, force=True)
        cap.release()


def index(request):
    context = {
        "uploaded_image_url": None,
        "result_image_url": None,
        "detections": [],
        "total_detections": 0,
        "traffic_level": None,
    }

    if request.method == "POST" and request.FILES.get("image"):
        upload_dir = settings.MEDIA_ROOT / "uploads"
        result_dir = settings.MEDIA_ROOT / "results"
        os.makedirs(upload_dir, exist_ok=True)
        os.makedirs(result_dir, exist_ok=True)

        image_file = request.FILES["image"]
        filename = f"{uuid.uuid4().hex}_{image_file.name}"
        storage = FileSystemStorage(location=str(upload_dir))
        saved_name = storage.save(filename, image_file)
        image_path = upload_dir / saved_name

        results = model.predict(
            source=str(image_path), conf=0.25, imgsz=320, device="cpu", save=False
        )
        result = results[0]

        detections = []
        for idx, box in enumerate(result.boxes, start=1):
            class_id = int(box.cls[0])
            confidence = float(box.conf[0])
            x1, y1, x2, y2 = box.xyxy[0].tolist()
            detections.append(
                {
                    "stt": idx,
                    "label": CLASS_NAMES.get(class_id, str(class_id)),
                    "confidence": round(confidence, 4),
                    "x1": round(x1, 2),
                    "y1": round(y1, 2),
                    "x2": round(x2, 2),
                    "y2": round(y2, 2),
                }
            )

        result_image = result.plot()
        result_filename = f"result_{uuid.uuid4().hex}.jpg"
        result_path = result_dir / result_filename
        cv2.imwrite(str(result_path), result_image)

        uploaded_image_url = f"{settings.MEDIA_URL}uploads/{saved_name}".replace("\\", "/")
        result_image_url = f"{settings.MEDIA_URL}results/{result_filename}"

        context.update(
            {
                "uploaded_image_url": uploaded_image_url,
                "result_image_url": result_image_url,
                "detections": detections,
                "total_detections": len(detections),
                "traffic_level": _traffic_level(len(detections)),
            }
        )

    return render(request, "detector/index.html", context)


def realtime(request):
    context = {
        "stream_url": None,
        "error": None,
    }

    if request.method == "POST":
        upload_dir = settings.MEDIA_ROOT / "uploads"
        result_dir = settings.MEDIA_ROOT / "results"
        _ensure_dirs(upload_dir, result_dir)

        if not request.session.session_key:
            request.session.save()

        video_file = request.FILES.get("video")
        youtube_url = request.POST.get("youtube_url", "").strip()

        if video_file:
            filename = f"{uuid.uuid4().hex}_{video_file.name}"
            storage = FileSystemStorage(location=str(upload_dir))
            saved_name = storage.save(filename, video_file)
            request.session["realtime_source"] = str(upload_dir / saved_name)
            request.session["realtime_is_path"] = True
            context["stream_url"] = "/realtime/stream/"
        elif youtube_url:
            stream = _get_youtube_stream_url(youtube_url)
            if not stream.get("ok"):
                context["error"] = stream.get("error")
                return render(request, "detector/realtime.html", context)
            request.session["realtime_source"] = stream.get("stream_url")
            request.session["realtime_is_path"] = False
            context["stream_url"] = "/realtime/stream/"
        else:
            context["error"] = "Can chon video hoac nhap link YouTube."
            return render(request, "detector/realtime.html", context)

    return render(request, "detector/realtime.html", context)


def realtime_stream(request):
    source = request.session.get("realtime_source")
    if not source:
        return HttpResponseBadRequest("Chua co nguon video de stream.")

    if not request.session.session_key:
        return HttpResponseBadRequest("Chua co session key.")

    return StreamingHttpResponse(
        _stream_frames(source, request.session.session_key),
        content_type="multipart/x-mixed-replace; boundary=frame",
    )


def realtime_stats(request):
    if not request.session.session_key:
        return JsonResponse({"error": "Chua co session key."}, status=400)

    state = _get_stream_state(request.session.session_key)
    total_count = sum(state["counts"].values())
    current_counts = state.get("current_counts", {})
    current_total = state.get("current_total", sum(current_counts.values()))
    _maybe_push_powerbi(state, total_count)
    return JsonResponse(
        {
            "counts": current_counts,
            "total": current_total,
            "traffic_level": _traffic_level(current_total),
            "crossing_counts": state["counts"],
            "crossing_total": total_count,
            "line_y": state["line_y"],
            "points": state.get("last_points", []),
        }
    )


def realtime_line(request):
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    if not request.session.session_key:
        return JsonResponse({"error": "Chua co session key."}, status=400)

    try:
        payload = json.loads(request.body or "{}")
        line_y = float(payload.get("line_y"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "line_y khong hop le"}, status=400)

    line_y = max(0.1, min(0.9, line_y))
    state = _get_stream_state(request.session.session_key)
    state["line_y"] = line_y

    return JsonResponse({"ok": True, "line_y": line_y})


def realtime_reset(request):
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    if not request.session.session_key:
        return JsonResponse({"error": "Chua co session key."}, status=400)

    state = _get_stream_state(request.session.session_key)
    state["counts"] = {name: 0 for name in CLASS_NAMES.values()}
    state["tracks"] = {}
    state["next_id"] = 1

    return JsonResponse({"ok": True})
