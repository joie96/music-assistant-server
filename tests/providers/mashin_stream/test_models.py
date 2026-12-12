"""Strict JSON and capability negotiation tests."""

import asyncio
import json
import unittest
from dataclasses import asdict, fields
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from music_assistant.providers import mashin_stream
from music_assistant.providers.mashin_stream.config import entries
from music_assistant.providers.mashin_stream.models import (
    AudioProfileChanged,
    AudioProfileId,
    BufferStatus,
    ClientCapabilities,
    ClientResumeState,
    Hello,
    PreparedActivated,
    PreparedActivation,
    ProtocolLimits,
    SetAudioProfile,
    SetMedia,
    decode_message,
    parse_model,
)
from music_assistant.providers.mashin_stream.setup_flow import run_setup
from music_assistant.providers.mashin_stream.wire import ProtocolViolation


def test_setup_does_not_ask_for_provider_options() -> None:
    """Setup completes without a form or new setup data."""
    session = Mock(finish=AsyncMock(), form=AsyncMock())

    asyncio.run(run_setup(session))

    session.form.assert_not_awaited()
    session.finish.assert_awaited_once_with({})


class TestModels(unittest.TestCase):
    """Reject loose JSON and incomplete V3 handshakes."""

    def test_provider_identity_matches_package(self) -> None:
        """The provider is discovered under its streaming-specific domain and name."""
        assert mashin_stream.__file__ is not None
        provider_path = Path(mashin_stream.__file__).parent
        manifest = json.loads((provider_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["domain"] == provider_path.name == "mashin_stream"
        assert manifest["name"] == "Mashin Stream"
        assert manifest["type"] == "player"

    def test_streaming_paths_match_v3_namespace(self) -> None:
        """The registered control and audio routes use the V3 streaming namespace."""
        assert mashin_stream.CONTROL_WEBSOCKET_PATH == "/mashin-stream/v3/control"
        assert mashin_stream.AUDIO_WEBSOCKET_PATH == "/mashin-stream/v3/audio"

    def test_complete_media_state_requires_revision_and_valid_empty_slots(self) -> None:
        """V3 accepts a complete empty state and rejects partial or contradictory states."""
        payload = asdict(SetMedia(1, 1, None, None, "paused"))
        assert parse_model(SetMedia, payload).media_revision == 1
        assert parse_model(SetMedia, {**payload, "initial_output_state": "playing"})
        for invalid in (
            {**payload, "media_revision": 0},
            {**payload, "position_mode": "preserve"},
            {**payload, "desired_output_state": "playing"},
            {**payload, "initial_output_state": "idle"},
            {key: value for key, value in payload.items() if key != "initial_output_state"},
            {**payload, "autoplay": True},
            {key: value for key, value in payload.items() if key != "prepared"},
        ):
            with self.subTest(payload=invalid), pytest.raises(ProtocolViolation):
                parse_model(SetMedia, invalid)
        idle = asdict(ClientResumeState(None, 0, "idle", 0, 50, False, 7, []))
        assert parse_model(ClientResumeState, idle).media_revision == 7

    def test_activation_receipt_and_version_are_strict(self) -> None:
        """V2 carries one exact non-idle grant and never silently accepts V1 envelopes."""
        receipt = PreparedActivation(str(uuid4()), str(uuid4()), 1, 12000)
        payload = asdict(PreparedActivated(1, receipt, 2, "buffering", 0))
        envelope = {
            "protocol_version": 3,
            "type": "prepared_activated",
            "message_id": "activation-1",
            "connection_epoch": "epoch",
            "payload": payload,
        }
        _, decoded = decode_message(json.dumps(envelope), "epoch")
        assert isinstance(decoded, PreparedActivated)
        assert decoded.activation == receipt
        with pytest.raises(ProtocolViolation):
            decode_message(json.dumps({**envelope, "protocol_version": 1}), "epoch")
        with pytest.raises(ProtocolViolation):
            parse_model(PreparedActivated, {**payload, "output_state": "idle"})
        with pytest.raises(ProtocolViolation):
            parse_model(PreparedActivation, {**asdict(receipt), "media_revision": 0})
        idle = asdict(ClientResumeState(None, 0, "idle", 0, 50, False, 0, []))
        with pytest.raises(ProtocolViolation):
            parse_model(ClientResumeState, {**idle, "activation": asdict(receipt)})

    def test_provider_settings_do_not_duplicate_client_profile_or_core_logging(self) -> None:
        """The client chooses quality; the core owns the standard logging entry."""
        assert [(entry.key, entry.advanced) for entry in entries()] == [
            ("max_registered_devices", True),
            ("max_websocket_connections", True),
        ]

    def test_hello_requires_client_audio_profile(self) -> None:
        """Codec and bitrate are explicitly requested, not inferred from capabilities."""
        capabilities = ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True)
        values = json.loads(
            json.dumps(
                asdict(
                    Hello("device", "Client", "0.1.0", None, capabilities, AudioProfileId.OPUS_128K)
                )
            )
        )
        parsed = parse_model(Hello, values)
        assert parsed.audio_profile == AudioProfileId.OPUS_128K
        _, decoded = decode_message(
            json.dumps(
                {
                    "protocol_version": 3,
                    "type": "hello",
                    "message_id": str(uuid4()),
                    "connection_epoch": None,
                    "payload": values,
                }
            ),
            None,
        )
        assert isinstance(decoded, Hello)
        assert decoded.audio_profile == AudioProfileId.OPUS_128K
        for invalid in (
            {**values, "audio_profile": "mp3"},
            {key: value for key, value in values.items() if key != "audio_profile"},
        ):
            with self.subTest(payload=invalid), pytest.raises(ProtocolViolation):
                parse_model(Hello, invalid)

    def test_all_limits_required_and_fixed(self) -> None:
        """Require exactly 39 fields and reject altered constant values."""
        limits = asdict(ProtocolLimits())
        assert len(fields(ProtocolLimits)) == 39
        parse_model(ProtocolLimits, limits)
        for name in limits:
            invalid = dict(limits)
            del invalid[name]
            with self.subTest(name=name), pytest.raises(ProtocolViolation):
                parse_model(ProtocolLimits, invalid)
        limits["max_unacknowledged_audio_chunks"] = 2
        with pytest.raises(ProtocolViolation):
            parse_model(ProtocolLimits, limits)

    def test_profile_change_messages_are_strict_and_epoch_bound(self) -> None:
        """Runtime codec selection uses the Control epoch and exact request/reply schemas."""
        envelope = {
            "protocol_version": 3,
            "type": "set_audio_profile",
            "message_id": "profile-message-1",
            "connection_epoch": "epoch",
            "payload": {"sequence": 1, "request_id": "profile-1", "audio_profile": "opus_96k"},
        }
        _, request = decode_message(json.dumps(envelope), "epoch")
        assert isinstance(request, SetAudioProfile)
        assert request.audio_profile == AudioProfileId.OPUS_96K
        with pytest.raises(ProtocolViolation):
            decode_message(json.dumps(envelope), "other")
        with pytest.raises(ProtocolViolation):
            decode_message(json.dumps(envelope), "epoch", audio=True)
        response = {
            "request_id": "profile-1",
            "status": "accepted",
            "selected_audio_profile": "opus_96k",
            "stream_id": None,
            "error": None,
        }
        parse_model(AudioProfileChanged, response)
        with pytest.raises(ProtocolViolation):
            parse_model(AudioProfileChanged, {**response, "status": "rejected"})

    def test_capabilities(self) -> None:
        """Require all five profiles without duplicates and actual booleans."""
        values = json.loads(
            json.dumps(
                asdict(ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True))
            )
        )
        parse_model(ClientCapabilities, values)
        for key, value in (
            ("audio_profiles", ["flac"]),
            ("sample_rates_hz", [44100]),
            ("can_pause", 1),
            ("bit_depths", [16, 24]),
            ("max_channels", "2"),
        ):
            with self.subTest(key=key), pytest.raises(ProtocolViolation):
                parse_model(ClientCapabilities, {**values, key: value})

    def test_exact_fields_and_integer_types(self) -> None:
        """No missing fields, unknown fields or coercion are allowed."""
        valid = {"sequence": 1, "audio_connection_id": 1, "buffer_capacity": 0}
        parse_model(BufferStatus, valid)
        for invalid in ({**valid, "stream_id": str(uuid4())}, {**valid, "sequence": True}, {}):
            with pytest.raises(ProtocolViolation):
                parse_model(BufferStatus, invalid)

    def test_message_channel_epoch_and_duplicate_json(self) -> None:
        """A valid report belongs to exactly one control epoch."""
        envelope = {
            "protocol_version": 3,
            "type": "buffer_status",
            "message_id": "report-1",
            "connection_epoch": "epoch",
            "payload": {
                "sequence": 1,
                "audio_connection_id": 1,
                "buffer_capacity": 0,
            },
        }
        _, report = decode_message(json.dumps(envelope), "epoch")
        assert isinstance(report, BufferStatus)
        with pytest.raises(ProtocolViolation):
            decode_message(json.dumps(envelope), "other")
        with pytest.raises(ProtocolViolation):
            decode_message(json.dumps(envelope), "epoch", audio=True)
        with pytest.raises(ProtocolViolation):
            decode_message('{"type":"hello","type":"hello"}', None)

    def test_idle_snapshot_not_unknown_resume(self) -> None:
        """Preserve known local stop without an audio cursor or old revision."""
        state = ClientResumeState(None, 0, "idle", 0, 50, False, 0, [])
        parse_model(ClientResumeState, asdict(state))
        with pytest.raises(ProtocolViolation):
            parse_model(ClientResumeState, {**asdict(state), "output_revision": 1})
