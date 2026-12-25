"""Last.fm recommendations based on Music Assistant listening and favorites."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from random import getrandbits, sample, shuffle
from tempfile import TemporaryDirectory
from time import perf_counter
from traceback import walk_tb
from typing import TYPE_CHECKING

from aiohttp import ClientError
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    ImageType,
    LinkType,
    MediaType,
    ProviderFeature,
)
from music_assistant_models.errors import (
    AuthenticationFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Artist,
    Playlist,
    ProviderMapping,
    RecommendationFolder,
    Track,
    UniqueList,
)
from music_assistant_models.media_items.metadata import MediaItemImage, MediaItemLink

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    current_user,
    get_current_user,
    impersonated_user,
)
from music_assistant.helpers.images import get_image_thumb
from music_assistant.helpers.json import load_json_dict
from music_assistant.helpers.security import is_safe_path
from music_assistant.helpers.throttle_retry import RequestPriority, with_request_priority
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.lastfm_recommendations_enhanced.api_client import (
    LastFMAPIClient,
    retry_on_timeout,
)
from music_assistant.providers.lastfm_recommendations_enhanced.catalog import (
    EXTRA_FOLDERS,
    GENRE_FOLDER_FAMILIES,
    GenreProfile,
    PlaylistSpec,
)
from music_assistant.providers.lastfm_recommendations_enhanced.collections import (
    PLAYLIST_FAMILIES,
    SEASONAL_PLAYLIST_FOLDER,
    SEASONAL_PLAYLIST_LIMIT,
    LastFMCollections,
)
from music_assistant.providers.lastfm_recommendations_enhanced.constants import (
    CONF_API_KEY,
    CONF_RECOMMENDATION_USER_ID,
    REFRESH_INTERVAL_HOURS,
    REFRESH_TASK_ID,
)
from music_assistant.providers.lastfm_recommendations_enhanced.cover_art import (
    build_circle_with_motifs_cover_png,
    build_mood_cover_png,
    build_split_cover_png,
    build_three_circle_cover_png,
)
from music_assistant.providers.lastfm_recommendations_enhanced.recommendations import (
    DISCOVERY_FOLDERS,
    LastFMDiscovery,
    ResolutionState,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import (
        BrowseFolder,
        ItemMapping,
        MediaItemType,
    )
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant

SUPPORTED_FEATURES = {ProviderFeature.RECOMMENDATIONS}
TOP_ITEMS_FOLDERS: tuple[tuple[str, MediaType, str], ...] = (
    ("user_top_artists_monthly", MediaType.ARTIST, "Your most played artists"),
    ("user_top_tracks_monthly", MediaType.TRACK, "Your most played tracks"),
    ("user_top_albums_monthly", MediaType.ALBUM, "Your most played albums"),
)
TOP_ITEMS_LIMIT = 50
SEASONAL_SOURCE_LIMIT = 3
SEASONAL_SOURCE_MIN_TRACKS = 25
SEASONAL_SECONDARY_LIMIT = 2
FEATURING_COVER_FOLDERS = {"user_artist_playlists_monthly", "global_artist_radio_playlists"}
THEMED_COVER_PREFIX = "theme-v1-"


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> LastFMRecommendationsEnhancedProvider:
    """Create the independent Last.fm Recommendations Enhanced provider."""
    return LastFMRecommendationsEnhancedProvider(mass, manifest, config, SUPPORTED_FEATURES)


class LastFMRecommendationsEnhancedProvider(PluginProvider):
    """Personal and general recommendations without a Last.fm account."""

    async def handle_async_init(self) -> None:
        """Validate the configured API key before exposing the provider."""
        self.logger.debug("Last.fm Enhanced initialization start instance=%s", self.instance_id)
        api_key = self.get_setup_value(CONF_API_KEY)
        if not isinstance(api_key, str) or not api_key.strip():
            self.logger.debug("Last.fm Enhanced initialization failed reason=missing_api_key")
            raise AuthenticationFailed("A personal Last.fm API key is required")
        user_id = self.get_setup_value(CONF_RECOMMENDATION_USER_ID)
        if not isinstance(user_id, str) or not user_id.strip():
            raise AuthenticationFailed("Select a Music Assistant user for recommendations")
        user = await self.mass.webserver.auth.get_user(user_id)
        if user is None or not user.enabled:
            raise AuthenticationFailed("The selected Music Assistant user is not available")
        self.api = LastFMAPIClient(
            self.mass.http_session, api_key, self.logger, cache=self.mass.cache
        )
        await self.api.validate_api_key()
        self._recommendation_folders: list[RecommendationFolder] = []
        self._resolved_virtual_playlists: dict[str, tuple[Playlist, list[Track]]] = {}
        self._refresh_lock = asyncio.Lock()
        self._is_unloading = False
        self._recommendation_user_id = user_id
        task_id = f"{REFRESH_TASK_ID}_{self.instance_id}"
        schedule = TaskSchedule.hourly(every=REFRESH_INTERVAL_HOURS)
        task = self.mass.tasks.register_scheduled_task(
            task_id=task_id,
            name="Refresh Last.fm Enhanced recommendations",
            handler=self._refresh_recommendations,
            schedule=schedule,
        )
        if task.schedule is not None:
            schedule.enabled = task.schedule.enabled
            if task.schedule != schedule:
                self.mass.tasks.update_task_schedule(task_id, schedule)
        self.mass.call_later(
            20,
            partial(self.mass.tasks.run_task, task_id),
            task_id=f"{REFRESH_TASK_ID}_initial_{self.instance_id}",
        )
        self.logger.debug("Last.fm Enhanced initialized instance=%s", self.instance_id)

    async def unload(self, is_removed: bool = False) -> None:
        """Cancel startup and stop scheduled work before releasing prepared recommendations."""
        self._is_unloading = True
        self.mass.cancel_timer(f"{REFRESH_TASK_ID}_initial_{self.instance_id}")
        stopped = await self.mass.tasks.unregister_scheduled_task_and_wait(
            f"{REFRESH_TASK_ID}_{self.instance_id}", clear_persisted_state=is_removed
        )
        if stopped:
            self._recommendation_folders.clear()
            self._resolved_virtual_playlists.clear()

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """List prepared folders for the selected MA user without their contents."""
        if not self._is_visible_to_current_user():
            return []
        return [replace(folder, items=UniqueList()) for folder in self._recommendation_folders]

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """Return prepared folder contents without statistics, searches or Last.fm requests."""
        if not self._is_visible_to_current_user():
            return UniqueList()
        for folder in self._recommendation_folders:
            if folder.item_id == item_id:
                return deepcopy(folder.items)
        return UniqueList()

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return a prepared read-only playlist belonging to the selected MA user."""
        if not self._is_visible_to_current_user(allow_internal=True):
            raise MediaNotFoundError("The generated playlist is not available")
        if payload := self._resolved_virtual_playlists.get(prov_playlist_id):
            return deepcopy(payload[0])
        raise MediaNotFoundError("The generated playlist is not available")

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return pre-resolved playlist tracks; subsequent pages are empty."""
        if not self._is_visible_to_current_user(allow_internal=True):
            raise MediaNotFoundError("The generated playlist is not available")
        if page != 0:
            return []
        if payload := self._resolved_virtual_playlists.get(prov_playlist_id):
            return deepcopy(payload[1])
        raise MediaNotFoundError("The generated playlist is not available")

    async def resolve_image(self, path: str) -> bytes:
        """Resolve only this instance's published covers, subject to user visibility."""
        if not self._is_visible_to_current_user(allow_internal=True):
            raise MediaNotFoundError("The generated image is not available")
        if not re.fullmatch(r"(?:theme-v1-[a-f0-9]{64}(?:-dark)?|[a-f0-9]{64})\.png", path):
            raise MediaNotFoundError("The generated image is not available")

        def read_cover() -> bytes:
            directory = self._cover_directory().resolve()
            image_path = (directory / path).resolve()
            if not is_safe_path(str(image_path), str(directory)):
                raise MediaNotFoundError("The generated image is not available")
            try:
                return image_path.read_bytes()
            except FileNotFoundError as err:
                raise MediaNotFoundError("The generated image is not available") from err

        return await asyncio.to_thread(read_cover)

    def _is_visible_to_current_user(self, *, allow_internal: bool = False) -> bool:
        """Restrict prepared results to their MA user, allowing internal playlist playback."""
        if self._is_unloading:
            return False
        user_id = self.get_setup_value(CONF_RECOMMENDATION_USER_ID)
        if not isinstance(user_id, str) or user_id != self._recommendation_user_id:
            return False
        user = get_current_user()
        return allow_internal if user is None else user.user_id == user_id

    async def _get_recommendation_folders(
        self, *, genre_profile: GenreProfile | None = None
    ) -> list[RecommendationFolder]:
        """Describe supported rows in the configured metadata language."""
        self.logger.debug("Listing Last.fm recommendation folders")
        if genre_profile is None:
            collections = LastFMCollections(LastFMDiscovery(self))
            genre_profile = await collections.get_genre_profile()
            genre_profile = replace(
                genre_profile, explore_genres=await collections.get_explore_genres()
            )
        folders = [
            RecommendationFolder(
                item_id=folder_id,
                provider=self.instance_id,
                name=name,
                translation_key=folder_id,
            )
            for folder_id, _media_type, name in TOP_ITEMS_FOLDERS
        ]
        folders.extend(
            RecommendationFolder(
                item_id=folder.item_id,
                provider=self.instance_id,
                name=folder.name,
                translation_key=folder.item_id,
            )
            for folder in DISCOVERY_FOLDERS
        )
        folders.extend(
            RecommendationFolder(
                item_id=folder_id,
                provider=self.instance_id,
                name=name,
                translation_key=folder_id,
            )
            for folder_id, name in EXTRA_FOLDERS
        )
        explore_pool = genre_profile.explore_genres[:15]
        explore_rows = sample(explore_pool, 3) if len(explore_pool) > 3 else list(explore_pool)
        folders.extend(
            RecommendationFolder(
                item_id=f"{prefix}_{category.key}",
                provider=self.instance_id,
                name=f"{category.name}: {label}",
                translation_key=prefix,
                translation_params=[category.name],
            )
            for prefix, label in GENRE_FOLDER_FAMILIES
            for category in (
                genre_profile.genres[:3] if prefix == "user_genre_artists" else explore_rows
            )
        )
        texts = await self._get_media_texts("recommendations")
        for folder in folders:
            values = texts[folder.translation_key or folder.item_id]
            params = folder.translation_params or []
            folder.name = values["name"].format(*params)
            folder.subtitle = values["subtitle"].format(*params)
            folder.translation_key = None
            folder.translation_params = None
        self.logger.debug("Last.fm recommendation folders ready count=%d", len(folders))
        return folders

    async def _get_media_texts(self, section: str) -> dict[str, dict[str, str]]:
        """Read provider-owned media texts, falling back to English for missing translations."""
        directory = Path(__file__).parent / "translations"
        source = await load_json_dict(str(directory / "en.json"))
        texts: dict[str, dict[str, str]] = source["media"][section]
        language = self.mass.metadata.locale.lower().replace("-", "_").split("_", 1)[0]
        if language == "en" or not re.fullmatch(r"[a-z]{2,3}", language):
            return texts
        try:
            catalog = await load_json_dict(str(directory / f"{language}.json"))
            translated = catalog["media"][section]
            return {key: {**values, **translated.get(key, {})} for key, values in texts.items()}
        except FileNotFoundError:
            return texts
        except (OSError, ValueError, TypeError, KeyError) as err:
            self.logger.warning("Failed to load Last.fm media texts for %s: %s", language, err)
            return texts

    async def _build_recommendation_items(
        self,
        item_id: str,
        *,
        genre_profile: GenreProfile | None = None,
        discovery: LastFMDiscovery | None = None,
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Build one statistics or discovery folder within the selected user's context.

        :param item_id: The folder identifier returned by get_recommendations.
        """
        discovery = discovery if discovery is not None else LastFMDiscovery(self)
        collections = LastFMCollections(discovery, genre_profile=genre_profile)
        if item_id == "user_album_recommendations":
            return UniqueList(await collections.get_personal_albums())
        if item_id in PLAYLIST_FAMILIES.values():
            recipes = await collections.get_playlist_specs(item_id)
            if item_id == "global_mood_playlists":
                texts = await self._get_media_texts("mood_playlists")
                recipes = [
                    replace(
                        recipe,
                        name=texts[recipe.item_id.removeprefix("global_mood_playlist_")]["name"],
                    )
                    for recipe in recipes
                ]
            return UniqueList(self._playlist(recipe) for recipe in recipes)
        if item_id in {folder_id for folder_id, _name in EXTRA_FOLDERS} or item_id.startswith(
            tuple(f"{prefix}_" for prefix, _label in GENRE_FOLDER_FAMILIES)
        ):
            return UniqueList(await collections.get_folder_items(item_id))
        for folder in DISCOVERY_FOLDERS:
            if folder.item_id == item_id:
                return UniqueList(await discovery.build_items(folder))
        for folder_id, media_type, _name in TOP_ITEMS_FOLDERS:
            if item_id != folder_id:
                continue
            started = perf_counter()
            self.logger.debug(
                "Building Last.fm folder=%s source=ma_statistics media_type=%s period=month limit=%d",
                folder_id,
                media_type.value,
                TOP_ITEMS_LIMIT,
            )
            try:
                rows = await self.mass.statistics.get_top_items(
                    media_type=media_type, period="month", limit=TOP_ITEMS_LIMIT
                )
            except MusicAssistantError as err:
                self.logger.debug(
                    "Last.fm folder build failed folder=%s error_type=%s elapsed=%.3fs",
                    folder_id,
                    type(err).__name__,
                    perf_counter() - started,
                )
                raise
            self.logger.debug(
                "Last.fm folder source received folder=%s rows=%d", folder_id, len(rows)
            )
            items: UniqueList[MediaItemType | ItemMapping | BrowseFolder] = UniqueList(
                entry.item for entry in rows if entry.item.available
            )
            unavailable = sum(not entry.item.available for entry in rows)
            self.logger.debug(
                "Last.fm folder build completed folder=%s received=%d unavailable=%d "
                "duplicates=%d items=%d reason=%s elapsed=%.3fs",
                folder_id,
                len(rows),
                unavailable,
                len(rows) - unavailable - len(items),
                len(items),
                "ready" if items else "no_available_items" if rows else "no_history",
                perf_counter() - started,
            )
            return items
        self.logger.debug("Last.fm folder build skipped reason=unknown_folder")
        return UniqueList()

    async def _create_seasonal_folder(self) -> RecommendationFolder:
        """Create the localized seasonal folder before resolving its playlists."""
        texts = await self._get_media_texts("recommendations")
        text = texts[SEASONAL_PLAYLIST_FOLDER]
        return RecommendationFolder(
            item_id=SEASONAL_PLAYLIST_FOLDER,
            provider=self.instance_id,
            name=text["name"],
            subtitle=text["subtitle"],
        )

    async def _build_seasonal_folder(
        self,
        folder: RecommendationFolder,
        collections: LastFMCollections,
        playlists: dict[str, tuple[Playlist, list[Track]]],
    ) -> None:
        """Build each active season's main mix and shuffled subtags within its quota."""
        groups = collections.get_seasonal_playlist_groups()
        providers = self.mass.music.get_unique_providers()
        seen_sources: set[tuple[str, str]] = set()
        for index, (main, *subtags) in enumerate(groups):
            is_secondary = index > 0
            remaining = SEASONAL_PLAYLIST_LIMIT
            if len(groups) > 1:
                remaining = (
                    SEASONAL_SECONDARY_LIMIT
                    if is_secondary
                    else SEASONAL_PLAYLIST_LIMIT - SEASONAL_SECONDARY_LIMIT
                )
            shuffle(subtags)
            for recipe in (main, *subtags):
                if remaining == 0:
                    break
                try:
                    if recipe is main:
                        tracks = await collections.get_playlist_tracks(recipe.item_id)
                    elif providers and recipe.tag:
                        tracks = await self._get_seasonal_source_tracks(
                            recipe.tag, providers, seen_sources
                        )
                    else:
                        break
                except MediaNotFoundError:
                    tracks = []
                if tracks or (is_secondary and recipe is main):
                    remaining -= 1
                if not tracks:
                    continue
                playlist = self._playlist(recipe)
                await self._set_playlist_cover(
                    playlist,
                    tracks,
                    SEASONAL_PLAYLIST_FOLDER,
                    season_seed=main.tag or "",
                    color_index=len(folder.items),
                )
                playlists[recipe.item_id] = (playlist, tracks)
                folder.items.append(playlist)

    async def _get_seasonal_source_tracks(
        self, tag: str, providers: list[str], seen_sources: set[tuple[str, str]]
    ) -> list[Track]:
        """Use all playable tracks from a qualifying source among the top search hits."""
        results = await retry_on_timeout(
            partial(
                self.mass.music.search,
                tag,
                media_types=[MediaType.PLAYLIST],
                limit=SEASONAL_SOURCE_LIMIT,
                providers=providers,
            )
        )
        candidates = results.playlists[:SEASONAL_SOURCE_LIMIT]
        shuffle(candidates)
        for source in candidates:
            key = (source.provider, source.item_id)
            if not source.available or key in seen_sources:
                continue
            seen_sources.add(key)
            try:
                items = await retry_on_timeout(
                    partial(
                        self.mass.music.playlists.tracks, source.item_id, source.provider, limit=0
                    )
                )
            except MediaNotFoundError:
                continue
            tracks = [track for track in items if isinstance(track, Track) and track.available]
            if len(tracks) >= SEASONAL_SOURCE_MIN_TRACKS:
                return [
                    replace(track, position=position) for position, track in enumerate(tracks, 1)
                ]
        return []

    @with_request_priority(RequestPriority.LOW)
    async def _refresh_recommendations(self) -> None:
        """Rebuild all folders and playlists using the selected MA user's listening data."""
        async with self._refresh_lock:
            if self._is_unloading:
                return
            user_id = self.get_setup_value(CONF_RECOMMENDATION_USER_ID)
            if not isinstance(user_id, str) or not user_id.strip():
                raise AuthenticationFailed("Select a Music Assistant user for recommendations")
            user = await self.mass.webserver.auth.get_user(user_id)
            if user is None or not user.enabled:
                raise AuthenticationFailed("The selected Music Assistant user is not available")
            started = perf_counter()
            resolution_state = ResolutionState()
            self.logger.debug("Building Last.fm recommendations user_id=%s", user_id)
            try:
                with _recommendation_user_context(user):
                    collections = LastFMCollections(LastFMDiscovery(self, state=resolution_state))
                    genre_profile = await collections.get_genre_profile()
                    genre_profile = replace(
                        genre_profile, explore_genres=await collections.get_explore_genres()
                    )
                    candidates = await self._get_recommendation_folders(genre_profile=genre_profile)
                    failed_count = await self._refresh_folders(
                        candidates, collections, genre_profile, resolution_state, user_id
                    )
            except MusicAssistantError as err:
                self.logger.warning(
                    "Last.fm recommendations refresh failed error_type=%s elapsed=%.3fs",
                    type(err).__name__,
                    perf_counter() - started,
                )
                raise
            if self._is_unloading:
                return
            self.logger.log(
                logging.WARNING if failed_count else logging.DEBUG,
                "Last.fm recommendations published folders=%d playlists=%d "
                "failed_folders=%d elapsed=%.3fs",
                len(self._recommendation_folders),
                len(self._resolved_virtual_playlists),
                failed_count,
                perf_counter() - started,
            )

    async def _refresh_folders(
        self,
        candidates: list[RecommendationFolder],
        seasonal_collections: LastFMCollections,
        genre_profile: GenreProfile,
        resolution_state: ResolutionState,
        user_id: str,
    ) -> int:
        """Publish usable results and fall back only when a folder produces none."""
        published = (
            {folder.item_id: folder for folder in self._recommendation_folders}
            if self._recommendation_user_id == user_id
            else {}
        )
        planned = [*(folder.item_id for folder in candidates), SEASONAL_PLAYLIST_FOLDER]
        obsolete = published.keys() - set(planned)
        order = [*planned, *(folder_id for folder_id in published if folder_id in obsolete)]
        retained_covers = self._published_cover_paths()
        failed_count = 0
        discovery = LastFMDiscovery(self, state=resolution_state)
        collections = LastFMCollections(discovery, genre_profile=genre_profile)
        for candidate in [*candidates, None]:
            if self._is_unloading:
                return failed_count
            folder_id = candidate.item_id if candidate is not None else SEASONAL_PLAYLIST_FOLDER
            started = perf_counter()
            staged: dict[str, tuple[Playlist, list[Track]]] = {}
            resolution_state.has_incomplete_searches = False
            failure: Exception | None = None
            folder = candidate
            try:
                if folder is None:
                    self.logger.debug("Last.fm folder build started folder=%s", folder_id)
                    folder = await self._create_seasonal_folder()
                    await self._build_seasonal_folder(folder, seasonal_collections, staged)
                else:
                    self.logger.info("Last.fm folder build started folder=%s", folder_id)
                    await self._prepare_folder_playlists(
                        folder, collections, discovery, genre_profile, staged
                    )
            except Exception as err:  # noqa: BLE001
                failure = err
            if self._is_unloading:
                return failed_count
            playable_ids = {item_id for item_id, (_playlist, tracks) in staged.items() if tracks}
            usable_items = (
                UniqueList(
                    item
                    for item in folder.items
                    if not isinstance(item, Playlist) or item.item_id in playable_ids
                )
                if folder is not None
                else UniqueList()
            )
            if not usable_items and resolution_state.has_incomplete_searches and failure is None:
                failure = ResourceTemporarilyUnavailable("Music source resolution incomplete")
            if failure is not None:
                self._record_folder_failure(
                    folder_id,
                    failure,
                    "published_partial"
                    if usable_items
                    else "retained_previous"
                    if folder_id in published
                    else "omitted",
                    perf_counter() - started,
                )
                failed_count += 1
            if folder is None or (
                not usable_items
                and (failure is not None or folder_id in published or candidate is None)
            ):
                continue
            if usable_items:
                folder.items = usable_items
            published[folder_id] = folder
            self._publish_folders(user_id, order, published, staged)
            self.logger.info(
                "Last.fm folder build completed folder=%s items=%d "
                "playlists=%d playlist_tracks=%d elapsed=%.3fs",
                folder_id,
                len(folder.items),
                len(staged),
                sum(len(tracks) for _playlist, tracks in staged.values()),
                perf_counter() - started,
            )
        if obsolete:
            for folder_id in obsolete:
                del published[folder_id]
            self._publish_folders(user_id, order, published, {})
        await self._remove_obsolete_covers(retained_covers | self._published_cover_paths())
        return failed_count

    def _record_folder_failure(
        self,
        folder_id: str,
        err: Exception,
        action: str,
        elapsed: float,
    ) -> None:
        """Report the failing folder without logging exception values from external sources."""
        error_type = type(err).__name__
        self.logger.warning(
            "Last.fm folder build failed folder=%s error_type=%s action=%s elapsed=%.3fs",
            folder_id,
            error_type,
            action,
            elapsed,
        )
        if err.__traceback__ is not None and self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Last.fm folder failure stack folder=%s\n%s",
                folder_id,
                "\n".join(
                    f"{frame.f_code.co_filename}:{line} in {frame.f_code.co_name}"
                    for frame, line in walk_tb(err.__traceback__)
                ),
            )
        self.mass.tasks.add_task_failure(
            f"{REFRESH_TASK_ID}_{self.instance_id}", f"{folder_id}: {error_type}"
        )

    def _publish_folders(
        self,
        user_id: str,
        order: list[str],
        published: dict[str, RecommendationFolder],
        staged: dict[str, tuple[Playlist, list[Track]]],
    ) -> None:
        """Expose rows and their playable contents together, with no cross-user fallback."""
        available = (
            self._resolved_virtual_playlists | staged
            if self._recommendation_user_id == user_id
            else staged
        )
        folders = [published[folder_id] for folder_id in order if folder_id in published]
        self._resolved_virtual_playlists = {
            item.item_id: available[item.item_id]
            for folder in folders
            for item in folder.items
            if isinstance(item, Playlist) and item.item_id in available
        }
        self._recommendation_folders = folders
        self._recommendation_user_id = user_id

    def _published_cover_paths(self) -> set[str]:
        """Return the images referenced by currently published playlists."""
        return {
            image.path
            for playlist, _tracks in self._resolved_virtual_playlists.values()
            for image in playlist.metadata.images or ()
        }

    async def _prepare_folder_playlists(
        self,
        folder: RecommendationFolder,
        collections: LastFMCollections,
        discovery: LastFMDiscovery,
        genre_profile: GenreProfile,
        staged: dict[str, tuple[Playlist, list[Track]]],
    ) -> None:
        """Resolve one folder and stage its virtual playlists for publication."""
        prepared_tracks: dict[str, list[Track]] = {}
        if folder.item_id == "user_genre_playlists_monthly":
            completed = await collections.get_personal_genre_playlists()
            folder.items = UniqueList(self._playlist(recipe) for recipe, _tracks in completed)
            prepared_tracks = {recipe.item_id: tracks for recipe, tracks in completed}
        else:
            folder.items = await self._build_recommendation_items(
                folder.item_id, genre_profile=genre_profile, discovery=discovery
            )
        color_index = 0
        for item in folder.items:
            if isinstance(item, Playlist) and item.item_id not in staged:
                tracks = (
                    prepared_tracks[item.item_id]
                    if item.item_id in prepared_tracks
                    else await collections.get_playlist_tracks(item.item_id)
                )
                if folder.item_id in FEATURING_COVER_FOLDERS:
                    await self._set_playlist_cover(
                        item, tracks, folder.item_id, color_index=color_index
                    )
                    color_index += 1
                else:
                    await self._set_playlist_cover(item, tracks, folder.item_id)
                staged[item.item_id] = (item, tracks)

    async def _set_playlist_cover(
        self,
        playlist: Playlist,
        tracks: list[Track],
        folder_id: str,
        *,
        season_seed: str = "",
        color_index: int = 0,
    ) -> None:
        """Attach the server cover for a prepared playlist."""
        dark_payload = None
        if folder_id == SEASONAL_PLAYLIST_FOLDER:
            artist = next((artist for track in tracks for artist in (track.artists or ())), None)
            portrait = await self._read_portrait(artist)
            layout_seed = getrandbits(64)
            payload = await asyncio.to_thread(
                build_circle_with_motifs_cover_png,
                playlist.name,
                season_seed=season_seed,
                portrait=portrait,
                color_index=color_index,
                layout_seed=layout_seed,
            )
            dark_payload = await asyncio.to_thread(
                build_circle_with_motifs_cover_png,
                playlist.name,
                season_seed=season_seed,
                portrait=portrait,
                color_index=color_index,
                layout_seed=layout_seed,
                is_dark=True,
            )
        elif folder_id == "global_mood_playlists":
            mood_key = playlist.item_id.removeprefix("global_mood_playlist_")
            payload = await asyncio.to_thread(build_mood_cover_png, mood_key)
            dark_payload = await asyncio.to_thread(build_mood_cover_png, mood_key, is_dark=True)
        elif folder_id in FEATURING_COVER_FOLDERS:
            payload, dark_payload = await self._render_featuring_covers(
                playlist, tracks, color_index=color_index
            )
        else:
            payload = await self._render_track_cover(playlist, tracks)
        digest = sha256(payload)
        if dark_payload is not None:
            digest.update(sha256(dark_payload).digest())
        prefix = THEMED_COVER_PREFIX if dark_payload is not None else ""
        stem = prefix + digest.hexdigest()
        filename = f"{stem}.png"
        covers = {filename: payload}
        if dark_payload is not None:
            covers[f"{stem}-dark.png"] = dark_payload

        def write_cover() -> None:
            directory = self._cover_directory()
            directory.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=directory) as temporary:
                for name, data in covers.items():
                    image_path = directory / name
                    if not image_path.exists():
                        temporary_path = Path(temporary) / name
                        temporary_path.write_bytes(data)
                        temporary_path.replace(image_path)

        try:
            await asyncio.to_thread(write_cover)
        except OSError as err:
            raise ResourceTemporarilyUnavailable("The playlist cover could not be stored") from err
        playlist.metadata.images = UniqueList(
            [
                MediaItemImage(type=ImageType.THUMB, path=name, provider=self.instance_id)
                for name in covers
            ]
        )

    async def _render_track_cover(self, playlist: Playlist, tracks: list[Track]) -> bytes:
        """Render the playlist name above available track artwork."""
        images: list[bytes] = []
        seen_sources: set[tuple[str, str]] = set()
        for track in tracks:
            image = track.image
            if image is None or (image.provider, image.path) in seen_sources:
                continue
            if len(seen_sources) >= 8:
                break
            seen_sources.add((image.provider, image.path))
            data = await self._read_cover_image(image)
            if data and data not in images:
                images.append(data)
            if len(images) == 4:
                break
        return await asyncio.to_thread(build_split_cover_png, playlist.name, images, "")

    async def _render_featuring_covers(
        self, playlist: Playlist, tracks: list[Track], *, color_index: int
    ) -> tuple[bytes, bytes]:
        """Use the seed artist's name and portraits from the prepared tracks."""
        seed = playlist.name.removeprefix("Featuring ")
        seed_key = seed.casefold()
        title = f"Ft. {seed}"
        artists: dict[str, Artist | ItemMapping] = {}
        for track in tracks:
            for artist in track.artists:
                key = artist.name.casefold()
                if key == seed_key or len(artists.keys() - {seed_key}) < 2:
                    artists.setdefault(key, artist)
            if seed_key in artists and len(artists) == 3:
                break
        lead = artists.pop(seed_key, None)
        supporting = iter(artists.values())
        portraits = (
            await self._read_portrait(lead),
            await self._read_portrait(next(supporting, None)),
            await self._read_portrait(next(supporting, None)),
        )
        return (
            await asyncio.to_thread(
                build_three_circle_cover_png, title, portraits, color_index=color_index
            ),
            await asyncio.to_thread(
                build_three_circle_cover_png,
                title,
                portraits,
                color_index=color_index,
                is_dark=True,
            ),
        )

    async def _read_portrait(self, artist: Artist | ItemMapping | None) -> bytes | None:
        """Resolve one known artist reference only when its thumbnail is missing."""
        if artist is None:
            return None
        if isinstance(artist, Artist) and artist.image:
            return await self._read_cover_image(artist.image)
        try:
            item = await self.mass.music.get_item_by_uri(artist.uri)
        except (MediaNotFoundError, ProviderUnavailableError) as err:
            self.logger.debug("Last.fm portrait unavailable error_type=%s", type(err).__name__)
            return None
        if isinstance(item, Artist) and item.image:
            return await self._read_cover_image(item.image)
        return None

    async def _read_cover_image(self, image: MediaItemImage) -> bytes | None:
        """Read an existing thumbnail, skipping expected artwork failures."""
        try:
            return await get_image_thumb(
                self.mass, image.path, 600, image.provider, image_format="PNG"
            )
        except (OSError, ClientError, MediaNotFoundError, ProviderUnavailableError) as err:
            self.logger.debug("Last.fm cover source unavailable error_type=%s", type(err).__name__)
            return None

    async def _remove_obsolete_covers(self, retained_covers: set[str]) -> None:
        """Keep current and previous generation artwork without unbounded daily growth."""

        def remove_covers() -> None:
            for image_path in self._cover_directory().glob("*.png"):
                if image_path.name not in retained_covers:
                    image_path.unlink(missing_ok=True)

        try:
            await asyncio.to_thread(remove_covers)
        except OSError as err:
            self.logger.warning("Last.fm cover cleanup failed error_type=%s", type(err).__name__)

    def _cover_directory(self) -> Path:
        """Return the instance-isolated directory inside the MA image cache."""
        return (
            Path(self.mass.cache_path)
            / "collage_images"
            / "lastfm_recommendations_enhanced"
            / sha256(self.instance_id.encode()).hexdigest()
        )

    def _playlist(self, recipe: PlaylistSpec) -> Playlist:
        """Expose a read-only recipe without changing favorites, history or the library."""
        playlist = Playlist(
            item_id=recipe.item_id,
            provider=self.instance_id,
            name=recipe.name,
            provider_mappings={
                ProviderMapping(
                    item_id=recipe.item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
            owner="Last.fm Recommendations Enhanced",
            is_editable=False,
            is_dynamic=True,
        )
        playlist.metadata.links = {MediaItemLink(type=LinkType.LASTFM, url="https://www.last.fm/")}
        return playlist


async def get_recommendation_user_entry(mass: MusicAssistant) -> ConfigEntry:
    """Offer enabled MA users for setup and the provider's configuration page."""
    users = await mass.webserver.auth.list_users()
    return ConfigEntry(
        key=CONF_RECOMMENDATION_USER_ID,
        type=ConfigEntryType.STRING,
        required=True,
        options=[
            ConfigValueOption(user.user_id, title=user.display_name or user.username)
            for user in users
            if user.enabled
        ],
    )


@contextmanager
def _recommendation_user_context(user: User | None) -> Iterator[None]:
    """Scope recommendation work to its MA user and restore any requesting-user context."""
    user_token = current_user.set(user)
    impersonation_token = impersonated_user.set(None)
    try:
        yield
    finally:
        impersonated_user.reset(impersonation_token)
        current_user.reset(user_token)
