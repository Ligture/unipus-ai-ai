import json
import yaml
import subprocess
import tempfile

from fastapi import FastAPI, File, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse
import shutil
import os
import uvicorn
import requests
from media_download import download_media
from transcript_cache import TranscriptCache, TranscriptionService, config_version
import random
from pydantic import BaseModel
import uuid
import re
import httpx
import logging
import math
import wave
from datetime import datetime
from pathlib import Path

from openai import OpenAI


# === 加载配置 ===
def load_config():
    # 优先读取 yaml，其次 json
    for filename in ['config.yaml', 'config.yml', 'config.json']:
        if os.path.exists(filename):
            try:
                with open(filename, 'r', encoding='utf-8') as f:
                    if filename.endswith('.yaml') or filename.endswith('.yml'):
                        return yaml.safe_load(f) or {}
                    else:
                        return json.load(f)
            except Exception as e:
                print(f"读取 {filename} 失败: {e}")
    return {}

config = load_config()

# === 日志级别映射 ===
LOG_LEVELS = {
    'DEBUG': logging.DEBUG,
    'INFO': logging.INFO,
    'WARNING': logging.WARNING,
    'ERROR': logging.ERROR,
    'CRITICAL': logging.CRITICAL,
}

def parse_log_level(level_str, default=logging.INFO):
    return LOG_LEVELS.get(level_str.upper(), default)

# === 日志系统配置 ===
LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

log_filename = os.path.join(LOG_DIR, f"api_{datetime.now().strftime('%Y%m%d')}.log")

log_formatter = logging.Formatter(
    '%(asctime)s | %(levelname)-8s | %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# 文件处理器 - 始终记录DEBUG级别
file_handler = logging.FileHandler(log_filename, encoding='utf-8')
file_handler.setFormatter(log_formatter)
file_handler.setLevel(logging.DEBUG)

# 控制台处理器 - 从config读取级别
console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
console_log_level = parse_log_level(config.get('log_level_console', 'INFO'))
console_handler.setLevel(console_log_level)

# 主logger
file_log_level = parse_log_level(config.get('log_level', 'INFO'))
logger = logging.getLogger("unipus-api")
logger.setLevel(min(file_log_level, console_log_level))
logger.addHandler(file_handler)
logger.addHandler(console_handler)

# LLM专用日志
llm_log_filename = os.path.join(LOG_DIR, f"llm_{datetime.now().strftime('%Y%m%d')}.log")
llm_formatter = logging.Formatter('%(asctime)s\n%(message)s\n', datefmt='%Y-%m-%d %H:%M:%S')
llm_file_handler = logging.FileHandler(llm_log_filename, encoding='utf-8')
llm_file_handler.setFormatter(llm_formatter)
llm_logger = logging.getLogger("unipus-llm")
llm_logger.setLevel(logging.DEBUG)
llm_logger.addHandler(llm_file_handler)

logger.info("=" * 60)
logger.info("Unipus API 服务启动")
logger.info(f"日志文件: {log_filename}")
logger.info(f"LLM日志: {llm_log_filename}")
logger.info(f"日志级别 - 文件: {config.get('log_level', 'INFO')} | 终端: {config.get('log_level_console', 'INFO')}")


app = FastAPI()

# === CORS 跨域支持 ===
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Transcript-Cache"],
)

# === Endpoint 配置 ===
_DEFAULT_ENDPOINTS = {
    "transcribe": "/api/transcribe/audio",
    "video": "/api/transcribe/video",
    "llm": "/api/llm/answer",
    "text": "/api/llm/text",
    "tts": "/api/tts/generate",
    "audio_files": "/api/audio",
}

@app.get("/api/config/endpoints")
async def get_endpoints():
    """返回所有 endpoint 路径配置，支持 config.yaml 中的 endpoints 字段覆盖"""
    custom = config.get('endpoints', {})
    merged = {**_DEFAULT_ENDPOINTS, **custom}
    return {**merged, "transcription_cache": {
        "version": transcription_service.version,
        "enabled": transcription_service.cache.enabled,
    }}


# 加载代理配置
proxy_config = config.get('proxy', {'enabled': False})
logger.info(f"代理配置: enabled={proxy_config.get('enabled')}")

