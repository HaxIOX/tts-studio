"""
语音工具后端服务
- 文本转语音 (edge-tts)
- MP3转PCM (ffmpeg)
- 可设置采样率
"""

import asyncio
import subprocess
import tempfile
import os
from pathlib import Path
from typing import Optional

from flask import Flask, request, jsonify, send_file, send_from_directory
from flask_cors import CORS
import edge_tts

app = Flask(__name__, static_folder=".", static_url_path="")
CORS(app)

# 常用中文语音列表
VOICE_PRESETS: list[dict[str, str]] = [
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 (女声-温柔)"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 (女声-活泼)"},
    {"id": "zh-CN-YunjianNeural", "name": "云健 (男声-阳刚)"},
    {"id": "zh-CN-YunxiNeural", "name": "云希 (男声-温和)"},
    {"id": "zh-CN-YunxiaNeural", "name": "云夏 (男声-少年)"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬 (男声-新闻)"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北 (东北话)"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮 (陕西话)"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "晓臻 (台湾女声)"},
    {"id": "zh-TW-YunJheNeural", "name": "云哲 (台湾男声)"},
    {"id": "zh-HK-HiuGaaiNeural", "name": "晓佳 (粤语女声)"},
    {"id": "zh-HK-WanLungNeural", "name": "云龙 (粤语男声)"},
]

# 采样率选项
SAMPLE_RATES: list[dict[str, int | str]] = [
    {"value": 48000, "label": "48000 Hz (DVD)"},
    {"value": 44100, "label": "44100 Hz (CD)"},
    {"value": 22050, "label": "22050 Hz (Radio)"},
    {"value": 16000, "label": "16000 Hz (VoIP)"},
    {"value": 8000, "label": "8000 Hz (Phone)"},
]


@app.route("/")
def index() -> str:
    """返回前端页面"""
    return send_from_directory(".", "index.html")


@app.route("/api/voices", methods=["GET"])
def get_voices() -> tuple:
    """获取可用语音列表"""
    return jsonify({"voices": VOICE_PRESETS, "sampleRates": SAMPLE_RATES})


@app.route("/api/tts", methods=["POST"])
def text_to_speech() -> tuple:
    """
    文本转语音 API
    请求体:
        text: 要转换的文本
        voice: 语音ID (可选，默认 zh-CN-XiaoxiaoNeural)
        rate: 语速调整 (可选，如 "+20%" 或 "-10%")
        sample_rate: 输出采样率 (可选，默认 24000)
        format: 输出格式 mp3/pcm (可选，默认 mp3)
    """
    data = request.get_json()
    if not data:
        return jsonify({"error": "请提供JSON数据"}), 400

    text: str = data.get("text", "").strip()
    if not text:
        return jsonify({"error": "请提供文本内容"}), 400

    voice: str = data.get("voice", "zh-CN-XiaoxiaoNeural")
    rate: str = data.get("rate", "+0%")
    sample_rate: int = int(data.get("sample_rate", 24000))
    output_format: str = data.get("format", "mp3").lower()

    try:
        # 使用 edge-tts 生成音频
        mp3_data = asyncio.run(generate_tts(text, voice, rate))

        if output_format == "pcm":
            # 转换为 PCM
            pcm_data = convert_to_pcm(mp3_data, sample_rate)
            return send_file(
                pcm_data,
                mimetype="application/octet-stream",
                as_attachment=True,
                download_name=f"output_{sample_rate}hz.pcm"
            )
        else:
            # 如果需要重采样 MP3
            if sample_rate != 24000:
                mp3_data = resample_audio(mp3_data, sample_rate, "mp3")

            return send_file(
                mp3_data,
                mimetype="audio/mpeg",
                as_attachment=True,
                download_name=f"output_{sample_rate}hz.mp3"
            )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/convert", methods=["POST"])
def convert_audio() -> tuple:
    """
    音频格式转换 API (MP3 -> PCM)
    请求体:
        file: 上传的MP3文件
        sample_rate: 目标采样率
    """
    if "file" not in request.files:
        return jsonify({"error": "请上传文件"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "文件名为空"}), 400

    sample_rate: int = int(request.form.get("sample_rate", 16000))

    try:
        # 保存上传的文件到临时目录
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp_input:
            file.save(tmp_input.name)
            input_path = tmp_input.name

        # 转换为 PCM
        output_path = input_path.replace(".mp3", ".pcm")

        cmd = [
            "ffmpeg", "-y",
            "-i", input_path,
            "-f", "s16le",
            "-acodec", "pcm_s16le",
            "-ar", str(sample_rate),
            "-ac", "1",
            output_path
        ]

        subprocess.run(cmd, check=True, capture_output=True)

        # 读取输出文件
        with open(output_path, "rb") as f:
            pcm_data = f.read()

        # 清理临时文件
        os.unlink(input_path)
        os.unlink(output_path)

        # 创建临时文件返回
        tmp_output = tempfile.NamedTemporaryFile(delete=False, suffix=".pcm")
        tmp_output.write(pcm_data)
        tmp_output.close()

        return send_file(
            tmp_output.name,
            mimetype="application/octet-stream",
            as_attachment=True,
            download_name=f"converted_{sample_rate}hz.pcm"
        )

    except subprocess.CalledProcessError as e:
        return jsonify({"error": f"FFmpeg转换失败: {e.stderr.decode()}"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


async def generate_tts(text: str, voice: str, rate: str) -> str:
    """使用 edge-tts 生成语音"""
    communicate = edge_tts.Communicate(text, voice, rate=rate)

    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
        await communicate.save(tmp.name)
        return tmp.name


def convert_to_pcm(input_path: str, sample_rate: int) -> str:
    """使用 ffmpeg 将音频转换为 PCM"""
    output_path = input_path.replace(".mp3", ".pcm")

    cmd = [
        "ffmpeg", "-y",
        "-i", input_path,
        "-f", "s16le",
        "-acodec", "pcm_s16le",
        "-ar", str(sample_rate),
        "-ac", "1",  # 单声道
        output_path
    ]

    subprocess.run(cmd, check=True, capture_output=True)

    # 清理输入文件
    os.unlink(input_path)

    return output_path


def resample_audio(input_path: str, sample_rate: int, output_format: str) -> str:
    """使用 ffmpeg 重采样音频"""
    output_path = input_path.replace(".mp3", f"_resampled.{output_format}")

    cmd = [
        "ffmpeg", "-y",
        "-i", input_path,
        "-ar", str(sample_rate),
        output_path
    ]

    subprocess.run(cmd, check=True, capture_output=True)

    # 清理输入文件
    os.unlink(input_path)

    return output_path


if __name__ == "__main__":
    print("=" * 50)
    print("语音工具服务已启动")
    print("请在浏览器访问: http://localhost:5000")
    print("=" * 50)
    app.run(host="0.0.0.0", port=5000, debug=True)
