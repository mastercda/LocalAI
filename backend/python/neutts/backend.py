#!/usr/bin/env python3
"""NeuTTS 2.0 LocalAI gRPC backend.

Serves NeuTTS Mini 1 (``engine:mini``, default), NeuTTS-2E (``engine:2e``) and
the legacy NeuTTS-Air/Nano models (``engine:legacy``) through LocalAI's TTS
gRPC interface.

SPDX-License-Identifier: MIT
"""

from concurrent import futures
import argparse
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import traceback

import grpc
import numpy as np
import soundfile as sf

import backend_pb2
import backend_pb2_grpc

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'common'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'common'))
from grpc_auth import get_auth_interceptors

try:
    from neutts import NeuTTSMini
except Exception:
    NeuTTSMini = None

# Imported lazily: NeuTTS2E and NeuTTS need the torch extra.
NeuTTS2E = None
NeuTTS = None


_ONE_DAY_IN_SECONDS = 60 * 60 * 24
MAX_WORKERS = int(os.environ.get('PYTHON_GRPC_MAX_WORKERS', '1'))
SAMPLE_RATE = 24000
DEFAULT_MODELS = {
    'mini': 'neuphonic/neutts-mini-1',
    '2e': 'neuphonic/neutts-2e',
    'legacy': 'neuphonic/neutts-nano',
}
ENGINE_ALIASES = {
    'mini': 'mini',
    'mini-1': 'mini',
    'neutts-mini': 'mini',
    'neutts-mini-1': 'mini',
    '2e': '2e',
    'neutts2e': '2e',
    'neutts-2e': '2e',
    'legacy': 'legacy',
    'air': 'legacy',
    'nano': 'legacy',
    'neutts': 'legacy',
}


