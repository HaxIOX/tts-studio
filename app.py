"""
Voice utility backend service.
- Text-to-speech (edge-tts)
- MP3 to PCM (ffmpeg)
- Configurable sample rates
"""

import asyncio
import os
import re
import subprocess
import tempfile
import time
import zipfile
from io import BytesIO

import edge_tts
from flask import Flask, jsonify, request, send_file, send_from_directory
from flask_cors import CORS
from werkzeug.exceptions import RequestEntityTooLarge

app = Flask(__name__, static_folder=".", static_url_path="")

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "20"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_UPLOAD_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}

app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

ALLOWED_ORIGIN = os.getenv("VOICE_APP_ORIGIN")
if ALLOWED_ORIGIN:
    CORS(app, resources={r"/api/*": {"origins": [ALLOWED_ORIGIN]}})
else:
    CORS(app, resources={r"/api/*": {"origins": "*"}})

VOICE_PRESETS: list[dict[str, str]] = [
    {"id": "zh-CN-XiaoxiaoNeural", "name": "Xiaoxiao (Female - Soft)"},
    {"id": "zh-CN-XiaoyiNeural", "name": "Xiaoyi (Female - Lively)"},
    {"id": "zh-CN-YunjianNeural", "name": "Yunjian (Male - Firm)"},
    {"id": "zh-CN-YunxiNeural", "name": "Yunxi (Male - Warm)"},
    {"id": "zh-CN-YunxiaNeural", "name": "Yunxia (Male - Youthful)"},
    {"id": "zh-CN-YunyangNeural", "name": "Yunyang (Male - News)"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "Xiaobei (Northeastern)"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "Xiaoni (Shaanxi)"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "HsiaoChen (Taiwan Female)"},
    {"id": "zh-TW-YunJheNeural", "name": "YunJhe (Taiwan Male)"},
    {"id": "zh-HK-HiuGaaiNeural", "name": "HiuGaai (Cantonese Female)"},
    {"id": "zh-HK-WanLungNeural", "name": "WanLung (Cantonese Male)"},
]

SAMPLE_RATES: list[dict[str, int | str]] = [
    {"value": 48000, "label": "48000 Hz (DVD)"},
    {"value": 44100, "label": "44100 Hz (CD)"},
    {"value": 32000, "label": "32000 Hz (Mid Hi-Fi)"},
    {"value": 22050, "label": "22050 Hz (Radio)"},
    {"value": 24000, "label": "24000 Hz (Default)"},
    {"value": 16000, "label": "16000 Hz (VoIP)"},
    {"value": 12000, "label": "12000 Hz (Low BW)"},
    {"value": 8000, "label": "8000 Hz (Phone)"},
]

ALLOWED_SAMPLE_RATES = {item["value"] for item in SAMPLE_RATES}
DEFAULT_SAMPLE_RATE = 24000
MAX_FFMPEG_SECONDS = int(os.getenv("FFMPEG_TIMEOUT_SECONDS", "30"))
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
MAX_BATCH_TTS_LINES = int(os.getenv("MAX_BATCH_TTS_LINES", "200"))
MAX_BATCH_TEXT_CHARS = int(os.getenv("MAX_BATCH_TEXT_CHARS", "500"))


def is_allowed_upload(file_storage) -> bool:
    filename = (file_storage.filename or "").lower()
    extension = os.path.splitext(filename)[1]
    if extension not in ALLOWED_UPLOAD_EXTENSIONS:
        return False

    content_type = (file_storage.mimetype or "").lower()
    return content_type.startswith("audio/")


def parse_sample_rate(raw_value: object, default: int) -> int:
    if raw_value is None:
        return default

    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("sample_rate must be an integer") from exc

    if value not in ALLOWED_SAMPLE_RATES:
        raise ValueError(f"unsupported sample_rate: {value}")

    return value


def split_batch_text_block(raw_text: str) -> list[str]:
    by_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if len(by_lines) > 1:
        return by_lines

    # 兼容用户把多句写在同一行，用中文/英文句号与分号切分
    by_punctuation = [
        line.strip()
        for line in re.findall(r"[^。！？!?；;]+[。！？!?；;]?", raw_text.strip())
        if line.strip()
    ]
    return by_punctuation


