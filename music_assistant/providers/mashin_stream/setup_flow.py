"""Configure the shared Mashin Stream provider independently of connected devices."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Complete setup without collecting provider options."""
    await session.finish({})