def is_proxy_enabled(scope):
    """独立开关优先，未配置时兼容旧的 enabled 字段。"""
    return bool(proxy_config.get(f'{scope}_enabled', proxy_config.get('enabled', False)))

proxy_scopes = ('llm', 'media', 'tts', 'asr')
logger.info("代理开关: %s", ", ".join(f"{scope}={is_proxy_enabled(scope)}" for scope in proxy_scopes))

# 清除系统代理环境变量，防止自动读取系统代理
for key in ['HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY', 'all_proxy', 'NO_PROXY', 'no_proxy']:
    os.environ.pop(key, None)

# 如果未启用代理，设置空的环境变量强制禁用
if not any(is_proxy_enabled(scope) for scope in proxy_scopes):
    os.environ['NO_PROXY'] = '*'
    os.environ['no_proxy'] = '*'
    logger.info("代理已禁用，使用直连模式")
else:
    logger.info(f"代理已启用: http={proxy_config.get('http')}, https={proxy_config.get('https')}")

# 创建httpx客户端（支持代理配置）
def create_http_client(scope='llm'):
    if is_proxy_enabled(scope):
        http_proxy = proxy_config.get('http', '')
        https_proxy = proxy_config.get('https', '')
        proxy_url = https_proxy or http_proxy
        if proxy_url:
            logger.info(f"创建httpx客户端，代理: {proxy_url}")
            return httpx.Client(proxy=proxy_url, trust_env=False)
    return httpx.Client(proxy=None, trust_env=False)

http_client = create_http_client()

# 创建requests代理配置
def get_requests_proxies():
    if is_proxy_enabled('media'):
        http_proxy = proxy_config.get('http', '')
        https_proxy = proxy_config.get('https', '')
        if http_proxy or https_proxy:
            return {
                'http': http_proxy or None,
                'https': https_proxy or None
            }
    return {'http': None, 'https': None}

# 配置音频识别后端
asr_config = config.get('asr', {})
asr_backend = asr_config.get('backend', 'local')
asr_api = asr_config.get('api', {})
asr_base_url = asr_api.get('base_url', 'https://openrouter.ai/api/v1').rstrip('/')
asr_model = asr_api.get('model', 'openai/whisper-large-v3-turbo')
asr_response_format = asr_api.get('response_format', 'verbose_json')
whisper_model_path = config.get('whisper_model', './base')
if asr_backend == 'local':
    from faster_whisper import WhisperModel

    logger.info(f"正在加载 Whisper 模型: {whisper_model_path}")
    try:
        model = WhisperModel(whisper_model_path, device="cuda", compute_type="float16")
        logger.info("Whisper 模型加载成功 (CUDA float16)")
    except Exception as e:
        logger.warning(f"Whisper CUDA 加载失败: {e}，尝试 CPU 模式...")
        model = WhisperModel(whisper_model_path, device="cpu", compute_type="int8")
        logger.info("Whisper 模型加载成功 (CPU int8)")
elif asr_backend != 'api':
    raise ValueError("asr.backend 必须是 local 或 api")


class Item(BaseModel):
    file_url: str
    force_refresh: bool = False


cache_config = config.get('transcription_cache', {})
transcription_service = TranscriptionService(
    TranscriptCache(cache_config.get('path', './cache/transcripts.sqlite3'),
                    enabled=cache_config.get('enabled', True),
                    ttl_days=cache_config.get('ttl_days', 7),
                    max_entries=cache_config.get('max_entries', 500), logger=logger),
    config_version(whisper_model_path, cache_config.get('version', '1'),
                   remote=(asr_base_url, asr_model, asr_response_format) if asr_backend == 'api' else None))

class LLMItem(BaseModel):
    transcript: str
    questions: str


@app.post("/api/transcribe/audio")
async def transcribe_audio(file_url: Item):
    return await transcription_service.run(
        file_url.file_url, 'audio', lambda: _transcribe_audio(file_url),
        force_refresh=file_url.force_refresh)


def _transcribe_audio(file_url: Item):
    return _transcribe_media(file_url, 'audio')


@app.post("/api/transcribe/video")
async def transcribe_from_video(file_url: Item):
    return await transcription_service.run(
        file_url.file_url, 'video', lambda: _transcribe_from_video(file_url),
        force_refresh=file_url.force_refresh)


