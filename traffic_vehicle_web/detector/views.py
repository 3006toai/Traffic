import os
import uuid
import json
import time
from datetime import datetime, timezone as dt_timezone
import urllib.request
import urllib.error
from pathlib import Path
import warnings
import sys

import cv2
import torch
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.http import HttpResponseBadRequest, HttpResponseNotFound, JsonResponse, StreamingHttpResponse
from django.shortcuts import render

# Fix PyTorch 2.6+ weights_only issue
# We need to patch torch.load before ultralytics imports torch
_original_torch_load = torch.load

def _torch_load_patched(f, *args, **kwargs):
    # If weights_only is not specified, default to False for compatibility
    if 'weights_only' not in kwargs:
        kwargs['weights_only'] = False
    return _original_torch_load(f, *args, **kwargs)

torch.load = _torch_load_patched

# Now import YOLO after patching torch.load
from ultralytics import YOLO

# Load the model once when the server starts.
try:
    model = YOLO(settings.MODEL_PATH)
except Exception as e:
    # If YOLO model loading fails, try with torch.load using weights_only=False
    print(f"Warning: Failed to load YOLO model: {e}")
    # Create a dummy model to prevent app from crashing
    model = None

CLASS_NAMES = {
    0: "car",
    1: "bus",
    2: "truck",
    3: "motor",
    4: "bike",
}

ROAD_TYPE_CAPACITY = getattr(settings, "ROAD_TYPE_CAPACITY", {
    "cao_toc": 2000,
    "quoc_lo": 1400,
    "noi_do": 800,
    "hem": 400,
})

ROAD_TYPE_LABELS = getattr(settings, "ROAD_TYPE_LABELS", {
    "cao_toc": "Cao toc",
    "quoc_lo": "Quoc lo",
    "noi_do": "Duong noi do",
    "hem": "Hem",
})

STREAM_STATE = {}

CSV_OUTPUT_DIR = settings.MEDIA_ROOT / "csv_exports"


def _traffic_level(count: int, capacity: int | None = None) -> str:
    """Tra ve muc luu luong dua tren so luong va kha nang thong xe.

    Neu co capacity, tinh theo % nang luc duong:
      - < 30%: Thap
      - 30-70%: Vua
      - > 70%: Cao
    Neu khong co capacity, dung nguong cu (che do anh).
    """
    if capacity is not None and capacity > 0:
        pct = count / capacity
        if pct < 0.30:
            return "Thap"
        if pct <= 0.70:
            return "Vua"
        return "Cao"
    # Legacy fallback cho che do upload anh
    if count <= 10:
        return "Thap"
    if count <= 20:
        return "Vua"
    return "Cao"


def _get_stream_state(session_key: str) -> dict:
    if session_key not in STREAM_STATE:
        default_road = getattr(settings, "DEFAULT_ROAD_TYPE", "noi_do")
        default_capacity = ROAD_TYPE_CAPACITY.get(default_road, 800)
        default_interval = getattr(settings, "CSV_EXPORT_INTERVAL_SECONDS_DEFAULT", 300)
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
            "start_time": time.time(),
            "last_csv_export": 0,
            "csv_files": [],
            "road_type": default_road,
            "capacity": default_capacity,
            "csv_interval": default_interval,
        }
    return STREAM_STATE[session_key]


