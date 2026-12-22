#!/usr/bin/env python3
"""NeuTTS 2.0 unit tests for the LocalAI gRPC backend.

SPDX-License-Identifier: MIT
"""

from concurrent import futures
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import grpc
import numpy as np

import backend
import backend_pb2
import backend_pb2_grpc


class TestBackendModule(unittest.TestCase):
    def test_module_is_importable_for_syntax_and_grpc_stubs(self):
        servicer = backend.BackendServicer()
        self.assertTrue(hasattr(servicer, "Health"))
        self.assertTrue(hasattr(servicer, "LoadModel"))
        self.assertTrue(hasattr(servicer, "TTS"))
        self.assertTrue(hasattr(servicer, "TTSStream"))

    def test_parse_helpers(self):
        self.assertTrue(backend.parse_bool("true"))
        self.assertFalse(backend.parse_bool("false"))
        self.assertEqual(backend.parse_float("1.25", 1.0), 1.25)
        self.assertEqual(backend.parse_float("bad", 1.0), 1.0)
        self.assertEqual(backend.parse_int("8", 4), 8)
        self.assertEqual(backend.parse_int("bad", 4), 4)

    def test_engine_detection(self):
        self.assertEqual(backend._engine_for({}, "neuphonic/neutts-mini-1"), "mini")
        self.assertEqual(backend._engine_for({}, "neuphonic/neutts-2e"), "2e")
        self.assertEqual(backend._engine_for({}, "neuphonic/neutts-nano"), "legacy")
        self.assertEqual(backend._engine_for({"engine": "neutts-2e"}, "x"), "2e")
        with self.assertRaises(ValueError):
            backend._engine_for({"engine": "bogus"}, "x")


class TestLoadModel(unittest.TestCase):
    def test_load_mini_hf_id_not_joined_model_file(self):
        request = backend_pb2.ModelOptions(
            Model="neuphonic/neutts-mini-1",
            ModelFile="/models/neuphonic/neutts-mini-1",
            ModelPath="/models",
            Options=[
                "language:de",
                "seed:42",
                "n_threads:4",
                "telemetry:true",
                "watermark:false",
            ],
        )
        with mock.patch.object(backend, "NeuTTSMini") as engine:
            result = backend.BackendServicer().LoadModel(request, None)
        self.assertTrue(result.success, result.message)
        kwargs = engine.call_args.kwargs
        self.assertEqual(kwargs["backbone_repo"], "neuphonic/neutts-mini-1")
        self.assertEqual(kwargs["language"], "de")
        self.assertEqual(kwargs["seed"], 42)
        self.assertEqual(kwargs["n_threads"], 4)
        self.assertTrue(kwargs["telemetry"])
        self.assertFalse(kwargs["watermark"])

    def test_load_mini_defaults_telemetry_off(self):
        request = backend_pb2.ModelOptions(Model="neuphonic/neutts-mini-1")
        with mock.patch.object(backend, "NeuTTSMini") as engine:
            result = backend.BackendServicer().LoadModel(request, None)
        self.assertTrue(result.success, result.message)
        kwargs = engine.call_args.kwargs
        self.assertFalse(kwargs["telemetry"])
        self.assertEqual(kwargs["language"], "en")
        self.assertEqual(kwargs["n_threads"], 0)
        self.assertIsNone(kwargs["seed"])

    def test_load_existing_local_dir_under_models_path(self):
        with tempfile.TemporaryDirectory() as root:
            bundle = os.path.join(root, "local-neutts")
            os.makedirs(bundle)
            request = backend_pb2.ModelOptions(
                Model="local-neutts", ModelFile=bundle, ModelPath=root
            )
            with mock.patch.object(backend, "NeuTTSMini") as engine:
                servicer = backend.BackendServicer()
                result = servicer.LoadModel(request, None)
            self.assertTrue(result.success, result.message)
            self.assertEqual(engine.call_args.kwargs["backbone_repo"], bundle)
            self.assertEqual(servicer.model_dir, bundle)

    def test_model_id_option_overrides_joined_path(self):
        request = backend_pb2.ModelOptions(
            Model="another/model",
            ModelFile="/models/another/model",
            ModelPath="/models",
            Options=["model_id:owner/explicit"],
        )
        with mock.patch.object(backend, "NeuTTSMini") as engine:
            result = backend.BackendServicer().LoadModel(request, None)
        self.assertTrue(result.success, result.message)
        self.assertEqual(engine.call_args.kwargs["backbone_repo"], "owner/explicit")

    def test_rejects_non_neutts_model_name(self):
        request = backend_pb2.ModelOptions(
            Model="gpt-4", ModelFile="/models/gpt-4", ModelPath="/models"
        )
        with mock.patch.object(backend, "NeuTTSMini") as engine:
            result = backend.BackendServicer().LoadModel(request, None)
        self.assertFalse(result.success)
        self.assertIn("Unsupported model", result.message)
        engine.assert_not_called()

    def test_load_2e_engine(self):
        request = backend_pb2.ModelOptions(
            Model="neuphonic/neutts-2e", Options=["device:cpu", "seed:7"]
        )
        with mock.patch.object(backend, "NeuTTS2E") as engine:
            servicer = backend.BackendServicer()
            result = servicer.LoadModel(request, None)
        self.assertTrue(result.success, result.message)
        self.assertEqual(servicer.engine_name, "2e")
        kwargs = engine.call_args.kwargs
        self.assertEqual(kwargs["backbone_repo"], "neuphonic/neutts-2e")
        self.assertEqual(kwargs["backbone_device"], "cpu")
        self.assertEqual(kwargs["codec_device"], "cpu")
        self.assertEqual(kwargs["codec_repo"], "neuphonic/neucodec")
        self.assertEqual(kwargs["seed"], 7)

    def test_load_legacy_engine(self):
        request = backend_pb2.ModelOptions(
            Model="neuphonic/neutts-nano", Options=["language:en-us"]
        )
        with mock.patch.object(backend, "NeuTTS") as engine:
            servicer = backend.BackendServicer()
            result = servicer.LoadModel(request, None)
        self.assertTrue(result.success, result.message)
        self.assertEqual(servicer.engine_name, "legacy")
        kwargs = engine.call_args.kwargs
        self.assertEqual(kwargs["backbone_repo"], "neuphonic/neutts-nano")
        self.assertEqual(kwargs["language"], "en-us")

    def test_load_reports_missing_package(self):
        request = backend_pb2.ModelOptions(Model="neuphonic/neutts-mini-1")
        with mock.patch.object(backend, "NeuTTSMini", None):
            result = backend.BackendServicer().LoadModel(request, None)
        self.assertFalse(result.success)
        self.assertIn("not installed", result.message)


