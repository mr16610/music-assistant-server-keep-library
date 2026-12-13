"""Tests for removing what a music source synced, once its library sync is turned off."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.enums import MediaType, ProviderFeature, ProviderType
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
)
from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track, UniqueList

from music_assistant.constants import CONF_LOG_LEVEL, DB_TABLE_LOST_PROVIDER_MAPPINGS
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import CACHE_CATEGORY_PREV_LIBRARY_IDS, MusicProvider

APPLE_INSTANCE = "apple_music--IjKl9012"
SPOTIFY_INSTANCE = "spotify--EfGh5678"
FS_INSTANCE = "filesystem_local--MnOp3456"
TIDAL_INSTANCE = "tidal--AbCd1234"


@pytest.fixture(name="music_mass")
def music_mass_fixture(music_mass_with_audio_analysis: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance, whose cache has no store of its own."""
    music_mass_with_audio_analysis.cache.delete = AsyncMock()  # type: ignore[method-assign]
    return music_mass_with_audio_analysis


class _Source(MusicProvider):
    """A music source whose library type and streaming flag a test chooses."""

    streaming: bool = True

    @property
    def is_streaming_provider(self) -> bool:
        """Return the streaming flag the test chose."""
        return self.streaming


def _source(mass: MusicAssistant, instance_id: str, *, streaming: bool = True) -> _Source:
    """Return a loaded-looking music source that holds artists in its library."""
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = instance_id.split("--", maxsplit=1)[0]
    config = MagicMock()
    config.instance_id = instance_id
    config.domain = manifest.domain
    config.name = manifest.domain
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == CONF_LOG_LEVEL else default
    )
    source = _Source(mass, manifest, config, supported_features={ProviderFeature.LIBRARY_ARTISTS})
    source.streaming = streaming
    return source


def _mapping(instance_id: str, item_id: str, *, in_library: bool = True) -> ProviderMapping:
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        in_library=in_library,
    )


async def _add_artist(mass: MusicAssistant, name: str, *mappings: ProviderMapping) -> int:
    """Add an artist to the library with the given provider mappings; return its id."""
    first = next(iter(mappings))
    artist = Artist(
        item_id=first.item_id,
        provider=first.provider_instance,
        name=name,
        provider_mappings=set(mappings),
    )
    return int((await mass.music.artists.add_item_to_library(artist)).item_id)


async def _listed_artist_ids(mass: MusicAssistant) -> set[int]:
    return {int(item.item_id) for item in await mass.music.artists.library_items()}


async def test_streaming_source_removes_only_what_no_other_source_holds(
    music_mass: MusicAssistant,
) -> None:
    """Items only the source holds leave the library; shared and unsynced items stay."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    only_apple = await _add_artist(mass, "Only Apple", _mapping(APPLE_INSTANCE, "a1"))
    shared = await _add_artist(
        mass,
        "Shared",
        _mapping(APPLE_INSTANCE, "a2"),
        _mapping(SPOTIFY_INSTANCE, "s2"),
    )
    # an artist that Apple Music only credits, without holding it in its library
    credited = await _add_artist(
        mass,
        "Credited",
        _mapping(APPLE_INSTANCE, "a3", in_library=False),
        _mapping(SPOTIFY_INSTANCE, "s3"),
    )
    other = await _add_artist(mass, "Spotify only", _mapping(SPOTIFY_INSTANCE, "s4"))

    removed, kept = await apple.remove_library_items(MediaType.ARTIST)

    assert (removed, kept) == (1, 1)
    assert await _listed_artist_ids(mass) == {shared, credited, other}
    # a streaming source keeps the record and its mapping for the metadata
    gone = await mass.music.artists.get_library_item(only_apple)
    assert {(m.provider_instance, m.in_library) for m in gone.provider_mappings} == {
        (APPLE_INSTANCE, False)
    }
    still = await mass.music.artists.get_library_item(shared)
    assert {(m.provider_instance, m.in_library) for m in still.provider_mappings} == {
        (APPLE_INSTANCE, False),
        (SPOTIFY_INSTANCE, True),
    }
    # turning the sync back on imports the whole library again
    mass.cache.delete.assert_awaited_once_with(  # type: ignore[attr-defined]
        key=MediaType.ARTIST.value,
        provider=APPLE_INSTANCE,
        category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
    )


async def test_running_again_finds_nothing_left_to_remove(music_mass: MusicAssistant) -> None:
    """A second run touches nothing: the source no longer holds anything in the library."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    await _add_artist(mass, "Only Apple", _mapping(APPLE_INSTANCE, "a1"))

    assert await apple.remove_library_items(MediaType.ARTIST) == (1, 0)
    assert await apple.remove_library_items(MediaType.ARTIST) == (0, 0)