def _transcribe_from_video(file_url: Item):
    return _transcribe_media(file_url, 'video')


def _transcribe_media(item, kind):
    request_id = str(uuid.uuid4())[:8]
    remote = asr_backend == 'api'
    key = asr_api.get('api_key') or os.getenv('OPENROUTER_API_KEY')
    if remote and not key:
        return JSONResponse(status_code=500, content={"message": "请设置 OPENROUTER_API_KEY 或 asr.api.api_key"})
    if remote and asr_response_format not in ('json', 'verbose_json'):
        return JSONResponse(status_code=500, content={"message": "asr.api.response_format 必须是 json 或 verbose_json"})

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / ('input.mp4' if kind == 'video' else 'input.wav')
            size = download_media(item.file_url, str(source), proxies=get_requests_proxies(), logger=logger)
            logger.info(f"[{request_id}] 下载完成 | 类型: {kind} | 大小: {size} bytes")

            audio = source
            if remote or kind == 'video':
                audio = source.with_name('speech.mp3' if remote else 'speech.wav')
                encoding = ['-ac', '1', '-ar', '16000', '-codec:a', 'libmp3lame', '-b:a', '48k'] if remote else [
                    '-acodec', 'pcm_s16le']
                result = subprocess.run(
                    ['ffmpeg', '-y', '-i', str(source), '-vn', *encoding, str(audio)],
                    capture_output=True, text=True, errors='replace',
                )
                if result.returncode != 0:
                    raise RuntimeError(f"FFmpeg 音频处理失败（退出码 {result.returncode}）: {result.stderr[-300:]}")

            if remote:
                if audio.stat().st_size > 25_000_000:
                    return JSONResponse(status_code=413, content={"message": "上传音频超过 25 MB，请缩短后重试"})
                body = _transcribe_remote(audio, key)
            else:
                segments, info = model.transcribe(str(audio), beam_size=5)
                body = {
                    'language': info.language,
                    'language_probability': info.language_probability,
                    'transcription': [{'start': s.start, 'end': s.end, 'text': s.text} for s in segments],
                }
            logger.info(f"[{request_id}] 转录完成 | 后端: {asr_backend} | 片段数: {len(body['transcription'])}")
            return JSONResponse(content=body)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.warning(f"[{request_id}] 远程转录失败 | HTTP {status}")
        return JSONResponse(status_code=status if status in (413, 429) else 502,
                            content={"message": f"远程转录失败（HTTP {status}）"})
    except httpx.TimeoutException:
        return JSONResponse(status_code=504, content={"message": "远程转录超时"})
    except httpx.RequestError:
        return JSONResponse(status_code=502, content={"message": "远程转录连接失败或响应无效"})
    except Exception as e:
        logger.exception(f"[{request_id}] 转录失败")
        return JSONResponse(status_code=500, content={"message": str(e)})


def _transcribe_remote(audio_path, key):
    with create_http_client('asr') as client, audio_path.open('rb') as audio:
        response = client.post(
            f"{asr_base_url}/audio/transcriptions",
            headers={'Authorization': f'Bearer {key}'},
            data={'model': asr_model, 'response_format': asr_response_format},
            files={'file': (audio_path.name, audio, 'audio/mpeg')},
            timeout=asr_api.get('timeout', 90),
        )
        response.raise_for_status()

    try:
        payload = response.json()
    except ValueError as e:
        raise httpx.RequestError("转录响应不是 JSON") from e
    if not isinstance(payload, dict) or not isinstance(payload.get('text'), str):
        raise httpx.RequestError("转录响应缺少文本")

    raw_segments = payload.get('segments')
    segments = [
        {'start': s.get('start'), 'end': s.get('end'), 'text': s['text']}
        for s in (raw_segments if isinstance(raw_segments, list) else [])
        if isinstance(s, dict) and isinstance(s.get('text'), str) and s['text'].strip()
    ]
    if not segments and payload['text'].strip():
        segments = [{'start': None, 'end': None, 'text': payload['text']}]
    return {
        'language': payload.get('language'),
        'language_probability': payload.get('language_probability'),
        'transcription': segments,
    }