class TestTTS(unittest.TestCase):
    def _servicer(self, engine_name="mini", **options):
        servicer = backend.BackendServicer()
        servicer.engine = mock.Mock()
        servicer.engine.sample_rate = 24000
        servicer.engine.SPEAKERS = ("amelia", "oscar")
        servicer.engine_name = engine_name
        servicer.options = dict(options)
        servicer.model_dir = ""
        servicer.audio_path = ""
        servicer.ref_text = ""
        return servicer

    def test_tts_mini_writes_wav_with_speaker_and_language(self):
        servicer = self._servicer()
        servicer.engine.infer.return_value = np.array([0.5, -1.0, 2.0], dtype=np.float32)
        request = backend_pb2.TTSRequest(
            text=" Hello. ", dst="/tmp/out.wav", voice="amelia", language="de"
        )
        with mock.patch.object(backend.sf, "write") as write:
            result = servicer.TTS(request, None)
        self.assertTrue(result.success, result.message)
        servicer.engine.infer.assert_called_once_with(
            "Hello.", speaker="amelia", language="de"
        )
        write.assert_called_once()
        self.assertEqual(write.call_args.args[0], "/tmp/out.wav")
        self.assertEqual(write.call_args.args[2], 24000)

    def test_tts_rejects_missing_engine_text_and_dst(self):
        servicer = backend.BackendServicer()
        result = servicer.TTS(backend_pb2.TTSRequest(text="hi", dst="/tmp/x.wav"), None)
        self.assertFalse(result.success)
        self.assertIn("not loaded", result.message)

        servicer = self._servicer()
        self.assertFalse(servicer.TTS(backend_pb2.TTSRequest(text=" ", dst="x"), None).success)
        self.assertFalse(servicer.TTS(backend_pb2.TTSRequest(text="hi"), None).success)

    def test_tts_empty_audio_is_reported(self):
        servicer = self._servicer()
        servicer.engine.infer.return_value = np.array([], dtype=np.float32)
        result = servicer.TTS(
            backend_pb2.TTSRequest(text="hi", dst="/tmp/out.wav"), None
        )
        self.assertFalse(result.success)
        self.assertIn("no audio", result.message)

    def test_mini_voice_cloning_is_cached(self):
        servicer = self._servicer()
        servicer.engine.infer.return_value = np.array([0.5], dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            voice_path = os.path.join(tmp, "my-voice.wav")
            open(voice_path, "wb").close()
            dst = os.path.join(tmp, "out.wav")
            request = backend_pb2.TTSRequest(
                text="hello",
                dst=dst,
                voice=voice_path,
                params={"ref_text": "reference transcript"},
            )
            with mock.patch.object(backend.sf, "write"):
                first = servicer.TTS(request, None)
                second = servicer.TTS(request, None)
        self.assertTrue(first.success, first.message)
        self.assertTrue(second.success, second.message)
        servicer.engine.add_voice.assert_called_once_with(
            "my_voice", os.path.abspath(voice_path), "reference transcript", language=None
        )
        self.assertEqual(
            servicer.engine.infer.call_args.kwargs["speaker"], "my_voice"
        )

    def test_mini_cloning_requires_ref_text(self):
        servicer = self._servicer()
        with tempfile.TemporaryDirectory() as tmp:
            voice_path = os.path.join(tmp, "voice.wav")
            open(voice_path, "wb").close()
            request = backend_pb2.TTSRequest(
                text="hello", dst=os.path.join(tmp, "out.wav"), voice=voice_path
            )
            result = servicer.TTS(request, None)
        self.assertFalse(result.success)
        self.assertIn("ref_text", result.message)

    def test_mini_unknown_voice_is_reported(self):
        servicer = self._servicer()
        result = servicer.TTS(
            backend_pb2.TTSRequest(text="hello", dst="/tmp/out.wav", voice="alloy"), None
        )
        self.assertFalse(result.success)
        self.assertIn("Unknown speaker", result.message)

    def test_tts_2e_passes_emotion_parameters(self):
        servicer = self._servicer("2e", emotion="sad")
        servicer.engine.infer.return_value = np.array([0.25], dtype=np.float32)
        request = backend_pb2.TTSRequest(
            text="hello",
            dst="/tmp/out.wav",
            voice="paul",
            params={"emotion": "happy", "temperature": "0.7", "top_k": "25"},
        )
        with mock.patch.object(backend.sf, "write"):
            result = servicer.TTS(request, None)
        self.assertTrue(result.success, result.message)
        servicer.engine.infer.assert_called_once_with(
            "hello", speaker="paul", emotion="happy", temperature=0.7, top_k=25
        )

    def test_tts_2e_defaults(self):
        servicer = self._servicer("2e")
        servicer.engine.infer.return_value = np.array([0.25], dtype=np.float32)
        request = backend_pb2.TTSRequest(text="hello", dst="/tmp/out.wav")
        with mock.patch.object(backend.sf, "write"):
            result = servicer.TTS(request, None)
        self.assertTrue(result.success, result.message)
        servicer.engine.infer.assert_called_once_with(
            "hello", speaker="emily", emotion="neutral", temperature=1.0, top_k=50
        )

    def test_tts_legacy_encodes_reference_once(self):
        servicer = self._servicer("legacy", ref_text="reference words")
        codes = object()
        servicer.engine.encode_reference.return_value = codes
        servicer.engine.infer.return_value = np.array([0.5], dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            ref = os.path.join(tmp, "ref.wav")
            open(ref, "wb").close()
            servicer.audio_path = ref
            request = backend_pb2.TTSRequest(text="hello", dst=os.path.join(tmp, "out.wav"))
            with mock.patch.object(backend.sf, "write"):
                self.assertTrue(servicer.TTS(request, None).success)
                self.assertTrue(servicer.TTS(request, None).success)
        servicer.engine.encode_reference.assert_called_once_with(ref)
        servicer.engine.infer.assert_called_with(
            "hello", codes, "reference words", emotion=None, temperature=1.0, top_k=50
        )

    def test_tts_legacy_requires_reference_audio_and_text(self):
        servicer = self._servicer("legacy")
        with tempfile.TemporaryDirectory() as tmp:
            ref = os.path.join(tmp, "ref.wav")
            open(ref, "wb").close()
            servicer.audio_path = ref
            missing_text = servicer.TTS(
                backend_pb2.TTSRequest(text="hello", dst=os.path.join(tmp, "out.wav")), None
            )
            self.assertFalse(missing_text.success)
            self.assertIn("ref_text", missing_text.message)
            servicer.ref_text = "words"
            servicer.audio_path = ""
            missing_audio = servicer.TTS(
                backend_pb2.TTSRequest(text="hello", dst=os.path.join(tmp, "out.wav")), None
            )
            self.assertFalse(missing_audio.success)
            self.assertIn("reference audio", missing_audio.message)


class TestStreaming(unittest.TestCase):
    def setUp(self):
        self.servicer = backend.BackendServicer()
        self.servicer.engine = mock.Mock()
        self.servicer.engine.sample_rate = 24000
        self.servicer.engine.SPEAKERS = ("amelia", "oscar")
        self.servicer.engine_name = "mini"
        self.servicer.options = {}
        self.servicer.model_dir = ""
        self.servicer.audio_path = ""
        self.servicer.ref_text = ""
        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        backend_pb2_grpc.add_BackendServicer_to_server(self.servicer, self.server)
        port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()
        self.channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.stub = backend_pb2_grpc.BackendStub(self.channel)

    def tearDown(self):
        self.channel.close()
        self.server.stop(0).wait()

    def test_streams_framed_pcm_incrementally(self):
        proceed = threading.Event()

        def audio_chunks(*args, **kwargs):
            yield np.array([-1.5, -0.5, 0, 0.5, 1.5], dtype=np.float32)
            if not proceed.wait(5):
                raise TimeoutError("second chunk was not released")
            yield np.array([0.25], dtype=np.float32)

        self.servicer.engine.infer_stream.side_effect = audio_chunks
        request = backend_pb2.TTSRequest(text=" Hello. ", language="de")
        try:
            replies = self.stub.TTSStream(request, timeout=10)
            self.assertEqual(json.loads(next(replies).message), {"sample_rate": 24000})
            self.assertEqual(
                next(replies).audio,
                np.array([-32768, -16384, 0, 16384, 32767], dtype="<i2").tobytes(),
            )
            proceed.set()
            self.assertEqual(next(replies).audio, np.array([8192], dtype="<i2").tobytes())
            with self.assertRaises(StopIteration):
                next(replies)
        finally:
            proceed.set()
        args, kwargs = self.servicer.engine.infer_stream.call_args
        self.assertEqual(args, ("Hello.",))
        self.assertEqual(kwargs, {"speaker": None, "language": "de"})

    def test_stream_2e_passes_parameters(self):
        self.servicer.engine_name = "2e"
        self.servicer.engine.infer_stream.return_value = iter([np.array([0.5])])
        request = backend_pb2.TTSRequest(
            text="hello",
            voice="sophie",
            params={"emotion": "happy", "temperature": "0.5", "top_k": "10"},
        )
        replies = list(self.stub.TTSStream(request, timeout=5))
        self.assertEqual(json.loads(replies[0].message), {"sample_rate": 24000})
        self.servicer.engine.infer_stream.assert_called_once_with(
            "hello", speaker="sophie", emotion="happy", temperature=0.5, top_k=10
        )

    def test_invalid_requests_return_grpc_errors(self):
        with self.assertRaises(grpc.RpcError) as caught:
            list(self.stub.TTSStream(backend_pb2.TTSRequest(text=" "), timeout=5))
        self.assertEqual(caught.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.servicer.engine = None
        with self.assertRaises(grpc.RpcError) as caught:
            list(self.stub.TTSStream(backend_pb2.TTSRequest(text="hello"), timeout=5))
        self.assertEqual(caught.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)

    def test_empty_invalid_and_failing_audio_return_errors(self):
        cases = [
            ([], "generated no audio"),
            ([np.array([float("nan")])], "non-finite"),
            (RuntimeError("engine failed"), "engine failed"),
        ]
        for chunks, message in cases:
            with self.subTest(message=message):
                if isinstance(chunks, Exception):
                    self.servicer.engine.infer_stream.side_effect = chunks
                    self.servicer.engine.infer_stream.return_value = None
                else:
                    self.servicer.engine.infer_stream.side_effect = None
                    self.servicer.engine.infer_stream.return_value = iter(chunks)
                with self.assertRaises(grpc.RpcError) as caught:
                    list(self.stub.TTSStream(backend_pb2.TTSRequest(text="hello"), timeout=5))
                self.assertEqual(caught.exception.code(), grpc.StatusCode.INTERNAL)
                self.assertIn(message, caught.exception.details())

    def test_cancellation_stops_before_generating_next_chunk(self):
        chunks = mock.MagicMock()
        chunks.__iter__ = mock.Mock(return_value=chunks)
        chunks.__next__ = mock.Mock(return_value=np.array([0.5]))
        self.servicer.engine.infer_stream.return_value = chunks
        context = mock.Mock()
        context.is_active.side_effect = [True, True, True, False, False]
        replies = list(
            self.servicer.TTSStream(backend_pb2.TTSRequest(text="hello"), context)
        )
        self.assertEqual(len(replies), 2)
        self.assertEqual(chunks.__next__.call_count, 1)
        context.abort.assert_not_called()

    def test_error_after_first_chunk_terminates_stream_with_error(self):
        def audio_chunks():
            yield np.array([0.5])
            raise RuntimeError("late engine failure")

        self.servicer.engine.infer_stream.return_value = audio_chunks()
        replies = self.stub.TTSStream(backend_pb2.TTSRequest(text="hello"), timeout=5)
        self.assertEqual(json.loads(next(replies).message), {"sample_rate": 24000})
        self.assertTrue(next(replies).audio)
        with self.assertRaises(grpc.RpcError) as caught:
            next(replies)
        self.assertEqual(caught.exception.code(), grpc.StatusCode.INTERNAL)
        self.assertIn("late engine failure", caught.exception.details())


if __name__ == "__main__":
    unittest.main()
