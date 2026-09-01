"""
Slapshot Rotoscoping Node
=========================
Accepts a ComfyUI VIDEO input and up to 10 optional IMAGE inputs (connect outputs
from Load Image nodes directly). Uploads the video and mask frames via presigned
URLs obtained from the Slapshot API, submits a rotoscoping job, polls until
complete, and surfaces download buttons for the results.
"""

import os
import re
import uuid
import time
import json
import threading
import tempfile
import configparser
import torch
import requests
import folder_paths

def _load_dotenv():
    """Load variables from ComfyUI's .env file into os.environ if not already set."""
    try:
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env_path = os.path.join(base, ".env")
        if not os.path.isfile(env_path):
            return
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception as exc:
        print(f"Could not load .env: {exc}")

def _load_config_ini() -> str:
    """Load SLAPSHOT_API_KEY from config.ini in the plugin directory."""
    try:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")
        if not os.path.isfile(config_path):
            return ""
        config = configparser.ConfigParser()
        config.read(config_path)
        return config.get("API", "SLAPSHOT_API_KEY", fallback="").strip()
    except Exception as exc:
        print(f"Could not load config.ini: {exc}")
        return ""

_load_dotenv()

BASE_URL = os.environ.get("SLAPSHOT_BASE_URL", "https://autopilot.slapshot.ai").rstrip("/")
_ENV_API_KEY = os.environ.get("SLAPSHOT_API_KEY", "").strip() or _load_config_ini()

POLL_INTERVAL_SECONDS = 30
REQUEST_TIMEOUT = 30
MAX_POLL_SECONDS = 10 * 60 * 60  # 10 hours

GPU_OUTAGE_MESSAGE = (
    "There is high usage at the moment which may result in delays.\n"
    "Your job has been submitted and we will email you as soon as it is completed."
)

_MASK_FILENAME_RE = re.compile(r"^\d{5}\.png$")

S3_OUTPUT_PREFIX = "comfyui-autopilot"
JOB_SOURCE = "comfyui"


# ── Download proxy (avoids browser CORS on the external API) ─────────────────

try:
    from server import PromptServer as _PS
    from aiohttp import web as _web

    @_PS.instance.routes.post("/slapshot/download_url")
    async def _slapshot_download_url(request):
        try:
            body = await request.json()
        except Exception:
            return _web.json_response({"error": "Invalid JSON"}, status=400)

        job_id      = body.get("job_id", "").strip()
        export_type = body.get("export_type", "").strip()
        api_key     = body.get("api_key", "").strip() or _ENV_API_KEY
        base_url    = body.get("base_url", BASE_URL).rstrip("/")

        if not job_id or not export_type or not api_key:
            return _web.json_response({"error": "Missing required parameters"}, status=400)

        url = f"{base_url}/api/comfyui/{job_id}/result?export_type={export_type}"
        print(f"download_result → GET {url}")
        resp = None
        try:
            resp = requests.get(url, headers={"x-api-key": api_key}, timeout=REQUEST_TIMEOUT)
            print(f"download_result ← {resp.status_code}: {resp.text[:300]}")
            resp.raise_for_status()
            return _web.json_response(resp.json())
        except requests.exceptions.HTTPError:
            return _web.json_response(
                {"error": f"API error {resp.status_code}: {resp.text[:200]}"}, status=502
            )
        except Exception as exc:
            return _web.json_response({"error": str(exc)}, status=500)

    @_PS.instance.routes.get("/slapshot/api_key_status")
    async def _slapshot_api_key_status(request):
        return _web.json_response({"configured": bool(_ENV_API_KEY)})

except Exception:
    pass


# ── Progress helper ───────────────────────────────────────────────────────────

def _send_progress(node_id, text: str) -> None:
    """Push a status text update to the node's preview widget via websocket."""
    if node_id is None:
        return
    print(f"{text}")
    try:
        from server import PromptServer
        PromptServer.instance.send_sync("slapshot_progress", {
            "node_id": str(node_id),
            "text": text,
        })
    except Exception:
        pass


# ── Presigned URL upload helpers ──────────────────────────────────────────────