def parse_batch_texts(raw_texts: object) -> list[str]:
    lines: list[str] = []

    if isinstance(raw_texts, list):
        for item in raw_texts:
            lines.extend(split_batch_text_block(str(item)))
    elif isinstance(raw_texts, str):
        lines = split_batch_text_block(raw_texts)
    else:
        raise ValueError("texts must be an array or string")

    normalized_lines: list[str] = []
    for line in lines:
        item = line.strip()
        if not item:
            continue

        if len(item) > MAX_BATCH_TEXT_CHARS:
            raise ValueError(f"each line must be <= {MAX_BATCH_TEXT_CHARS} chars")

        normalized_lines.append(item)

    if not normalized_lines:
        raise ValueError("texts cannot be empty")

    if len(normalized_lines) > MAX_BATCH_TTS_LINES:
        raise ValueError(f"too many lines, max {MAX_BATCH_TTS_LINES}")

    return normalized_lines


def parse_batch_items(raw_items: object) -> list[dict[str, str]]:
    if not isinstance(raw_items, list):
        raise ValueError("items must be an array")

    parsed: list[dict[str, str]] = []
    for item in raw_items:
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()
            name = str(item.get("name", "")).strip()
        else:
            text = str(item).strip()
            name = ""

        if not text:
            continue

        if len(text) > MAX_BATCH_TEXT_CHARS:
            raise ValueError(f"each line must be <= {MAX_BATCH_TEXT_CHARS} chars")

        parsed.append({"name": name, "text": text})

    if not parsed:
        raise ValueError("items cannot be empty")

    if len(parsed) > MAX_BATCH_TTS_LINES:
        raise ValueError(f"too many lines, max {MAX_BATCH_TTS_LINES}")

    return parsed


def build_pcm_filename(name: str, index: int, used_names: set[str]) -> str:
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name or "").strip()
    base = re.sub(r"\s+", "_", base).strip("._- ")
    base = base[:64].strip("._- ")
    if not base:
        base = f"{index:03d}"

    candidate = base
    suffix = 2
    while candidate.lower() in used_names:
        candidate = f"{base}_{suffix}"
        suffix += 1

    used_names.add(candidate.lower())
    return f"{candidate}.pcm"


def cleanup_paths(*paths: str | None) -> None:
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def read_binary(path: str) -> bytes:
    with open(path, "rb") as file:
        return file.read()


def send_bytes(data: bytes, mimetype: str, filename: str):
    return send_file(
        BytesIO(data),
        mimetype=mimetype,
        as_attachment=True,
        download_name=filename,
    )


def ffmpeg_to_file(input_path: str, output_path: str, args: list[str]) -> None:
    cmd = [FFMPEG_BIN, "-y", "-i", input_path, *args, output_path]

    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            timeout=MAX_FFMPEG_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg timed out, please try a shorter file") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or b"").decode(errors="ignore").strip()
        raise RuntimeError(f"ffmpeg conversion failed: {stderr or 'unknown error'}") from exc



@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(_: RequestEntityTooLarge):
    return jsonify({"error": f"file too large, max {MAX_UPLOAD_MB}MB"}), 413


@app.route("/")
def index() -> str:
    return send_from_directory(".", "index.html")


@app.route("/api/voices", methods=["GET"])
def get_voices() -> tuple:
    return jsonify({"voices": VOICE_PRESETS, "sampleRates": SAMPLE_RATES})


