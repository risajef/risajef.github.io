import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from scripts import echo_release
from scripts.openai_tts import IncompleteResponse


class EchoRetryTests(unittest.TestCase):
    def test_failed_realtime_response_reopens_session_for_same_text(self):
        def session(api_key, language):
            self.assertEqual((api_key, language), ("fixture", "de"))
            return nullcontext(object())

        ws = SimpleNamespace(
            WebSocketBadStatusException=type("BadStatus", (Exception,), {}),
            WebSocketConnectionClosedException=type("Closed", (Exception,), {}),
            WebSocketTimeoutException=type("Timeout", (Exception,), {}),
        )
        failure = IncompleteResponse({"status": "failed", "status_details": {"error": {"type": "server_error"}}})
        with patch.dict(sys.modules, {"websocket": ws}), patch.object(echo_release, "realtime_session", side_effect=session) as connect, \
                patch.object(echo_release, "synthesize", side_effect=[failure, (b"\x01\x00", {})]) as synthesize, \
                patch.object(echo_release.time, "sleep"):
            self.assertEqual(echo_release.request_pcm("fixture", "de", "Test"), b"\x01\x00")
        self.assertEqual(connect.call_count, 2)
        self.assertEqual([call.args[1] for call in synthesize.call_args_list], ["Test", "Test"])

    def test_filtered_audio_is_not_retried(self):
        ws = SimpleNamespace(
            WebSocketBadStatusException=type("BadStatus", (Exception,), {}),
            WebSocketConnectionClosedException=type("Closed", (Exception,), {}),
            WebSocketTimeoutException=type("Timeout", (Exception,), {}),
        )
        failure = IncompleteResponse({"status": "incomplete", "status_details": {"reason": "content_filter"}})
        with patch.dict(sys.modules, {"websocket": ws}), patch.object(echo_release, "realtime_session", return_value=nullcontext(object())) as connect, \
                patch.object(echo_release, "synthesize", side_effect=failure), patch.object(echo_release.time, "sleep") as sleep:
            with self.assertRaises(IncompleteResponse):
                echo_release.request_pcm("fixture", "en", "Test")
        self.assertEqual(connect.call_count, 1)
        sleep.assert_not_called()