@app.post("/api/llm/answer")
async def get_answers_from_llm(item: LLMItem):
    request_id = str(uuid.uuid4())[:8]
    logger.info(f"[{request_id}] LLM答案请求 (带听力) | 题目长度: {len(item.questions)} | 转录长度: {len(item.transcript)}")

    try:
        config = load_config()

        client = OpenAI(
            base_url=config['api_url'],
            api_key=config['api_key'],
            http_client=http_client,
        )

        user_content = f'听力原文:{item.transcript},题目:{item.questions},只给出答案.'
        messages = [
            {"role": "system", "content": config['system_prompt']},
            {"role": "user", "content": user_content},
        ]

        # 记录完整prompt到LLM日志
        llm_logger.info(f"[{request_id}] === LLM请求 (带听力) ===")
        llm_logger.info(f"模型: {config['model']}")
        llm_logger.info(f"API: {config['api_url']}")
        llm_logger.info(f"--- System Prompt ---\n{config['system_prompt']}")
        llm_logger.info(f"--- User Content ---\n{user_content}")
        llm_logger.info(f"--- End ---\n")

        logger.info(f"[{request_id}] 发送LLM请求 | 模型: {config['model']}")
        response = client.chat.completions.create(
            model=config['model'],
            temperature=0.5,
            messages=messages,
        )

        message = response.choices[0].message
        reasoning = getattr(message, 'reasoning_content', None)
        if not reasoning and hasattr(message, 'model_extra') and message.model_extra:
            reasoning = message.model_extra.get('reasoning_content')

        answer_text = message.content

        # 记录完整回复到LLM日志
        llm_logger.info(f"[{request_id}] === LLM回复 (带听力) ===")
        if reasoning:
            llm_logger.info(f"--- Reasoning ---\n{reasoning}")
        llm_logger.info(f"--- Answer ---\n{answer_text}")
        llm_logger.info(f"--- End ---\n")

        logger.info(f"[{request_id}] LLM回复成功 | 回复长度: {len(answer_text)}")
        if reasoning:
            logger.debug(f"[{request_id}] Reasoning: {reasoning[:200]}...")

        try:
            clean_text = answer_text.strip()
            if clean_text.startswith("```"):
                clean_text = re.sub(r"^```[a-zA-Z]*\n", "", clean_text)
                clean_text = re.sub(r"\n```$", "", clean_text)
            parsed_answer = json.loads(clean_text)
            logger.info(f"[{request_id}] JSON解析成功")
        except Exception:
            parsed_answer = answer_text
            logger.info(f"[{request_id}] 返回纯文本答案")

        return {"answer": parsed_answer}

    except Exception as e:
        logger.error(f"[{request_id}] LLM请求失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"message": str(e)})


@app.post("/api/llm/text")
async def get_answers_only(item: LLMItem):
    request_id = str(uuid.uuid4())[:8]
    logger.info(f"[{request_id}] LLM答案请求 (仅题目) | 题目长度: {len(item.questions)}")

    try:
        config = load_config()

        client = OpenAI(
            base_url=config['api_url'],
            api_key=config['api_key'],
            http_client=http_client,
        )

        user_content = f'题目:{item.questions}'
        messages = [
            {"role": "system", "content": config['system_prompt_only']},
            {"role": "user", "content": user_content},
        ]

        # 记录完整prompt到LLM日志
        llm_logger.info(f"[{request_id}] === LLM请求 (仅题目) ===")
        llm_logger.info(f"模型: {config['model']}")
        llm_logger.info(f"API: {config['api_url']}")
        llm_logger.info(f"--- System Prompt ---\n{config['system_prompt_only']}")
        llm_logger.info(f"--- User Content ---\n{user_content}")
        llm_logger.info(f"--- End ---\n")

        logger.info(f"[{request_id}] 发送LLM请求 | 模型: {config['model']}")
        response = client.chat.completions.create(
            model=config['model'],
            temperature=0.5,
            messages=messages,
        )

        message = response.choices[0].message
        reasoning = getattr(message, 'reasoning_content', None)
        if not reasoning and hasattr(message, 'model_extra') and message.model_extra:
            reasoning = message.model_extra.get('reasoning_content')

        answer_text = message.content

        # 记录完整回复到LLM日志
        llm_logger.info(f"[{request_id}] === LLM回复 (仅题目) ===")
        if reasoning:
            llm_logger.info(f"--- Reasoning ---\n{reasoning}")
        llm_logger.info(f"--- Answer ---\n{answer_text}")
        llm_logger.info(f"--- End ---\n")

        logger.info(f"[{request_id}] LLM回复成功 | 回复长度: {len(answer_text)}")
        if reasoning:
            logger.debug(f"[{request_id}] Reasoning: {reasoning[:200]}...")

        try:
            clean_text = answer_text.strip()
            if clean_text.startswith("```"):
                clean_text = re.sub(r"^```[a-zA-Z]*\n", "", clean_text)
                clean_text = re.sub(r"\n```$", "", clean_text)
            parsed_answer = json.loads(clean_text)
            logger.info(f"[{request_id}] JSON解析成功")
        except Exception:
            parsed_answer = answer_text
            logger.info(f"[{request_id}] 返回纯文本答案")

        return {"answer": parsed_answer}

    except Exception as e:
        logger.error(f"[{request_id}] LLM请求失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"message": str(e)})


# === TTS 语音合成 ===

class TTSItem(BaseModel):
    text: str
    length_scale: float = None  # 语速控制: <1.0加快, >1.0减慢, None则使用配置默认值

_tts_config = config.get('tts', {})
_tts_backend = _tts_config.get('backend', 'local')
_tts_default_length_scale = _tts_config.get('length_scale', 1.0)
AUDIO_DIR = _tts_config.get('output_dir', './audio_files')
os.makedirs(AUDIO_DIR, exist_ok=True)

_piper_voice = None
if _tts_backend == 'local':
    _tts_model_path = _tts_config.get('model', './models/en_US-lessac-medium.onnx')
    try:
        from piper import PiperVoice
        _piper_voice = PiperVoice.load(_tts_model_path)
        logger.info(f"Piper TTS 模型加载成功: {_tts_model_path}")
    except Exception as e:
        logger.error(f"Piper TTS 模型加载失败: {e}")


async def generate_remote_tts(text, length_scale):
    settings = _tts_config.get('api', {})
    key = settings.get('api_key') or os.getenv('OPENROUTER_API_KEY')
    if not key:
        raise ValueError("请设置 OPENROUTER_API_KEY 或 tts.api.api_key")

    base_url = settings.get('base_url', 'https://openrouter.ai/api/v1')
    response_format = settings.get('response_format', 'mp3')
    if response_format not in ('mp3', 'wav', 'pcm'):
        raise ValueError("tts.api.response_format 必须是 mp3、wav 或 pcm")
    sample_rate = settings.get('pcm_sample_rate')
    if response_format == 'pcm' and (type(sample_rate) is not int or sample_rate <= 0):
        raise ValueError("PCM 模式需要在 tts.api.pcm_sample_rate 中配置音频采样率")

    payload = {
        'model': settings.get('model', 'fish-audio/s2.1-pro-free:free'),
        'input': text,
        'response_format': response_format,
    }
    if voice := settings.get('voice'):
        payload['voice'] = voice
    if length_scale != 1:
        # Piper 使用时长倍数，远程 API 使用语速倍数。
        payload['speed'] = 1 / length_scale

    proxy = None
    if is_proxy_enabled('tts'):
        proxy = proxy_config.get('https') or proxy_config.get('http') or None
    async with httpx.AsyncClient(
        proxy=proxy, trust_env=False, timeout=settings.get('timeout', 60)
    ) as client:
        response = await client.post(
            f"{base_url.rstrip('/')}/audio/speech",
            headers={'Authorization': f'Bearer {key}'},
            json=payload,
        )
        response.raise_for_status()

    content_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    audio = response.content
    if not audio or not (content_type.startswith('audio/') or content_type == 'application/octet-stream'):
        raise httpx.RequestError("TTS API 返回了空响应或非音频内容")
    if response_format == 'pcm' and len(audio) % 2:
        raise httpx.RequestError("TTS API 返回了不完整的 16 位 PCM 音频")

    extension = 'wav' if response_format == 'pcm' else response_format
    filename = f"{uuid.uuid4()}.{extension}"
    output_path = os.path.join(AUDIO_DIR, filename)
    temp_path = output_path + '.tmp'
    try:
        if response_format == 'pcm':
            with wave.open(temp_path, 'wb') as wav_file:
                wav_file.setparams((1, 2, sample_rate, 0, 'NONE', 'not compressed'))
                wav_file.writeframes(audio)
        else:
            with open(temp_path, 'wb') as audio_file:
                audio_file.write(audio)
        os.replace(temp_path, output_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return filename


@app.post("/api/tts/generate")
async def tts_generate(item: TTSItem):
    request_id = str(uuid.uuid4())[:8]
    length_scale = item.length_scale if item.length_scale is not None else _tts_default_length_scale
    if _tts_backend == 'api':
        if not item.text.strip() or not math.isfinite(length_scale) or length_scale <= 0:
            return JSONResponse(status_code=422, content={"message": "请输入文本和有效的语速"})
        try:
            filename = await generate_remote_tts(item.text, length_scale)
        except ValueError as e:
            logger.error(f"[{request_id}] TTS API 配置有误")
            return JSONResponse(status_code=500, content={"message": str(e)})
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            logger.warning(f"[{request_id}] TTS API 请求失败 | HTTP {status}")
            return JSONResponse(status_code=429 if status == 429 else 502,
                                content={"message": f"TTS API 请求失败（HTTP {status}）"})
        except httpx.TimeoutException:
            logger.warning(f"[{request_id}] TTS API 请求超时")
            return JSONResponse(status_code=504, content={"message": "TTS API 请求超时"})
        except httpx.RequestError:
            logger.warning(f"[{request_id}] TTS API 连接失败或返回了无效音频")
            return JSONResponse(status_code=502, content={"message": "TTS API 连接失败或返回了无效音频"})
        except OSError:
            logger.exception(f"[{request_id}] TTS API 音频保存失败")
            return JSONResponse(status_code=500, content={"message": "音频保存失败"})
        logger.info(f"[{request_id}] TTS API 生成完成 | 文件: {filename}")
        return {"audio_url": f"/api/audio/{filename}"}

    if _tts_backend != 'local':
        return JSONResponse(status_code=500, content={"message": "tts.backend 必须是 local 或 api"})

    text_preview = item.text[:80] + ('...' if len(item.text) > 80 else '')
    logger.info(f"[{request_id}] TTS生成请求 | length_scale: {length_scale} | 文本: {text_preview}")

    if not _piper_voice:
        return JSONResponse(status_code=500, content={"message": "Piper TTS 模型未加载"})

    try:
        from piper.config import SynthesisConfig
        filename = f"{uuid.uuid4()}.wav"
        output_path = os.path.join(AUDIO_DIR, filename)

        syn_config = SynthesisConfig(length_scale=length_scale)
        with wave.open(output_path, "wb") as wav_file:
            _piper_voice.synthesize_wav(item.text, wav_file, syn_config=syn_config)

        file_size = os.path.getsize(output_path)
        logger.info(f"[{request_id}] TTS生成完成 | 文件: {filename} | 大小: {file_size} bytes")

        return {"audio_url": f"/api/audio/{filename}"}

    except Exception as e:
        logger.error(f"[{request_id}] TTS生成失败: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"message": str(e)})


@app.get("/api/audio")
async def list_audio_files():
    """列出可用的音频文件"""
    files = []
    if os.path.exists(AUDIO_DIR):
        for f in os.listdir(AUDIO_DIR):
            if f.endswith(('.wav', '.mp3', '.ogg', '.m4a')):
                path = os.path.join(AUDIO_DIR, f)
                files.append({
                    "name": f,
                    "size": os.path.getsize(path),
                })
    return {"files": files}


@app.get("/api/audio/{filename}")
async def get_audio_file(filename: str):
    """提供音频文件下载"""
    # 防止路径遍历
    safe_name = os.path.basename(filename)
    path = os.path.join(AUDIO_DIR, safe_name)
    if not os.path.exists(path):
        return JSONResponse(status_code=404, content={"message": "File not found"})

    content_type = "audio/wav"
    if safe_name.endswith('.mp3'):
        content_type = "audio/mpeg"
    elif safe_name.endswith('.ogg'):
        content_type = "audio/ogg"

    return FileResponse(path, media_type=content_type, filename=safe_name)


if __name__ == "__main__":
    server_config = config.get('server', {})
    host = server_config.get('host', '0.0.0.0')
    port = server_config.get('port', 28955)
    logger.info(f"启动 uvicorn 服务器 | {host}:{port}")
    uvicorn.run(app, host=host, port=port)