def _get_presigned_upload_url(base_url: str, api_key: str, upload_id: str,
                               asset_type: str, file_name: str) -> tuple:
    """Returns (upload_url, s3_key)."""
    url = (f"{base_url}/api/comfyui/assets/upload"
           f"?upload_id={upload_id}&asset_type={asset_type}&file_name={file_name}")
    try:
        resp = requests.get(url, headers={"x-api-key": api_key}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
    except requests.exceptions.HTTPError:
        code = resp.status_code
        if code in (401, 403):
            raise PermissionError(
                f"Invalid or unauthorized API key ({code}). "
                "Check your SLAPSHOT_API_KEY in .env or config.ini."
            )
        raise RuntimeError(
            f"Failed to get upload URL ({code}): {resp.text[:300]}"
        )
    data = resp.json()
    upload_url = data.get("upload_url")
    s3_key = data.get("s3_key")
    if not upload_url or not s3_key:
        raise RuntimeError(
            f"Missing upload_url or s3_key in upload response: {resp.text[:300]}"
        )
    return upload_url, s3_key


def _upload_to_presigned_url(presigned_url: str, local_path: str) -> None:
    file_size = os.path.getsize(local_path)
    with open(local_path, "rb") as f:
        resp = requests.put(
            presigned_url,
            data=f,
            headers={"Content-Length": str(file_size)},
            timeout=300,
        )
    resp.raise_for_status()


# ── Mask / image tensor helpers ───────────────────────────────────────────────

def _validate_mask_filename(name: str) -> None:
    if not _MASK_FILENAME_RE.match(name):
        raise ValueError(
            f"Mask filename '{name}' does not match the required "
            f"pattern '{{num:05d}}.png' (e.g. '00000.png')."
        )


def _iter_image_frames(tensor):
    """Yield individual frames from a MASK (B,H,W) or IMAGE (B,H,W,C) tensor."""
    ndim = tensor.ndim
    if ndim == 2:
        yield tensor                           # (H,W) — single MASK frame
    elif ndim == 3:
        if tensor.shape[-1] in (1, 3, 4):
            yield tensor                       # (H,W,C) — single IMAGE frame
        else:
            for i in range(tensor.shape[0]):
                yield tensor[i]                # (B,H,W) — batch of MASK frames
    elif ndim == 4:
        for i in range(tensor.shape[0]):
            yield tensor[i]                    # (B,H,W,C) — batch of IMAGE frames
    else:
        raise ValueError(f"Unsupported tensor rank: {ndim}")


def _save_mask_to_tempfile(frame, frame_idx: int) -> tuple:
    """Save a single mask/image frame as a grayscale PNG. Returns (local_path, filename)."""
    import numpy as np
    from PIL import Image

    arr = frame.detach().cpu().numpy() if hasattr(frame, "detach") else np.asarray(frame)

    if arr.ndim == 3:
        # IMAGE frame (H, W, C) → grayscale via luminance
        if arr.shape[2] == 1:
            arr = arr[:, :, 0]
        else:
            arr = 0.2989 * arr[:, :, 0] + 0.5870 * arr[:, :, 1] + 0.1140 * arr[:, :, 2]
    elif arr.ndim != 2:
        raise ValueError(f"Unexpected frame shape: {arr.shape}")

    gray = (arr.clip(0.0, 1.0) * 255.0).astype("uint8")

    # Inference code expects RGB with red pixels (255,0,0) for masked areas.
    rgb = np.zeros((*gray.shape, 3), dtype="uint8")
    rgb[gray > 0] = (255, 0, 0)

    name = f"{frame_idx:05d}.png"
    _validate_mask_filename(name)
    fd, path = tempfile.mkstemp(suffix=f"_{name}", prefix="slapshot_mask_")
    os.close(fd)
    Image.fromarray(rgb, mode="RGB").save(path)
    return path, name


# ── Video helpers ─────────────────────────────────────────────────────────────

_VIDEO_EXTS = {".mp4", ".mov"}


def _extract_video_filename(video) -> str | None:
    """Return the original video filename from any VIDEO object shape, or None."""
    def _looks_like_video(s):
        return isinstance(s, str) and os.path.splitext(s)[1].lower() in _VIDEO_EXTS

    # 1. Plain string path
    if _looks_like_video(video):
        return os.path.basename(video)

    # 2. Dict — check common keys, then recurse one level into nested dicts
    if isinstance(video, dict):
        for key in ("filename", "name", "path", "source", "video_path", "source_path", "filepath"):
            if _looks_like_video(video.get(key)):
                return os.path.basename(video[key])
        for val in video.values():
            if isinstance(val, dict):
                result = _extract_video_filename(val)
                if result:
                    return result

    # 3. Object attributes — common names first, then full scan
    for attr in ("filename", "name", "path", "video_path", "source_path", "file_path", "source", "filepath"):
        val = getattr(video, attr, None)
        if _looks_like_video(val):
            return os.path.basename(val)

    if hasattr(video, "__dict__"):
        for val in vars(video).values():
            if _looks_like_video(val):
                return os.path.basename(val)

    return None


def _find_video_source_file(video, filename: str | None) -> str | None:
    """Return an absolute path to the source video file if it can be found on disk."""
    _ATTRS = ("path", "video_path", "source_path", "file_path", "filepath", "source", "filename", "name")
    input_dir = folder_paths.get_input_directory()

    candidates = []
    for attr in _ATTRS:
        val = getattr(video, attr, None)
        if isinstance(val, str) and val:
            candidates.append(val)
    if filename:
        candidates.append(filename)

    for c in candidates:
        if os.path.isfile(c):
            return c
        resolved = os.path.join(input_dir, os.path.basename(c))
        if os.path.isfile(resolved):
            return resolved

    return None


def _get_video_frame_count(video_path: str) -> int | None:
    """Return the frame count of a video file, or None if it cannot be determined."""
    try:
        import cv2
        cap = cv2.VideoCapture(video_path)
        if cap.isOpened():
            count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            cap.release()
            if count > 0:
                return count
    except Exception:
        pass
    try:
        import imageio
        reader = imageio.get_reader(video_path)
        count = reader.count_frames()
        reader.close()
        if count > 0:
            return count
    except Exception:
        pass
    try:
        import subprocess
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-count_packets",
                "-show_entries", "stream=nb_read_packets",
                "-of", "csv=p=0",
                video_path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        count = int(result.stdout.strip())
        if count > 0:
            return count
    except Exception:
        pass
    return None


def _save_video_locally(video) -> tuple:
    """Save a ComfyUI VIDEO object to a temp file. Returns (local_path, filename)."""
    raw = _extract_video_filename(video)
    if not raw:
        raise ValueError(
            f"Unsupported video extension. Only .mp4 and .mov are allowed."
        )
    
    print(f"Detected video filename: {raw!r} "
          f"(object type: {type(video).__name__})")

    # Prefer a direct copy of the original file — preserves codec/container and
    # avoids ProRes-in-mp4 transcoding errors that save_to() can trigger.
    source_file = _find_video_source_file(video, raw)
    print(f"Resolved source file: {source_file!r}")

    source_ext = os.path.splitext(source_file)[1].lower() if source_file else ""
    raw_ext = os.path.splitext(raw)[1].lower() if raw else ""

    if raw_ext and raw_ext not in _VIDEO_EXTS:
        raise ValueError(
            f"Unsupported video extension '{raw_ext}'. "
            "Only .mp4 and .mov are allowed."
        )

    if source_ext and source_ext not in _VIDEO_EXTS:
        raise ValueError(
            f"Unsupported video extension '{source_ext}'. "
            "Only .mp4 and .mov are allowed."
        )

    filename = raw if raw else f"video{source_ext or '.mp4'}"

    if source_file:
        import shutil
        ext = os.path.splitext(filename)[1].lower()
        fd, path = tempfile.mkstemp(suffix=ext, prefix="slapshot_video_")
        os.close(fd)
        shutil.copy2(source_file, path)
        return path, filename

    # Fall back to save_to() if no source file found on disk.
    def _write(ext: str) -> str:
        fd, path = tempfile.mkstemp(suffix=ext, prefix="slapshot_video_")
        os.close(fd)
        if hasattr(video, "save_to"):
            video.save_to(path)
        else:
            os.unlink(path)
            raise RuntimeError(
                "VIDEO input does not expose save_to() or a resolvable "
                "path; upgrade ComfyUI or use a compatible VIDEO source."
            )
        return path

    ext = os.path.splitext(filename)[1]
    try:
        path = _write(ext)
    except (ValueError, RuntimeError) as exc:
        if ext == ".mov":
            raise
        _send_progress(None, f"Could not save as {ext} ({exc}); retrying as .mov")
        filename = os.path.splitext(filename)[0] + ".mov"
        path = _write(".mov")

    return path, filename


# ── Graph helpers ─────────────────────────────────────────────────────────────

def _mask_filename_from_prompt(unique_id, prompt, slot_name: str) -> str | None:
    """Walk the workflow graph to find the filename of the image connected to slot_name.

    ComfyUI stores links as [source_node_id, output_index] in the prompt dict.
    We follow the link from this node's slot back to the source node (LoadImage or
    Slapshot_Load_Mask) and read its 'image' widget value.
    """
    if not prompt or not unique_id:
        return None
    node_data = prompt.get(str(unique_id), {})
    link = node_data.get("inputs", {}).get(slot_name)
    if not isinstance(link, list) or len(link) < 1:
        return None
    source = prompt.get(str(link[0]), {})
    if source.get("class_type") not in ("LoadImage", "Slapshot_Load_Mask"):
        return None
    image_val = source.get("inputs", {}).get("image", "")
    name = os.path.basename(image_val) if isinstance(image_val, str) else ""
    if not _MASK_FILENAME_RE.match(name):
        raise ValueError(
            f"Mask '{name}' connected to '{slot_name}' does not follow "
            f"the required naming pattern — expected a 5-digit frame number like '00014.png'."
        )
    return name


# ── API helpers ───────────────────────────────────────────────────────────────

def _headers(api_key: str) -> dict:
    return {
        "x-api-key": api_key.strip(),
        "Content-Type": "application/json",
    }


def _cancel_backend_job(base_url: str, api_key: str, job_id: str, log_prefix: str) -> None:
    """Best-effort cancellation of a submitted backend job."""
    url = f"{base_url}/api/jobs/{job_id}"
    try:
        resp = requests.delete(url, headers=_headers(api_key), timeout=REQUEST_TIMEOUT)
    except requests.exceptions.RequestException as exc:
        print(f"[{log_prefix}] Failed to cancel job {job_id}: {exc}")
        return

    if resp.status_code in (200, 202, 204, 404):
        # 404 means it is already gone/finished; cancellation intent is satisfied.
        print(f"[{log_prefix}] Cancel request sent for job {job_id} (status {resp.status_code}).")
        return

    print(
        f"[{log_prefix}] Cancel request for job {job_id} returned "
        f"{resp.status_code}: {resp.text[:300]}"
    )


def _check_user_limit(api_key: str, video_frame_count: int | None, log_prefix: str) -> None:
    """Raises ValueError if the user's free-tier frame limit is exceeded."""
    limit_url = f"{BASE_URL}/api/user/limit"
    try:
        resp = requests.get(limit_url, headers=_headers(api_key), timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
    except requests.exceptions.HTTPError:
        code = resp.status_code
        if code in (401, 403):
            raise PermissionError(
                f"[{log_prefix}] Invalid or unauthorized API key ({code}). "
                "Check your SLAPSHOT_API_KEY in .env or config.ini."
            )
        print(f"[{log_prefix}] Could not check user limit ({code}): {resp.text[:200]} — skipping check.")
        return
    except Exception as exc:
        print(f"[{log_prefix}] Could not check user limit: {exc} — skipping check.")
        return

    data = resp.json()
    is_above_limit = data.get("is_above_limit", False)
    subscription_tier = data.get("subscription_tier", "")
    frames_inferenced = data.get("frames_inferenced") or 0

    FREE_TIER_LIMIT = 1000

    if is_above_limit:
        raise ValueError(
            "Free tier limit of 1000 frames has been reached. Please upgrade to keep using APIs."
        )

    if subscription_tier == "free_tier" and not is_above_limit:
        incoming = video_frame_count or 0
        if frames_inferenced + incoming >= FREE_TIER_LIMIT:
            raise ValueError(
                f"Failed to run workflow. Running this workflow will breach the free tier limit of 1000 frames, "
                f"already inferenced {frames_inferenced} frames. Please upgrade to keep using APIs."
            )


# ── Shared submit + poll ──────────────────────────────────────────────────────

def _submit_and_poll(api_key: str, video_key: str, service_payload: dict,
                     upload_id: str, unique_id, log_prefix: str) -> dict:
    """Submit a job and block until it completes. Returns the final result dict."""

    def progress(text: str):
        _send_progress(unique_id, text)

    interrupt_check = None
    try:
        from comfy import model_management as _model_management
        interrupt_check = getattr(_model_management, "throw_exception_if_processing_interrupted", None)
    except Exception:
        interrupt_check = None

    def _raise_if_interrupted_pre_submit() -> None:
        if interrupt_check is None:
            return
        try:
            interrupt_check()
        except BaseException:
            progress("Job cancelled.")
            raise

    submit_url = f"{BASE_URL}/api/jobs"
    payload = {
        "assets": [{"source_path": video_key, "services": [service_payload]}],
        "job_source": JOB_SOURCE,
    }
    
    _raise_if_interrupted_pre_submit()
    progress("Submitting job...")
    print(f"[{log_prefix}] Payload: {json.dumps(payload, indent=2)}")

    resp = None
    try:
        _raise_if_interrupted_pre_submit()
        resp = requests.post(submit_url, json=payload, headers=_headers(api_key),
                             timeout=REQUEST_TIMEOUT)
        print(f"[{log_prefix}] Submission response: {resp.status_code} {resp.text[:300]}")
        resp.raise_for_status()
    except requests.exceptions.HTTPError:
        code = resp.status_code
        if code == 401:
            raise PermissionError(f"[{log_prefix}] Invalid API key (401).")
        if code == 403:
            raise PermissionError(f"[{log_prefix}] API key lacks permission (403).")
        raise RuntimeError(f"[{log_prefix}] Job submission failed ({code}): {resp.text[:300]}")
    except requests.exceptions.ConnectionError:
        raise RuntimeError(f"[{log_prefix}] Cannot reach {BASE_URL} — check your network.")
    except requests.exceptions.Timeout:
        raise RuntimeError(f"[{log_prefix}] Job submission timed out.")

    submit_data = resp.json()
    job_id = submit_data.get("job_id")
    if not job_id:
        raise RuntimeError(f"[{log_prefix}] Unexpected response — no job_id: {resp.text[:300]}")
    print(f"[{log_prefix}] Job submitted. job_id={job_id}")

    submit_message = "Job submitted. Waiting for inference to start..."
    if submit_data.get("is_gpu_outage"):
        submit_message += "\n" + GPU_OUTAGE_MESSAGE
    progress(submit_message)

    status_url = f"{BASE_URL}/api/jobs/{job_id}"

    try:
        from comfy.utils import ProgressBar
        pbar = ProgressBar(100)
    except ImportError:
        pbar = None

    done_event = threading.Event()
    stop_event = threading.Event()
    result_box: dict = {}

    def _poll():
        poll_num = 0
        poll_start = time.monotonic()

        while True:
            if stop_event.wait(POLL_INTERVAL_SECONDS):
                return
            poll_num += 1

            if time.monotonic() - poll_start > MAX_POLL_SECONDS:
                result_box["error"] = RuntimeError(
                    f"[{log_prefix}] Job {job_id} did not complete within 10 hours "
                    f"({poll_num} polls). Giving up."
                )
                done_event.set()
                return

            try:
                poll_resp = requests.get(status_url, headers=_headers(api_key),
                                         timeout=REQUEST_TIMEOUT)
            except requests.exceptions.RequestException as e:
                print(f"[{log_prefix}] Network error on poll #{poll_num} (will retry): {e}")
                continue

            if poll_resp.status_code == 429:
                print(f"[{log_prefix}] Rate limited — backing off one extra minute...")
                time.sleep(60)
                continue

            try:
                poll_resp.raise_for_status()
            except requests.exceptions.HTTPError:
                code = poll_resp.status_code
                if code == 401:
                    result_box["error"] = PermissionError(f"[{log_prefix}] Invalid API key (401).")
                else:
                    result_box["error"] = RuntimeError(
                        f"[{log_prefix}] Status check failed ({code}): {poll_resp.text[:300]}"
                    )
                done_event.set()
                return

            data = poll_resp.json()
            percent       = data.get("percent_complete", 0)
            total         = data.get("total", 0)
            pending       = data.get("total_pending", 0)
            running       = data.get("total_running", 0)
            completed     = data.get("total_completed", 0)
            failed        = data.get("total_failed", 0)
            cancelled     = data.get("total_cancelled", 0)
            is_gpu_outage = data.get("is_gpu_outage", False)

            if pbar is not None:
                pbar.update_absolute(percent)

            status_message = f"Running inference... {percent}% complete"
            if is_gpu_outage:
                status_message += "\n" + GPU_OUTAGE_MESSAGE
            progress(status_message)

            if total > 0 and pending == 0 and running == 0:
                if completed == 0:
                    if cancelled > 0:
                        progress("Job cancelled.")
                    result_box["error"] = RuntimeError(
                        f"[{log_prefix}] Inference failed — "
                        f"{failed} failed, {cancelled} cancelled out of {total}."
                    )
                    done_event.set()
                    return

                result_box["value"] = {
                    "status": "complete" if completed == total else "partial",
                    "percent_complete": percent,
                    "job_id": job_id,
                }
                done_event.set()
                return

    t = threading.Thread(target=_poll, daemon=True)
    t.start()

    cancel_sent = False

    def _cancel_job_once() -> None:
        nonlocal cancel_sent
        if cancel_sent:
            return
        cancel_sent = True
        progress("Cancellation requested. Cancelling remote job...")
        _cancel_backend_job(BASE_URL, api_key, job_id, log_prefix)

    try:
        while not done_event.wait(timeout=5):
            if interrupt_check is not None:
                # ComfyUI raises here when the user cancels the run/job.
                interrupt_check()
    except BaseException:
        stop_event.set()
        _cancel_job_once()
        progress("Job cancelled.")
        raise
    finally:
        stop_event.set()

    if "error" in result_box:
        raise result_box["error"]

    progress("Inference completed ✓ Check your Email")
    print(f"[{log_prefix}] Done. job_id={job_id}")

    return result_box["value"]


# ── Node ──────────────────────────────────────────────────────────────────────

class SlapshotRotoscopingNode:
    CATEGORY = "Slapshot"
    FUNCTION = "run_rotoscoping_with_masks"
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    RETURN_NAMES = ()

    @classmethod
    def INPUT_TYPES(cls):
        optional = {f"mask_{i:02d}": ("IMAGE",) for i in range(10)}
        return {
            "required": {
                "video": ("VIDEO",),
            },
            "optional": optional,
            "hidden": {"unique_id": "UNIQUE_ID", "prompt": "PROMPT"},
        }

    def run_rotoscoping_with_masks(self, video, unique_id=None, prompt=None, **kwargs):
        api_key = _ENV_API_KEY
        if not api_key:
            raise PermissionError(
                "No API key configured. "
                "Set SLAPSHOT_API_KEY in your .env file or config.ini and restart ComfyUI."
            )

        def progress(text: str):
            _send_progress(unique_id, text)

        def _raise_if_interrupted_before_mask_upload() -> None:
            try:
                from comfy import model_management as _model_management
                interrupt_check = getattr(_model_management, "throw_exception_if_processing_interrupted", None)
            except Exception:
                interrupt_check = None
            if interrupt_check is None:
                return
            try:
                interrupt_check()
            except BaseException:
                progress("Job cancelled.")
                raise

        # Collect connected IMAGE tensors paired with their original filenames.
        # _mask_filename_from_prompt walks the workflow graph to find the filename
        # of the Load Image node connected to each slot (e.g. "00014.png" → frame 14).
        # Falls back to a sequential index when the filename cannot be determined.
        mask_inputs = []  # list of (tensor, frame_number, png_name)
        fallback_idx = 0
        for i in range(10):
            tensor = kwargs.get(f"mask_{i:02d}")
            if tensor is None:
                continue
            slot = f"mask_{i:02d}"
            fname = _mask_filename_from_prompt(unique_id, prompt, slot)
            if fname:
                frame_number = int(os.path.splitext(fname)[0])
                print(f"{slot} → filename '{fname}' (frame {frame_number})")
            else:
                frame_number = fallback_idx
                print(f"{slot} → no filename found, using fallback index {frame_number}")
            mask_inputs.append((tensor, frame_number, f"{frame_number:05d}.png"))
            fallback_idx += 1

        # ── Generate upload UUID (shared across video and all masks) ─────────
        upload_id = str(uuid.uuid4())
        print(f"Upload ID: {upload_id}")

        # ── Upload video ──────────────────────────────────────────────────────
        video_local, video_filename = _save_video_locally(video)
        video_key = None
        try:
            video_frame_count = _get_video_frame_count(video_local)
            print(f"Video frame count: {video_frame_count}")
            if not video_frame_count:
                raise ValueError(
                    f"Input video has no frames, Check input video."
                )
            if video_frame_count > 3500:
                raise ValueError(
                    f"Input video should not exceed 3500 frames "
                    f"(got {video_frame_count})."
                )
            for _, frame_number, png_name in mask_inputs:
                if frame_number >= video_frame_count:
                    raise ValueError(
                        f"Mask '{png_name}' targets frame "
                        f"{frame_number + 1} but the video only has "
                        f"{video_frame_count} frame(s). "
                        f"Valid range: 00000–{video_frame_count - 1:05d}.png."
                    )

            _check_user_limit(api_key, video_frame_count, "RotoscopingMasks")

            progress(f"Uploading video: {video_filename}...")
            upload_url, video_key = _get_presigned_upload_url(BASE_URL, api_key, upload_id, "video", video_filename)
            _upload_to_presigned_url(upload_url, video_local)
            progress("Video uploaded ✓")
        finally:
            try:
                os.unlink(video_local)
            except OSError:
                pass

        # ── Upload masks using original filenames ─────────────────────────────
        references = []
        total_masks = len(mask_inputs)
        for upload_num, (tensor, frame_number, png_name) in enumerate(mask_inputs, start=1):
            _raise_if_interrupted_before_mask_upload()
            frame = next(_iter_image_frames(tensor))
            local_path, _ = _save_mask_to_tempfile(frame, frame_number)
            try:
                progress(f"Uploading mask {upload_num}/{total_masks}: {png_name}...")
                upload_url, mask_key = _get_presigned_upload_url(BASE_URL, api_key, upload_id, "mask", png_name)
                _raise_if_interrupted_before_mask_upload()
                _upload_to_presigned_url(upload_url, local_path)
                references.append(mask_key)
            finally:
                try:
                    os.unlink(local_path)
                except OSError:
                    pass

        if total_masks:
            progress(f"All {total_masks} mask(s) uploaded ✓")

        # ── Submit job and poll ───────────────────────────────────────────────
        output_key = f"{S3_OUTPUT_PREFIX}/{upload_id}/output/"
        service: dict = {"type": "roto", "output_path": output_key}
        if references:
            service["references_path"] = references

        result = _submit_and_poll(api_key, video_key, service, upload_id, unique_id, "RotoscopingMasks")
        job_id = result["job_id"]

        return {
            "ui": {
                "text":     ["Inference completed ✓ Check your Email"],
                "job_id":   [job_id],
                "base_url": [BASE_URL],
            },
            "result": (),
        }

class SlapshotDepthMapNode:
    CATEGORY = "Slapshot"
    FUNCTION = "run_depth_map"
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    RETURN_NAMES = ()

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "export_type": (["JPG", "MOV"],),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    def run_depth_map(self, video, export_type="JPG", unique_id=None):
        api_key = _ENV_API_KEY
        if not api_key:
            raise PermissionError(
                "[DepthMap] No API key configured. "
                "Set SLAPSHOT_API_KEY in your .env file or config.ini and restart ComfyUI."
            )

        def progress(text: str):
            _send_progress(unique_id, text)

        upload_id = str(uuid.uuid4())
        print(f"[DepthMap] Upload ID: {upload_id}")

        video_local, video_filename = _save_video_locally(video)
        try:
            video_frame_count = _get_video_frame_count(video_local)
            print(f"[DepthMap] Video frame count: {video_frame_count}")
            if not video_frame_count:
                raise ValueError(
                    f"Input video has no frames, Check input video."
                )
            if video_frame_count > 3500:
                raise ValueError(
                    f"[DepthMap] Input video should not exceed 3500 frames "
                    f"(got {video_frame_count})."
                )
            _check_user_limit(api_key, video_frame_count, "DepthMap")

            progress(f"Uploading video: {video_filename}...")
            upload_url, video_key = _get_presigned_upload_url(
                BASE_URL, api_key, upload_id, "video", video_filename
            )
            _upload_to_presigned_url(upload_url, video_local)
            progress("Video uploaded ✓")
        finally:
            try:
                os.unlink(video_local)
            except OSError:
                pass

        export_type_clean = export_type.strip().upper()
        if export_type_clean not in ("JPG", "MOV"):
            export_type_clean = "JPG"

        output_key = f"{S3_OUTPUT_PREFIX}/{upload_id}/output/"
        service = {"type": "depth_map", "output_path": output_key, "export_type": export_type_clean.lower()}

        result = _submit_and_poll(api_key, video_key, service, upload_id, unique_id, "DepthMap")
        job_id = result["job_id"]

        return {
            "ui": {
                "text":     ["Inference completed ✓ Check your Email"],
                "job_id":   [job_id],
                "base_url": [BASE_URL],
            },
            "result": (),
        }


class SlapshotTrackingNode:
    CATEGORY = "Slapshot"
    FUNCTION = "run_tracking"
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    RETURN_NAMES = ()

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
            },
            "optional": {
                "working_fps":              ("STRING", {"default": "", "multiline": False, "placeholder": "e.g. 23.98"}),
                "lens":                     ("STRING", {"default": "", "multiline": False, "placeholder": "focal length in mm"}),
                "fix_focal_length":         (["False", "True"],),   # False = Floating, True = Fixed
                "sensor_width":             ("STRING", {"default": "", "multiline": False, "placeholder": "sensor width in mm"}),
                "sensor_height":            ("STRING", {"default": "", "multiline": False, "placeholder": "sensor height in mm"}),
                "fix_sensor_size":          (["True", "False"],),    # True = Fixed (default), False = Floating
                "estimated_closest_point":  ("STRING", {"default": "", "multiline": False, "placeholder": "closest depth in m"}),
                "estimated_farthest_point": ("STRING", {"default": "", "multiline": False, "placeholder": "farthest depth in m"}),
                "calculate_distortion":     (["False", "True"],),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    def run_tracking(self, video,
                     working_fps="",
                     lens="", fix_focal_length="False",
                     sensor_width="", sensor_height="", fix_sensor_size="True",
                     estimated_closest_point="", estimated_farthest_point="",
                     calculate_distortion="False",
                     unique_id=None):
        api_key = _ENV_API_KEY
        if not api_key:
            raise PermissionError(
                "[Tracking] No API key configured. "
                "Set SLAPSHOT_API_KEY in your .env file or config.ini and restart ComfyUI."
            )

        def _parse_float(val, name):
            v = (val or "").strip()
            if not v:
                return None
            try:
                return float(v)
            except ValueError:
                raise ValueError(f"[Tracking] {name} must be a number, got: {v!r}")

        metadata = {}

        fps_val = _parse_float(working_fps, "working_fps")
        if fps_val is not None:
            metadata["working_fps"] = fps_val

        lens_val = _parse_float(lens, "lens")
        if lens_val is not None:
            metadata["lens"] = lens_val
            metadata["fix_focal_length"] = fix_focal_length

        sw = _parse_float(sensor_width, "sensor_width")
        sh = _parse_float(sensor_height, "sensor_height")
        if sw is not None or sh is not None:
            if sw is None or sh is None:
                raise ValueError("[Tracking] sensor_width and sensor_height must both be provided together.")
            metadata["sensor_width"] = sw
            metadata["sensor_height"] = sh
            metadata["fix_sensor_size"] = fix_sensor_size

        cp = _parse_float(estimated_closest_point, "estimated_closest_point")
        if cp is not None:
            metadata["estimated_closest_point"] = cp

        fp = _parse_float(estimated_farthest_point, "estimated_farthest_point")
        if fp is not None:
            metadata["estimated_farthest_point"] = fp

        metadata["calculate_distortion"] = calculate_distortion

        def progress(text: str):
            _send_progress(unique_id, text)

        upload_id = str(uuid.uuid4())
        print(f"[Tracking] Upload ID: {upload_id}")

        video_local, video_filename = _save_video_locally(video)
        try:
            video_frame_count = _get_video_frame_count(video_local)
            print(f"[Tracking] Video frame count: {video_frame_count}")
            if not video_frame_count:
                raise ValueError(
                    f"Input video has no frames, Check input video."
                )
            if video_frame_count > 3500:
                raise ValueError(
                    f"[Tracking] Input video should not exceed 3500 frames "
                    f"(got {video_frame_count})."
                )
            _check_user_limit(api_key, video_frame_count, "Tracking")

            progress(f"Uploading video: {video_filename}...")
            upload_url, video_key = _get_presigned_upload_url(
                BASE_URL, api_key, upload_id, "video", video_filename
            )
            _upload_to_presigned_url(upload_url, video_local)
            progress("Video uploaded ✓")
        finally:
            try:
                os.unlink(video_local)
            except OSError:
                pass

        output_key = f"{S3_OUTPUT_PREFIX}/{upload_id}/output/"
        service: dict = {"type": "tracking", "output_path": output_key}
        if metadata is not None:
            service["metadata"] = metadata

        result = _submit_and_poll(api_key, video_key, service, upload_id, unique_id, "Tracking")
        job_id = result["job_id"]

        return {
            "ui": {
                "text":     ["Inference completed ✓ Check your Email"],
                "job_id":   [job_id],
                "base_url": [BASE_URL],
            },
            "result": (),
        }


class SlapshotMotionVectorsNode:
    CATEGORY = "Slapshot"
    FUNCTION = "run_motion_vectors"
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    RETURN_NAMES = ()

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
            },
            "optional": {
                "mask": ("IMAGE",),
            },
            "hidden": {"unique_id": "UNIQUE_ID", "prompt": "PROMPT"},
        }

    def run_motion_vectors(self, video, mask=None, unique_id=None, prompt=None):
        api_key = _ENV_API_KEY
        if not api_key:
            raise PermissionError(
                "[MotionVectors] No API key configured. "
                "Set SLAPSHOT_API_KEY in your .env file or config.ini and restart ComfyUI."
            )

        has_mask = mask is not None

        # ── Validate ROI mask filename before any upload ───────────────────────
        # Keyframe is derived from the mask filename: 00018.png → keyframe 19.
        png_name = None
        kf = None
        if has_mask:
            png_name = _mask_filename_from_prompt(unique_id, prompt, "mask")
            if png_name is None:
                raise ValueError(
                    "[MotionVectors] Could not determine the ROI mask filename. "
                    "Connect the mask from a Load Image node whose file is named "
                    "with a 5-digit frame number, e.g. '00018.png'."
                )
            mask_frame = int(os.path.splitext(png_name)[0])
            kf = mask_frame + 1
            print(f"[MotionVectors] ROI mask validated: {png_name} → keyframe={kf}")

        def progress(text: str):
            _send_progress(unique_id, text)

        def _raise_if_interrupted_before_mask_upload() -> None:
            try:
                from comfy import model_management as _model_management
                interrupt_check = getattr(_model_management, "throw_exception_if_processing_interrupted", None)
            except Exception:
                interrupt_check = None
            if interrupt_check is None:
                return
            try:
                interrupt_check()
            except BaseException:
                progress("Job cancelled.")
                raise

        upload_id = str(uuid.uuid4())
        print(f"[MotionVectors] Upload ID: {upload_id}")

        # ── Upload video ──────────────────────────────────────────────────────
        video_local, video_filename = _save_video_locally(video)
        video_key = None
        try:
            video_frame_count = _get_video_frame_count(video_local)
            print(f"[MotionVectors] Video frame count: {video_frame_count}")
            if not video_frame_count:
                raise ValueError(
                    f"Input video has no frames, Check input video."
                )
            if video_frame_count > 3500:
                raise ValueError(
                    f"[MotionVectors] Input video should not exceed 3500 frames "
                    f"(got {video_frame_count})."
                )
            if has_mask and kf >= video_frame_count:
                raise ValueError(
                    f"[MotionVectors] Mask '{png_name}' targets frame "
                    f"{kf} but the video only has "
                    f"{video_frame_count} frame(s). "
                    f"Valid range: 00000–{video_frame_count - 1:05d}.png."
                )
            _check_user_limit(api_key, video_frame_count, "MotionVectors")

            progress(f"Uploading video: {video_filename}...")
            upload_url, video_key = _get_presigned_upload_url(
                BASE_URL, api_key, upload_id, "video", video_filename
            )
            _upload_to_presigned_url(upload_url, video_local)
            progress("Video uploaded ✓")
        finally:
            try:
                os.unlink(video_local)
            except OSError:
                pass

        # ── Upload ROI mask if provided ───────────────────────────────────────
        roi_metadata = None
        if has_mask:
            _raise_if_interrupted_before_mask_upload()
            frame = next(_iter_image_frames(mask))

            import numpy as np
            from PIL import Image as _Image
            arr = frame.detach().cpu().numpy() if hasattr(frame, "detach") else np.asarray(frame)
            arr = (arr.clip(0.0, 1.0) * 255.0).astype("uint8")
            if arr.ndim == 2:
                img = _Image.fromarray(arr, mode="L").convert("RGB")
            elif arr.shape[-1] == 4:
                img = _Image.fromarray(arr, mode="RGBA").convert("RGB")
            else:
                img = _Image.fromarray(arr, mode="RGB")

            fd, local_path = tempfile.mkstemp(suffix=f"_{png_name}", prefix="slapshot_roi_")
            print(f"[MotionVectors] ROI mask: {png_name}, keyframe in metadata: {kf}")
            os.close(fd)
            img.save(local_path)

            try:
                progress(f"Uploading ROI mask: {png_name}...")
                upload_url, mask_key = _get_presigned_upload_url(
                    BASE_URL, api_key, upload_id, "mask", png_name
                )
                _raise_if_interrupted_before_mask_upload()
                _upload_to_presigned_url(upload_url, local_path)
                roi_metadata = {"roi_mask_path": mask_key, "keyframe": kf}
                progress("ROI mask uploaded ✓")
            finally:
                try:
                    os.unlink(local_path)
                except OSError:
                    pass

        output_key = f"{S3_OUTPUT_PREFIX}/{upload_id}/output/"
        service: dict = {"type": "smart_vectors", "output_path": output_key}
        if roi_metadata is not None:
            service["metadata"] = roi_metadata

        result = _submit_and_poll(api_key, video_key, service, upload_id, unique_id, "MotionVectors")
        job_id = result["job_id"]

        return {
            "ui": {
                "text":     ["Inference completed ✓ Check your Email"],
                "job_id":   [job_id],
                "base_url": [BASE_URL],
            },
            "result": (),
        }


# ── Registration ──────────────────────────────────────────────────────────────

NODE_CLASS_MAPPINGS = {
    "Slapshot_Rotoscoping":    SlapshotRotoscopingNode,
    "Slapshot_Depth_Map":      SlapshotDepthMapNode,
    "Slapshot_Tracking":       SlapshotTrackingNode,
    "Slapshot_Motion_Vectors":  SlapshotMotionVectorsNode,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "Slapshot_Rotoscoping":    "Slapshot — Rotoscoping",
    "Slapshot_Depth_Map":      "Slapshot — Depth Map",
    "Slapshot_Tracking":       "Slapshot — Tracking",
    "Slapshot_Motion_Vectors":  "Slapshot — Motion Vectors",
}