def _build_stats_payload(state: dict, total_count: int, session_key: str) -> dict:
    current_counts = state.get("current_counts") or state.get("counts", {})
    current_total = state.get("current_total", total_count)
    return {
        "timestamp": datetime.now(dt_timezone.utc).isoformat(),
        "total": current_total,
        "traffic_level": _traffic_level(current_total, state.get("capacity")),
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


def _maybe_export_csv(state: dict, session_key: str, start_time: float, force: bool = False) -> Path | None:
    """Export cumulative counts to CSV theo chu ky nguoi dung chon."""
    interval = state.get("csv_interval", getattr(settings, "CSV_EXPORT_INTERVAL_SECONDS", 300))
    now = time.time()
    last_export = state.get("last_csv_export", 0)
    if not force and now - last_export < interval:
        return None

    # Only export if we have some counts
    total = sum(state.get("counts", {}).values())
    if total == 0 and not force:
        return None

    # Ten file: thoi gian xuat + tong so phut tu luc bat dau
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo  # Python < 3.9 fallback
    vn_tz = ZoneInfo("Asia/Ho_Chi_Minh")
    export_dt = datetime.now(vn_tz)
    total_min = int((now - start_time) // 60)
    if total_min < 1:
        total_min = 1
    time_str = export_dt.strftime("%Y%m%d_%H%M")
    filename = f"traffic_{time_str}_tong{total_min}phut.csv"

    output_dir = Path(settings.CSV_OUTPUT_DIR)
    os.makedirs(output_dir, exist_ok=True)
    output_path = output_dir / filename

    import csv
    counts = state.get("counts", {})
    level = _traffic_level(total, state.get("capacity"))
    export_time_str = export_dt.strftime("%Y-%m-%d %H:%M:%S")
    road_label = ROAD_TYPE_LABELS.get(state.get("road_type", "noi_do"), "Khong ro")
    interval_label = f"{int(state.get('csv_interval', 300) // 60)}phut"
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        # Wide format: 1 dong = 1 lan xuat, moi loai xe 1 cot — Power BI ve 1 bieu do duoc ngay
        writer.writerow([
            "Thoi gian", "Tong thoi gian", "Chu ky xuat",
            "car", "bus", "truck", "motor", "bike",
            "Tong cong", "Muc luu luong", "Loai duong", "Nang luc duong",
        ])
        writer.writerow([
            export_time_str, f"{total_min} phut", interval_label,
            counts.get("car", 0), counts.get("bus", 0), counts.get("truck", 0),
            counts.get("motor", 0), counts.get("bike", 0),
            total, level, road_label, state.get("capacity", 800),
        ])

    state["last_csv_export"] = now
    state["csv_files"] = state.get("csv_files", []) + [filename]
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
            "traffic_level": _traffic_level(total_count, state.get("capacity")),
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
            level = _traffic_level(total_count, state.get("capacity"))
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
            _maybe_export_csv(state, session_key, state.get("start_time", time.time()))

            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + buffer.tobytes() + b"\r\n"
            )
    finally:
        _maybe_write_stats(state, session_key, force=True)
        _maybe_export_csv(state, session_key, state.get("start_time", time.time()), force=True)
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
    import csv as _csv_module  # noqa - unused but kept minimal
    context = {
        "stream_url": None,
        "error": None,
        "road_types": ROAD_TYPE_LABELS,
        "csv_intervals": getattr(settings, "CSV_EXPORT_INTERVAL_CHOICES", [
            (60, "1 phut"), (120, "2 phut"), (300, "5 phut"),
            (600, "10 phut"), (900, "15 phut"), (1800, "30 phut"),
        ]),
        "selected_road_type": getattr(settings, "DEFAULT_ROAD_TYPE", "noi_do"),
        "selected_csv_interval": getattr(settings, "CSV_EXPORT_INTERVAL_SECONDS_DEFAULT", 300),
    }

    if request.method == "POST":
        upload_dir = settings.MEDIA_ROOT / "uploads"
        result_dir = settings.MEDIA_ROOT / "results"
        _ensure_dirs(upload_dir, result_dir)

        if not request.session.session_key:
            request.session.save()

        # --- Doc loai duong va chu ky CSV tu form ---
        road_type = request.POST.get("road_type", "").strip()
        if road_type not in ROAD_TYPE_CAPACITY:
            road_type = getattr(settings, "DEFAULT_ROAD_TYPE", "noi_do")

        try:
            csv_interval = int(request.POST.get("csv_interval", "300"))
        except (TypeError, ValueError):
            csv_interval = getattr(settings, "CSV_EXPORT_INTERVAL_SECONDS_DEFAULT", 300)

        allowed_intervals = [c[0] for c in context["csv_intervals"]]
        if csv_interval not in allowed_intervals:
            csv_interval = getattr(settings, "CSV_EXPORT_INTERVAL_SECONDS_DEFAULT", 300)

        capacity = ROAD_TYPE_CAPACITY[road_type]

        # Luu vao session
        request.session["road_type"] = road_type
        request.session["csv_interval"] = csv_interval
        request.session["capacity"] = capacity

        # Luu vao STREAM_STATE ngay de streaming dung duoc
        state = _get_stream_state(request.session.session_key)
        state["road_type"] = road_type
        state["capacity"] = capacity
        state["csv_interval"] = csv_interval

        context["selected_road_type"] = road_type
        context["selected_csv_interval"] = csv_interval
        # --- Het doc form fields ---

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
    csv_files = state.get("csv_files", [])
    return JsonResponse(
        {
            "counts": current_counts,
            "total": current_total,
            "traffic_level": _traffic_level(current_total, state.get("capacity")),
            "crossing_counts": state["counts"],
            "crossing_total": total_count,
            "line_y": state["line_y"],
            "points": state.get("last_points", []),
            "csv_files": csv_files,
            "road_type": state.get("road_type", "noi_do"),
            "capacity": state.get("capacity", 800),
            "csv_interval": state.get("csv_interval", 300),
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


def csv_list(request):
    """Return list of CSV files for current session."""
    if not request.session.session_key:
        return JsonResponse({"error": "Chua co session key."}, status=400)

    state = _get_stream_state(request.session.session_key)
    csv_files = state.get("csv_files", [])
    return JsonResponse({"csv_files": csv_files})


def realtime_export_now(request):
    """Xuat CSV ngay lap tuc — tong hop tu dau phien den hien tai."""
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    if not request.session.session_key:
        return JsonResponse({"error": "Chua co session key."}, status=400)

    state = _get_stream_state(request.session.session_key)
    start_time = state.get("start_time", time.time())
    session_key = request.session.session_key

    # Force xuat CSV ngay
    output_path = _maybe_export_csv(state, session_key, start_time, force=True)

    if output_path is None:
        return JsonResponse({"ok": False, "error": "Chua co du lieu de xuat."})

    csv_files = state.get("csv_files", [])
    return JsonResponse({
        "ok": True,
        "filename": output_path.name,
        "csv_files": csv_files,
    })


def csv_download(request, filename: str):
    """Allow downloading a CSV file."""
    output_dir = Path(settings.CSV_OUTPUT_DIR)
    file_path = output_dir / filename
    if not file_path.exists() or not file_path.is_file():
        return HttpResponseNotFound("File khong ton tai.")
    response = StreamingHttpResponse(
        open(file_path, "rb"),
        content_type="text/csv",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