def parse_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def parse_float(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _first_nonempty(*values):
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ''


def _optional_int(value):
    if value in (None, ''):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _detect_device(preferred=''):
    if preferred:
        return preferred
    try:
        import torch
    except Exception:
        return 'cpu'
    try:
        if torch.cuda.is_available():
            return 'cuda'
        if hasattr(torch.backends, 'mps') and torch.backends.mps.is_available():
            return 'mps'
    except Exception:
        pass
    return 'cpu'


def _import_2e():
    global NeuTTS2E
    if NeuTTS2E is not None:
        return NeuTTS2E
    try:
        from neutts import NeuTTS2E as cls
    except Exception:
        return None
    NeuTTS2E = cls
    return NeuTTS2E


def _import_legacy():
    global NeuTTS
    if NeuTTS is not None:
        return NeuTTS
    try:
        from neutts import NeuTTS as cls
    except Exception:
        return None
    NeuTTS = cls
    return NeuTTS


def _engine_for(options, model):
    engine = (options.get('engine') or '').strip().lower()
    if not engine:
        lower = (model or '').lower()
        if '2e' in lower:
            engine = '2e'
        elif 'mini' in lower:
            engine = 'mini'
        elif 'air' in lower or 'nano' in lower:
            engine = 'legacy'
        else:
            engine = 'mini'
    engine = ENGINE_ALIASES.get(engine, engine)
    if engine not in DEFAULT_MODELS:
        raise ValueError(
            f"Unsupported engine {engine!r}; use 'mini', '2e' or 'legacy'"
        )
    return engine


def _resolve_model(options, request, engine):
    model_id = (options.get('model_id') or '').strip()
    if model_id:
        return model_id, True
    model_name = (getattr(request, 'Model', '') or '').strip()
    model_file = (getattr(request, 'ModelFile', '') or '').strip()
    if model_name:
        if os.path.isdir(model_name):
            return model_name, False
        if model_file and os.path.isdir(model_file):
            return model_file, False
        return model_name, False
    if model_file and os.path.isdir(model_file):
        return model_file, False
    return DEFAULT_MODELS[engine], False


def _looks_like_neutts(model):
    if os.path.isdir(model) or os.path.isfile(model):
        return True
    lower = model.lower()
    return 'neutts' in lower or 'neuphonic' in lower


def _resolve_path(value, base_dirs):
    if not value:
        return ''
    candidates = [value]
    if not os.path.isabs(value):
        for base in base_dirs:
            if base and os.path.isdir(base):
                candidates.append(os.path.join(base, value))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return ''


def _pcm16(chunk):
    audio = np.asarray(chunk, dtype=np.float32).reshape(-1)
    if not audio.size:
        return b''
    if not np.isfinite(audio).all():
        raise ValueError('audio contains non-finite samples')
    return np.clip(audio * 32768.0, -32768, 32767).astype('<i2').tobytes()


class BackendServicer(backend_pb2_grpc.BackendServicer):
    """LocalAI backend implementation for NeuTTS 2.0."""

    def __init__(self):
        self.engine = None
        self.engine_name = ''
        self.options = {}
        self.model = ''
        self.model_dir = ''
        self.audio_path = ''
        self.ref_text = ''
        self._lock = threading.Lock()
        self._added_voices = {}
        self._ref_cache = {}

    def Health(self, request, context):
        return backend_pb2.Reply(message=b'OK')

    def close(self):
        engine = getattr(self, 'engine', None)
        if engine is not None:
            close = getattr(engine, 'close', None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self.engine = None

    def LoadModel(self, request, context):
        options = {}
        for opt in request.Options:
            if ':' not in opt:
                continue
            key, value = opt.split(':', 1)
            options[key.strip()] = value.strip()

        token = _first_nonempty(options.get('hf_token'), options.get('token'))
        if token:
            os.environ.setdefault('HF_TOKEN', token)

        model_name = (getattr(request, 'Model', '') or '').strip()
        model_file = (getattr(request, 'ModelFile', '') or '').strip()

        try:
            engine_name = _engine_for(options, model_name)
            model, explicit_model_id = _resolve_model(options, request, engine_name)
            if not explicit_model_id and model_name and not _looks_like_neutts(model):
                return backend_pb2.Result(
                    success=False,
                    message=(
                        f'Unsupported model {model_name!r} for the NeuTTS backend; '
                        'expected a NeuTTS model or a local directory'
                    ),
                )

            seed = _optional_int(options.get('seed'))
            if seed is None and getattr(request, 'Seed', 0):
                seed = int(request.Seed)

            if engine_name == 'mini':
                if NeuTTSMini is None:
                    return backend_pb2.Result(
                        success=False,
                        message='The neutts package is not installed. Install the NeuTTS backend dependencies.',
                    )
                n_threads = parse_int(options.get('n_threads'), 0)
                if not options.get('n_threads') and getattr(request, 'Threads', 0):
                    n_threads = int(request.Threads)
                engine = NeuTTSMini(
                    backbone_repo=model,
                    language=options.get('language') or 'en',
                    seed=seed,
                    n_threads=n_threads,
                    neural_engine=options.get('neural_engine') or 'background',
                    watermark=parse_bool(options.get('watermark', False)),
                    telemetry=parse_bool(options.get('telemetry', False)),
                )
            elif engine_name == '2e':
                cls = _import_2e()
                if cls is None:
                    return backend_pb2.Result(
                        success=False,
                        message=(
                            'NeuTTS2E is not available. Install the torch extra '
                            '(pip install "neutts[torch]").'
                        ),
                    )
                device = _detect_device(options.get('device') or '')
                engine = cls(
                    backbone_repo=model,
                    backbone_device=options.get('backbone_device') or device,
                    codec_repo=options.get('codec_repo') or 'neuphonic/neucodec',
                    codec_device=options.get('codec_device') or device,
                    seed=seed,
                )
            else:
                cls = _import_legacy()
                if cls is None:
                    return backend_pb2.Result(
                        success=False,
                        message=(
                            'Legacy NeuTTS is not available. Install the torch extra '
                            '(pip install "neutts[torch]").'
                        ),
                    )
                device = _detect_device(options.get('device') or '')
                engine = cls(
                    backbone_repo=model,
                    backbone_device=options.get('backbone_device') or device,
                    codec_repo=options.get('codec_repo') or 'neuphonic/neucodec',
                    codec_device=options.get('codec_device') or device,
                    language=options.get('language') or None,
                    seed=seed,
                )

            model_dir = model if os.path.isdir(model) else ''
            if not model_dir and model_file and os.path.isdir(model_file):
                model_dir = model_file
            audio_path = _first_nonempty(
                getattr(request, 'AudioPath', ''),
                options.get('audio_path'),
                options.get('ref_audio'),
            )
            if audio_path and not os.path.isabs(audio_path):
                base_dirs = []
                if model_file:
                    base_dirs.append(os.path.dirname(model_file))
                base_dirs.append(getattr(request, 'ModelPath', '') or '')
                if model_dir:
                    base_dirs.append(model_dir)
                resolved = _resolve_path(audio_path, base_dirs)
                if resolved:
                    audio_path = resolved

            if parse_bool(options.get('warmup', False)):
                warmup = getattr(engine, 'warmup', None)
                if callable(warmup):
                    warmup()

            self.engine = engine
            self.engine_name = engine_name
            self.options = options
            self.model = model
            self.model_dir = model_dir
            self.audio_path = audio_path
            self.ref_text = options.get('ref_text') or ''
            self._added_voices = {}
            self._ref_cache = {}
            return backend_pb2.Result(
                message=f'NeuTTS {engine_name} model loaded successfully',
                success=True,
            )
        except Exception as err:
            print(traceback.format_exc(), file=sys.stderr)
            return backend_pb2.Result(
                success=False,
                message=f'Failed to load NeuTTS model: {type(err).__name__}: {err}',
            )

    def _resolve_voice_path(self, voice):
        if not voice:
            return ''
        candidates = [voice]
        if not os.path.isabs(voice) and self.model_dir:
            candidates.extend([
                os.path.join(self.model_dir, voice),
                os.path.join(self.model_dir, f'{voice}.wav'),
                os.path.join(self.model_dir, f'{voice}.mtv'),
                os.path.join(self.model_dir, 'voices', voice),
                os.path.join(self.model_dir, 'voices', f'{voice}.wav'),
                os.path.join(self.model_dir, 'voices', f'{voice}.mtv'),
            ])
        for candidate in candidates:
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
        return ''

    def _add_cloned_voice(self, path, request):
        params = getattr(request, 'params', {}) or {}
        transcript = _first_nonempty(
            params.get('ref_text'), self.options.get('ref_text')
        )
        if not path.lower().endswith('.mtv') and not transcript:
            raise ValueError(
                'Voice cloning requires the transcript of the reference recording '
                'in params.ref_text or the ref_text option'
            )
        voice_language = _first_nonempty(
            params.get('voice_language'), self.options.get('voice_language')
        ) or None
        try:
            stat = os.stat(path)
            mtime, size = stat.st_mtime, stat.st_size
        except OSError:
            mtime, size = 0, 0
        key = (path, mtime, size, transcript, voice_language or '')
        if key in self._added_voices:
            return self._added_voices[key]

        builtins = set(getattr(self.engine, 'SPEAKERS', ()) or ())
        stem = re.sub(
            r'[^A-Za-z0-9_]+', '_', os.path.splitext(os.path.basename(path))[0]
        ).strip('_') or 'cloned'
        name = stem
        if name in builtins:
            name = f'cloned_{name}'
        existing = set(self._added_voices.values())
        if name in existing:
            digest = hashlib.sha1(repr(key).encode('utf-8')).hexdigest()[:8]
            name = f'{name}_{digest}'

        self.engine.add_voice(name, path, transcript, language=voice_language)
        self._added_voices[key] = name
        return name

    def _mini_speaker(self, request):
        voice = _first_nonempty(
            getattr(request, 'voice', ''),
            self.options.get('voice'),
            self.options.get('speaker'),
        )
        if not voice and self.audio_path:
            voice = self.audio_path
        if not voice:
            return None
        speakers = tuple(getattr(self.engine, 'SPEAKERS', ()) or ())
        if voice in speakers:
            return voice
        if voice in set(self._added_voices.values()):
            return voice
        path = self._resolve_voice_path(voice)
        if path:
            return self._add_cloned_voice(path, request)
        raise ValueError(
            f"Unknown speaker {voice!r}. Available speakers: {list(speakers)}; "
            'or pass a path to a .wav/.mtv recording (with ref_text) to clone a voice'
        )

    def _synthesis_args(self, request):
        text = (getattr(request, 'text', '') or '').strip()
        params = getattr(request, 'params', {}) or {}

        if self.engine_name == 'mini':
            speaker = self._mini_speaker(request)
            language = (getattr(request, 'language', '') or '').strip() or None
            return 'infer', (text,), {'speaker': speaker, 'language': language}

        if self.engine_name == '2e':
            speaker = _first_nonempty(
                getattr(request, 'voice', ''),
                self.options.get('speaker'),
                self.options.get('voice'),
                'emily',
            )
            emotion = _first_nonempty(
                params.get('emotion'), self.options.get('emotion'), 'neutral'
            )
            temperature = parse_float(
                _first_nonempty(params.get('temperature'), self.options.get('temperature')),
                1.0,
            )
            top_k = parse_int(
                _first_nonempty(params.get('top_k'), self.options.get('top_k')),
                50,
            )
            return 'infer', (text,), {
                'speaker': speaker,
                'emotion': emotion,
                'temperature': temperature,
                'top_k': top_k,
            }

        ref_audio = _first_nonempty(
            getattr(request, 'voice', ''),
            self.audio_path,
            self.options.get('ref_audio'),
            self.options.get('voice'),
        )
        if not ref_audio:
            raise ValueError('Legacy NeuTTS requires reference audio in voice or audio_path')
        path = _resolve_path(ref_audio, [self.model_dir])
        if not path:
            raise ValueError(f'Reference audio not found: {ref_audio}')
        ref_text = _first_nonempty(
            params.get('ref_text'), self.options.get('ref_text')
        )
        if not ref_text:
            raise ValueError('Legacy NeuTTS requires ref_text for the reference audio')
        try:
            stat = os.stat(path)
            ref_key = (path, stat.st_mtime, stat.st_size)
        except OSError:
            ref_key = (path, 0, 0)
        if ref_key not in self._ref_cache:
            self._ref_cache[ref_key] = self.engine.encode_reference(path)
        ref_codes = self._ref_cache[ref_key]
        emotion = _first_nonempty(
            params.get('emotion'), self.options.get('emotion')
        ) or None
        temperature = parse_float(
            _first_nonempty(params.get('temperature'), self.options.get('temperature')),
            1.0,
        )
        top_k = parse_int(
            _first_nonempty(params.get('top_k'), self.options.get('top_k')),
            50,
        )
        return 'infer', (text, ref_codes, ref_text), {
            'emotion': emotion,
            'temperature': temperature,
            'top_k': top_k,
        }

    def TTS(self, request, context):
        if not getattr(self, 'engine', None):
            return backend_pb2.Result(success=False, message='NeuTTS model is not loaded')
        dst = getattr(request, 'dst', '')
        text = (getattr(request, 'text', '') or '').strip()
        if not dst:
            return backend_pb2.Result(success=False, message='dst (output path) is required')
        if not text:
            return backend_pb2.Result(success=False, message='Text is empty')

        try:
            with self._lock:
                _, args, kwargs = self._synthesis_args(request)
                audio = self.engine.infer(*args, **kwargs)
            audio = np.asarray(audio, dtype=np.float32).reshape(-1)
            if audio.size == 0:
                return backend_pb2.Result(success=False, message='NeuTTS generated no audio')
            if not np.isfinite(audio).all():
                raise ValueError('audio contains non-finite samples')
            sample_rate = int(getattr(self.engine, 'sample_rate', SAMPLE_RATE) or SAMPLE_RATE)
            parent = os.path.dirname(dst)
            if parent:
                os.makedirs(parent, exist_ok=True)
            sf.write(dst, audio, sample_rate, format='WAV')
            return backend_pb2.Result(success=True)
        except Exception as err:
            print(traceback.format_exc(), file=sys.stderr)
            return backend_pb2.Result(
                success=False,
                message=f'NeuTTS synthesis failed: {type(err).__name__}: {err}',
            )

    def TTSStream(self, request, context):
        if not getattr(self, 'engine', None):
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'NeuTTS model is not loaded')
        text = (getattr(request, 'text', '') or '').strip()
        if not text:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, 'Text is empty')

        sent_audio = False
        self._lock.acquire()
        try:
            _, args, kwargs = self._synthesis_args(request)
            fn = getattr(self.engine, 'infer_stream')
            chunks = iter(fn(*args, **kwargs))
            try:
                sample_rate = int(
                    getattr(self.engine, 'sample_rate', SAMPLE_RATE) or SAMPLE_RATE
                )
                if sample_rate <= 0:
                    raise ValueError('invalid sample rate')
                while context.is_active():
                    try:
                        chunk = next(chunks)
                    except StopIteration:
                        break
                    if not context.is_active():
                        return
                    pcm = _pcm16(chunk)
                    if not pcm:
                        continue
                    if not sent_audio:
                        yield backend_pb2.Reply(
                            message=json.dumps({'sample_rate': sample_rate}).encode('utf-8')
                        )
                        sent_audio = True
                        if not context.is_active():
                            return
                    yield backend_pb2.Reply(audio=pcm)
            finally:
                close = getattr(chunks, 'close', None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        except Exception as err:
            print(traceback.format_exc(), file=sys.stderr)
            context.abort(
                grpc.StatusCode.INTERNAL,
                f'NeuTTS streaming failed: {type(err).__name__}: {err}',
            )
        finally:
            self._lock.release()

        if not sent_audio and context.is_active():
            context.abort(grpc.StatusCode.INTERNAL, 'NeuTTS generated no audio')


def serve(address):
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=MAX_WORKERS),
        options=[
            ('grpc.max_message_length', 50 * 1024 * 1024),
            ('grpc.max_send_message_length', 50 * 1024 * 1024),
            ('grpc.max_receive_message_length', 50 * 1024 * 1024),
        ],
        interceptors=get_auth_interceptors(),
    )
    servicer = BackendServicer()
    backend_pb2_grpc.add_BackendServicer_to_server(servicer, server)
    server.add_insecure_port(address)
    server.start()
    print('Server started. Listening on: ' + address, file=sys.stderr)

    def signal_handler(signum, frame):
        servicer.close()
        server.stop(0)
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        while True:
            time.sleep(_ONE_DAY_IN_SECONDS)
    except KeyboardInterrupt:
        servicer.close()
        server.stop(0)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Run the NeuTTS gRPC backend.')
    parser.add_argument('--addr', default='localhost:50051', help='Address to bind')
    args = parser.parse_args()
    serve(args.addr)