async def test_local_source_keeps_the_items_it_still_has(
    music_mass: MusicAssistant,
) -> None:
    """For a non-streaming source the items leave the library, but nothing is deleted."""
    mass = music_mass
    files = _source(mass, FS_INSTANCE, streaming=False)
    only_files = await _add_artist(mass, "Only files", _mapping(FS_INSTANCE, "f1"))
    shared = await _add_artist(
        mass, "Shared", _mapping(FS_INSTANCE, "f2"), _mapping(SPOTIFY_INSTANCE, "s2")
    )
    # a track by that artist, saved on Spotify: removing the artist must not take it along
    artist = await mass.music.artists.get_library_item(only_files)
    track = await mass.music.tracks.add_item_to_library(
        Track(
            item_id="s-track",
            provider=SPOTIFY_INSTANCE,
            name="Saved on Spotify",
            duration=200,
            artists=UniqueList([artist]),
            provider_mappings={_mapping(SPOTIFY_INSTANCE, "s-track")},
        )
    )

    assert await files.remove_library_items(MediaType.ARTIST) == (1, 1)

    assert await _listed_artist_ids(mass) == {shared}
    gone = await mass.music.artists.get_library_item(only_files)
    assert {(m.provider_instance, m.in_library) for m in gone.provider_mappings} == {
        (FS_INSTANCE, False)
    }
    assert [t.item_id for t in await mass.music.tracks.library_items()] == [track.item_id]


async def test_turning_off_a_sync_leaves_an_album_kept_from_a_removed_source(
    music_mass: MusicAssistant,
) -> None:
    """An album kept when another service was removed stays when this sync is turned off."""
    mass = music_mass
    tidal = _source(mass, TIDAL_INSTANCE)
    album = await mass.music.albums.add_item_to_library(
        Album(
            item_id="t-album",
            provider=TIDAL_INSTANCE,
            name="Kept Album",
            provider_mappings={_mapping(TIDAL_INSTANCE, "t-album")},
        )
    )
    album_id = int(album.item_id)
    # it was saved on Spotify too, which was removed with its library kept
    await mass.music.albums.retain_item(album_id, source="provider_removed")
    await mass.music.database.insert(
        DB_TABLE_LOST_PROVIDER_MAPPINGS,
        {
            "media_type": "album",
            "item_id": album_id,
            "provider_domain": "spotify",
            "provider_item_id": "s-album",
        },
    )

    assert await tidal.remove_library_items(MediaType.ALBUM) == (1, 0)

    assert [a.item_id for a in await mass.music.albums.library_items()] == [album.item_id]