@app.route("/api/tts", methods=["POST"])
def text_to_speech() -> tuple:
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "JSON body is required"}), 400

    text = str(data.get("text", "")).strip()
    if not text:
        return jsonify({"error": "text is required"}), 400

    output_format = str(data.get("format", "mp3")).lower()
    if output_format not in {"mp3", "pcm"}:
        return jsonify({"error": "format must be mp3 or pcm"}), 400

    try:
        sample_rate = parse_sample_rate(data.get("sample_rate"), DEFAULT_SAMPLE_RATE)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    voice = str(data.get("voice", "zh-CN-XiaoxiaoNeural"))
    rate = str(data.get("rate", "+0%"))

    source_mp3_path = None
    converted_path = None

    try:
        source_mp3_path = asyncio.run(generate_tts(text, voice, rate))

        if output_format == "pcm":
            converted_path = f"{source_mp3_path}.pcm"
            convert_to_pcm(source_mp3_path, converted_path, sample_rate)
            return send_bytes(
                read_binary(converted_path),
                "application/octet-stream",
                f"output_{sample_rate}hz.pcm",
            )

        if sample_rate != DEFAULT_SAMPLE_RATE:
            converted_path = f"{source_mp3_path}_{sample_rate}.mp3"
            resample_mp3(source_mp3_path, converted_path, sample_rate)
            target_path = converted_path
        else:
            target_path = source_mp3_path

        return send_bytes(
            read_binary(target_path),
            "audio/mpeg",
            f"output_{sample_rate}hz.mp3",
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        cleanup_paths(source_mp3_path, converted_path)


@app.route("/api/convert", methods=["POST"])
def convert_audio() -> tuple:
    if "file" not in request.files:
        return jsonify({"error": "file is required"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "filename is empty"}), 400

    if not is_allowed_upload(file):
        allowed_ext = ", ".join(sorted(ALLOWED_UPLOAD_EXTENSIONS))
        return jsonify({"error": f"unsupported file type, allowed: {allowed_ext}"}), 400

    try:
        sample_rate = parse_sample_rate(request.form.get("sample_rate"), 16000)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    input_path = None
    output_path = None

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp_input:
            file.save(tmp_input.name)
            input_path = tmp_input.name

        output_path = f"{input_path}.pcm"
        convert_to_pcm(input_path, output_path, sample_rate)

        return send_bytes(
            read_binary(output_path),
            "application/octet-stream",
            f"converted_{sample_rate}hz.pcm",
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        cleanup_paths(input_path, output_path)


@app.route("/api/tts/batch-pcm", methods=["POST"])
def text_to_speech_batch_pcm() -> tuple:
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "JSON body is required"}), 400

    try:
        if data.get("items") is not None:
            batch_items = parse_batch_items(data.get("items"))
        else:
            texts = parse_batch_texts(data.get("texts"))
            batch_items = [{"name": "", "text": text} for text in texts]
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    try:
        sample_rate = parse_sample_rate(data.get("sample_rate"), DEFAULT_SAMPLE_RATE)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    voice = str(data.get("voice", "zh-CN-XiaoxiaoNeural"))
    rate = str(data.get("rate", "+0%"))

    archive_buffer = BytesIO()

    try:
        with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            manifest_lines: list[str] = []
            used_names: set[str] = set()

            for index, item in enumerate(batch_items, start=1):
                text = item["text"]
                source_mp3_path = None
                pcm_path = None
                try:
                    source_mp3_path = generate_tts_with_retry(text, voice, rate)
                    pcm_path = f"{source_mp3_path}.pcm"
                    convert_to_pcm(source_mp3_path, pcm_path, sample_rate)

                    pcm_filename = build_pcm_filename(item.get("name", ""), index, used_names)
                    archive.writestr(pcm_filename, read_binary(pcm_path))
                    manifest_lines.append(f"{pcm_filename}\t{text}")
                except Exception as exc:
                    raise RuntimeError(f"line {index} failed: {exc}") from exc
                finally:
                    cleanup_paths(source_mp3_path, pcm_path)

            archive.writestr("manifest.txt", "\n".join(manifest_lines))

        archive_buffer.seek(0)
        return send_file(
            archive_buffer,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"tts_batch_{sample_rate}hz.zip",
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


async def generate_tts(text: str, voice: str, rate: str) -> str:
    communicate = edge_tts.Communicate(text, voice, rate=rate)

    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as temp_file:
        output_path = temp_file.name

    await communicate.save(output_path)
    return output_path


def generate_tts_with_retry(text: str, voice: str, rate: str, retries: int = 2) -> str:
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return asyncio.run(generate_tts(text, voice, rate))
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.5 * attempt)

    assert last_exc is not None
    raise last_exc


def convert_to_pcm(input_path: str, output_path: str, sample_rate: int) -> None:
    ffmpeg_to_file(
        input_path,
        output_path,
        ["-f", "s16le", "-acodec", "pcm_s16le", "-ar", str(sample_rate), "-ac", "1"],
    )


def resample_mp3(input_path: str, output_path: str, sample_rate: int) -> None:
    ffmpeg_to_file(input_path, output_path, ["-ar", str(sample_rate)])


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "0") == "1"

    print("=" * 50)
    print("Voice utility service started")
    print(f"Open in browser: http://localhost:{port}")
    print("=" * 50)

    app.run(host="0.0.0.0", port=port, debug=debug)