async def test_nothing_is_written_back_to_the_source(music_mass: MusicAssistant) -> None:
    """Removal stays inside Music Assistant, whatever the sync-back setting says."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    apple.library_remove = AsyncMock()  # type: ignore[method-assign]
    await _add_artist(mass, "Only Apple", _mapping(APPLE_INSTANCE, "a1"))

    await apple.remove_library_items(MediaType.ARTIST)

    apple.library_remove.assert_not_awaited()


def _patch_controller_env(mass: MusicAssistant, source: Any, sync_on: bool = False) -> Any:
    """Patch config and provider lookup for the API command."""
    stack = patch.multiple(
        mass.config,
        can_manage_provider=MagicMock(return_value=True),
        get_provider_config_value=AsyncMock(return_value=sync_on),
    )
    return stack, patch.object(mass, "get_provider", MagicMock(return_value=source))


async def test_command_removes_per_media_type_and_stops_a_running_sync(
    music_mass: MusicAssistant,
) -> None:
    """The API command reports what left and stops the sync task of the type first."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    await _add_artist(mass, "Only Apple", _mapping(APPLE_INSTANCE, "a1"))
    config_patch, provider_patch = _patch_controller_env(mass, apple)
    with (
        config_patch,
        provider_patch,
        patch.object(
            mass.tasks, "unregister_scheduled_task_and_wait", AsyncMock(return_value=True)
        ) as stop_sync,
    ):
        result = await mass.music.remove_provider_library_items(
            APPLE_INSTANCE, [MediaType.ARTIST, MediaType.PODCAST]
        )

    # podcasts are not a library type of this source, so they are skipped
    assert result == {"artist": {"removed": 1, "kept": 0}}
    stop_sync.assert_awaited_once_with(
        f"music_sync_{APPLE_INSTANCE}_artist", clear_persisted_state=False
    )


async def test_command_keeps_the_saved_schedule_of_a_sync_still_registered(
    music_mass: MusicAssistant,
) -> None:
    """Removing what a turned-off sync added keeps that sync's saved schedule."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    await _add_artist(mass, "Only Apple", _mapping(APPLE_INSTANCE, "a1"))
    task_id = f"music_sync_{APPLE_INSTANCE}_artist"
    mass.tasks.register_scheduled_task(
        task_id=task_id,
        name="Apple Music artist sync",
        handler=AsyncMock(),
        schedule=TaskSchedule.hourly(every=12),
    )
    mass.tasks._set_persisted_task_states({task_id: {"paused": True}})
    config_patch, provider_patch = _patch_controller_env(mass, apple)
    with config_patch, provider_patch:
        await mass.music.remove_provider_library_items(APPLE_INSTANCE, [MediaType.ARTIST])

    assert task_id in mass.tasks._get_persisted_task_states()


async def test_command_refuses_while_the_sync_is_still_on(music_mass: MusicAssistant) -> None:
    """The command only removes a media type whose library sync is turned off."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    artist = await _add_artist(mass, "Only Apple", _mapping(APPLE_INSTANCE, "a1"))
    config_patch, provider_patch = _patch_controller_env(mass, apple, sync_on=True)
    with config_patch, provider_patch, pytest.raises(InvalidDataError):
        await mass.music.remove_provider_library_items(APPLE_INSTANCE, [MediaType.ARTIST])

    assert artist in await _listed_artist_ids(mass)


async def test_command_refuses_a_source_the_user_does_not_manage(
    music_mass: MusicAssistant,
) -> None:
    """A user may only clean up the music sources they manage."""
    mass = music_mass
    with (
        patch.object(mass.config, "can_manage_provider", MagicMock(return_value=False)),
        pytest.raises(InsufficientPermissions),
    ):
        await mass.music.remove_provider_library_items(APPLE_INSTANCE, [MediaType.ARTIST])


async def test_command_waits_for_a_source_that_is_reloading(music_mass: MusicAssistant) -> None:
    """Saving the settings reloads the source, so the command waits until it is back."""
    mass = music_mass
    apple = _source(mass, APPLE_INSTANCE)
    lookups = iter([None, None, apple])
    with (
        patch.multiple(
            mass.config,
            can_manage_provider=MagicMock(return_value=True),
            get_provider_config_value=AsyncMock(return_value=False),
        ),
        patch.object(mass, "get_provider", MagicMock(side_effect=lambda *_a, **_k: next(lookups))),
        patch("music_assistant.controllers.music.controller.asyncio.sleep", AsyncMock()),
        patch.object(
            mass.tasks, "unregister_scheduled_task_and_wait", AsyncMock(return_value=True)
        ),
    ):
        result = await mass.music.remove_provider_library_items(APPLE_INSTANCE, [MediaType.ARTIST])

    assert result == {"artist": {"removed": 0, "kept": 0}}
