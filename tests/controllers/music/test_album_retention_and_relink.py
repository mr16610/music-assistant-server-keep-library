"""Tests for provider-independent album retention, safe relinking, confirmation, and undo."""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.access import ProviderAccess
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import (
    EventType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import (
    CONF_PROVIDERS,
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_LIBRARY_RETENTION,
    DB_TABLE_LOST_PROVIDER_MAPPINGS,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.controllers.music.constants import (
    CONF_DELETED_PROVIDERS,
    LOST_LOOKUP_ATTEMPTS,
)
from music_assistant.controllers.music.media import tracks as tracks_module
from music_assistant.controllers.music.migrations import _migrate_library_retention
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.helpers.playlists import parse_m3u
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.builtin import BuiltinProvider

TIDAL_INSTANCE = "tidal--AbCd1234"
SPOTIFY_INSTANCE = "spotify--EfGh5678"
APPLE_INSTANCE = "apple_music--IjKl9012"
FS_INSTANCE = "filesystem_local--MnOp3456"


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_audio_analysis: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a real audio analysis database."""
    return music_mass_with_audio_analysis


def _make_album(
    item_id: str,
    provider_instance: str,
    provider_domain: str,
    name: str,
    artist_name: str,
    *,
    in_library: bool = True,
    year: int | None = 1990,
    version: str = "",
    image_url: str | None = "https://resources.tidal.com/images/cover.jpg",
    external_ids: set[tuple[ExternalID, str]] | None = None,
) -> Album:
    """Build a synthetic provider Album."""
    artist = Artist(
        item_id=f"artist-{artist_name.lower().replace(' ', '-')}",
        provider=provider_instance,
        name=artist_name,
        provider_mappings={
            ProviderMapping(
                item_id=f"artist-{artist_name.lower().replace(' ', '-')}",
                provider_domain=provider_domain,
                provider_instance=provider_instance,
                available=True,
                in_library=in_library,
            )
        },
    )
    album = Album(
        item_id=item_id,
        provider=provider_instance,
        name=name,
        version=version,
        year=year,
        artists=UniqueList([artist]),
        external_ids=external_ids or set(),
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=provider_domain,
                provider_instance=provider_instance,
                available=True,
                in_library=in_library,
            )
        },
    )
    if image_url:
        album.metadata.images = UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=image_url,
                    provider=provider_instance,
                    remotely_accessible=image_url.startswith("http"),
                )
            ]
        )
    return album


def _make_fake_streaming_provider(
    instance_id: str,
    domain: str,
    name: str,
    albums: list[Album],
) -> MagicMock:
    """Create a synthetic streaming MusicProvider mock backed by an in-memory album list."""
    prov = MagicMock(spec=MusicProvider)
    prov.instance_id = instance_id
    prov.domain = domain
    prov.name = name
    prov.type = ProviderType.MUSIC
    prov.available = True
    prov.is_streaming_provider = True
    prov.supported_media_types = {MediaType.ALBUM, MediaType.ARTIST, MediaType.TRACK}
    prov.supported_features = {ProviderFeature.SEARCH}

    albums_by_id = {album.item_id: album for album in albums}

    async def _search(_search_query: str, _media_types: Any, limit: int = 5) -> Any:
        result = MagicMock()
        result.albums = list(albums)[:limit]
        result.artists = []
        result.tracks = []
        result.playlists = []
        result.audiobooks = []
        result.podcasts = []
        result.radio = []
        return result

    async def _get_album(prov_album_id: str) -> Album:
        if prov_album_id not in albums_by_id:
            raise MediaNotFoundError(f"Album {prov_album_id} not found on {instance_id}")
        return albums_by_id[prov_album_id]

    async def _get_album_tracks(_prov_album_id: str) -> list[Track]:
        return []

    prov.search = AsyncMock(side_effect=_search)
    prov.get_album = AsyncMock(side_effect=_get_album)
    prov.get_album_tracks = AsyncMock(side_effect=_get_album_tracks)
    return prov


@pytest.mark.parametrize("keep", [True, False])
async def test_source_removal_choice_preserves_shared_tracks(
    mass: MusicAssistant, keep: bool
) -> None:
    """Apply the dialog choice without cascading into tracks from a different source."""
    source = TIDAL_INSTANCE
    album = _make_album("album", source, "tidal", "Saved album", "Saved artist")
    artist = await mass.music.artists.add_item_to_library(album.artists[0])
    saved_album = await mass.music.albums.add_item_to_library(album)
    track = Track(
        item_id="track",
        provider=source,
        name="Saved track",
        artists=album.artists,
        album=album,
        provider_mappings={
            ProviderMapping(
                item_id="track", provider_instance=source, provider_domain="tidal", in_library=True
            )
        },
    )
    saved_track = await mass.music.tracks.add_item_to_library(track)
    track.item_id = "shared"
    track.name = "Shared track"
    track.provider_mappings = {
        ProviderMapping(
            item_id="shared", provider_instance=source, provider_domain="tidal", in_library=True
        ),
        ProviderMapping(
            item_id="shared",
            provider_instance=APPLE_INSTANCE,
            provider_domain="apple_music",
            in_library=False,
        ),
    }
    shared_track = await mass.music.tracks.add_item_to_library(track)
    config_key = f"{CONF_PROVIDERS}/{source}"
    mass.config.set(config_key, {"domain": "tidal", "type": ProviderType.MUSIC.value})
    with patch.object(mass.webserver.auth, "cleanup_user_shortcuts", new_callable=AsyncMock):
        await mass.config.remove_provider_config(source, keep_library=keep)
    await mass.music._cleanup_database()

    for item, controller in (
        (saved_album, mass.music.albums),
        (saved_track, mass.music.tracks),
        (artist, mass.music.artists),
    ):
        listed = {entry.item_id for entry in await controller.library_items()}
        assert (item.item_id in listed) == keep
        if keep or controller is not mass.music.tracks:
            # the album and artist also stay for the shared track, unlisted when discarded
            retained = await controller.get_library_item(item.item_id)
            assert not retained.available
            assert not retained.provider_mappings
        else:
            with pytest.raises(MediaNotFoundError):
                await controller.get_library_item(item.item_id)

    assert shared_track.item_id in {
        entry.item_id for entry in await mass.music.tracks.library_items()
    }
    shared = await mass.music.tracks.get_library_item(shared_track.item_id)
    assert {mapping.provider_instance for mapping in shared.provider_mappings} == {APPLE_INSTANCE}
    assert shared.album is not None
    assert shared.album.name == "Saved album"
    assert [a.name for a in shared.artists] == ["Saved artist"]


def _make_track(
    item_id: str,
    name: str,
    album: Album,
    artists: list[Artist],
    mappings: list[tuple[str, str, bool]],
) -> Track:
    """
    Build a synthetic provider Track.

    :param item_id: The provider item id, used for every mapping.
    :param name: The track name.
    :param album: The track's album.
    :param artists: The track's artists.
    :param mappings: (provider_instance, provider_domain, in_library) of each mapping.
    """
    return Track(
        item_id=item_id,
        provider=mappings[0][0],
        name=name,
        artists=UniqueList(artists),
        album=album,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_instance=instance,
                provider_domain=domain,
                in_library=in_library,
            )
            for instance, domain, in_library in mappings
        },
    )


async def _dangling_relations(mass: MusicAssistant) -> int:
    """Return the number of track relations that point to a deleted album or artist."""
    return await mass.music.database.get_count_from_query(
        "SELECT 1 FROM track_artists WHERE artist_id NOT IN (SELECT item_id FROM artists) "
        "UNION ALL SELECT 1 FROM album_tracks WHERE album_id NOT IN (SELECT item_id FROM albums)"
    )


@pytest.mark.parametrize("keep", [True, False])
async def test_removing_a_source_keeps_the_albums_and_artists_of_tracks_that_stay(
    mass: MusicAssistant, keep: bool
) -> None:
    """A track that stays after its source is removed keeps its album and all its artists."""
    source = (SPOTIFY_INSTANCE, "spotify", True)
    kept_album = _make_album("kept-album", SPOTIFY_INSTANCE, "spotify", "Kept", "Album artist")
    guest = _make_album("unused", SPOTIFY_INSTANCE, "spotify", "Unused", "Guest artist").artists[0]
    await mass.music.albums.add_item_to_library(kept_album)
    duet = await mass.music.tracks.add_item_to_library(
        _make_track("duet", "Duet", kept_album, [kept_album.artists[0], guest], [source])
    )
    single = _make_album(
        "single", SPOTIFY_INSTANCE, "spotify", "Single", "Single artist", in_library=False
    )
    elsewhere = await mass.music.tracks.add_item_to_library(
        _make_track(
            "elsewhere",
            "Also on Apple Music",
            single,
            list(single.artists),
            [source, (APPLE_INSTANCE, "apple_music", False)],
        )
    )
    gone_album = _make_album(
        "gone", SPOTIFY_INSTANCE, "spotify", "Gone", "Gone artist", in_library=False
    )
    gone = await mass.music.tracks.add_item_to_library(
        _make_track(
            "gone",
            "Gone",
            gone_album,
            list(gone_album.artists),
            [(SPOTIFY_INSTANCE, "spotify", False)],
        )
    )
    assert gone.album is not None

    await _remove_source(mass, SPOTIFY_INSTANCE, "spotify", keep)
    assert await _dangling_relations(mass) == 0
    await mass.music._cleanup_database()

    stayed = [(elsewhere, "Single", ["Single artist"])]
    if keep:
        stayed.append((duet, "Kept", ["Album artist", "Guest artist"]))
    for track, album_name, artist_names in stayed:
        library_track = await mass.music.tracks.get_library_item(track.item_id)
        assert library_track.album is not None
        assert library_track.album.name == album_name
        assert [a.name for a in library_track.artists] == artist_names
    # the album and artist of the track that stays elsewhere are not added to the library
    assert "Single" not in {a.name for a in await mass.music.albums.library_items()}
    assert "Single artist" not in {a.name for a in await mass.music.artists.library_items()}
    # a track that was not saved goes, and so do the album and artist only it used
    with pytest.raises(MediaNotFoundError):
        await mass.music.tracks.get_library_item(gone.item_id)
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(gone.album.item_id)
    with pytest.raises(MediaNotFoundError):
        await mass.music.artists.get_library_item(gone.artists[0].item_id)


async def test_database_cleanup_removes_albums_and_artists_once_their_tracks_are_gone(
    mass: MusicAssistant,
) -> None:
    """An album and artist kept only for a track go in the cleanup that removes the track."""
    single = _make_album(
        "single", SPOTIFY_INSTANCE, "spotify", "Single", "Single artist", in_library=False
    )
    track = await mass.music.tracks.add_item_to_library(
        _make_track(
            "track",
            "Track",
            single,
            list(single.artists),
            [(SPOTIFY_INSTANCE, "spotify", False), (APPLE_INSTANCE, "apple_music", False)],
        )
    )
    assert track.album is not None
    await _remove_source(mass, SPOTIFY_INSTANCE, "spotify", True)
    await mass.music.database.delete("provider_mappings", {"media_type": "track"})

    await mass.music._cleanup_database()

    for item_id, controller in (
        (track.item_id, mass.music.tracks),
        (track.album.item_id, mass.music.albums),
        (track.artists[0].item_id, mass.music.artists),
    ):
        with pytest.raises(MediaNotFoundError):
            await controller.get_library_item(item_id)


async def _add_track_on_two_albums(
    mass: MusicAssistant, item_id: str, first: Album, second: Album
) -> tuple[Track, int, int]:
    """
    Add a track saved on Apple Music and Spotify whose album is also stored as a second album.

    :param item_id: The provider item id of the track.
    :param first: The album the track is added with.
    :param second: Another copy of the album, stored the way a service's album that does not
        match the library's album is.
    :return: The library track and the library ids of both albums.
    """
    track = await mass.music.tracks.add_item_to_library(
        _make_track(
            item_id,
            f"Song {item_id}",
            first,
            [artist for artist in first.artists if isinstance(artist, Artist)],
            [(APPLE_INSTANCE, "apple_music", True), (SPOTIFY_INSTANCE, "spotify", True)],
        )
    )
    await mass.music.tracks._set_track_album(
        db_id=int(track.item_id), album=second, disc_number=1, track_number=1
    )
    ids = []
    for album in (first, second):
        library_album = await mass.music.albums.get_library_item_by_prov_id(
            album.item_id, album.provider
        )
        assert library_album is not None
        ids.append(int(library_album.item_id))
    assert ids[0] != ids[1]
    return track, ids[0], ids[1]


async def _album_ids_of_track(mass: MusicAssistant, track: Track) -> set[int]:
    """Return the library ids of the albums a library track is on."""
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT album_id FROM {DB_TABLE_ALBUM_TRACKS} WHERE track_id = :track_id",
        {"track_id": int(track.item_id)},
    )
    return {int(row["album_id"]) for row in rows}


@pytest.mark.parametrize("keep", [True, False])
async def test_removing_a_source_drops_an_album_copy_a_track_that_stays_does_not_need(
    mass: MusicAssistant, keep: bool
) -> None:
    """The source's copy of an album goes when the track that stays is on another album."""
    linked = _make_album(
        "linked", APPLE_INSTANCE, "apple_music", "Apple album", "Band", in_library=False
    )
    copy = _make_album(
        "copy", SPOTIFY_INSTANCE, "spotify", "Spotify album", "Band", in_library=False
    )
    track, linked_id, copy_id = await _add_track_on_two_albums(mass, "song", linked, copy)

    await _remove_source(mass, SPOTIFY_INSTANCE, "spotify", keep)

    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(copy_id)
    assert await _album_ids_of_track(mass, track) == {linked_id}
    library_track = await mass.music.tracks.get_library_item(track.item_id)
    assert library_track.album is not None
    assert library_track.album.name == "Apple album"
    assert await _dangling_relations(mass) == 0


async def test_database_cleanup_drops_album_copies_without_mappings_only_when_not_needed(
    mass: MusicAssistant,
) -> None:
    """An album without mappings goes unless one of its tracks has no other album to show."""
    linked = _make_album(
        "linked", APPLE_INSTANCE, "apple_music", "Apple album", "Band", in_library=False
    )
    copy = _make_album(
        "copy", SPOTIFY_INSTANCE, "spotify", "Spotify album", "Band", in_library=False
    )
    track, linked_id, copy_id = await _add_track_on_two_albums(mass, "song", linked, copy)
    first_lost = _make_album(
        "first-lost", SPOTIFY_INSTANCE, "spotify", "First lost", "Band", in_library=False
    )
    second_lost = _make_album(
        "second-lost", SPOTIFY_INSTANCE, "spotify", "Second lost", "Band", in_library=False
    )
    other_track, first_lost_id, second_lost_id = await _add_track_on_two_albums(
        mass, "other", first_lost, second_lost
    )
    # the albums as a removal before this rule left them: in the database without mappings
    for album_id in (copy_id, first_lost_id, second_lost_id):
        await mass.music.database.delete(
            DB_TABLE_PROVIDER_MAPPINGS, {"media_type": "album", "item_id": album_id}
        )

    await mass.music._cleanup_database()

    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(copy_id)
    assert await _album_ids_of_track(mass, track) == {linked_id}
    # a track with no album that has a mapping keeps both, so it keeps an album name
    assert await _album_ids_of_track(mass, other_track) == {first_lost_id, second_lost_id}
    for album_id in (first_lost_id, second_lost_id):
        await mass.music.albums.get_library_item(album_id)
    assert await _dangling_relations(mass) == 0


@pytest.mark.parametrize("mode", ["keep", "empty", "unreadable", "discard"])
async def test_keep_source_library_converts_playlist_before_disconnect(
    mass: MusicAssistant, mode: str
) -> None:
    """Keep the original playlist ID and repeated entries, or leave the provider connected."""
    source = TIDAL_INSTANCE
    unreadable = mode == "unreadable"
    config_key = f"{CONF_PROVIDERS}/{source}"
    mass.config.set(config_key, {"domain": "tidal", "type": ProviderType.MUSIC.value})
    playlists = mass.music.playlists
    saved = await playlists.add_item_to_library(
        Playlist(
            item_id="saved",
            provider=source,
            name="Saved playlist",
            is_dynamic=True,
            provider_mappings={
                ProviderMapping(
                    item_id="saved",
                    provider_instance=source,
                    provider_domain="tidal",
                    in_library=True,
                )
            },
        )
    )
    entries = [
        Track(item_id=item_id, name=item_id, provider=source, provider_mappings=set())
        for item_id in (() if mode == "empty" else ("first", "second", "first"))
    ]

    async def iter_tracks(*_args: Any, **_kwargs: Any) -> Any:
        for entry in entries:
            yield entry
        if unreadable:
            raise ProviderUnavailableError("Failed to read the next page")

    builtin = MagicMock(spec=BuiltinProvider)
    builtin.import_playlist = AsyncMock(
        return_value=(
            Playlist(
                item_id="local",
                provider="builtin",
                name=saved.name,
                is_editable=True,
                provider_mappings={
                    ProviderMapping(
                        item_id="local", provider_instance="builtin", provider_domain="builtin"
                    )
                },
            ),
            1,
        )
    )
    builtin.create_playlist = AsyncMock(return_value=builtin.import_playlist.return_value[0])
    with (
        patch.object(playlists, "_playlist_provider", return_value=MagicMock()),
        patch.object(playlists, "iter_tracks", side_effect=iter_tracks),
        patch.object(
            mass,
            "get_provider",
            side_effect=lambda *args, **_kwargs: builtin if args[0] == "builtin" else None,
        ),
        patch.object(mass.webserver.auth, "cleanup_user_shortcuts", new_callable=AsyncMock),
        patch.object(mass, "signal_event", wraps=mass.signal_event) as signal_event,
    ):
        if unreadable:
            with pytest.raises(ProviderUnavailableError):
                await mass.config.remove_provider_config(source, keep_library=True)
        else:
            await mass.config.remove_provider_config(source, keep_library=mode != "discard")

    progress = [
        call.kwargs["data"]
        for call in signal_event.call_args_list
        if call.args
        and call.args[0] == EventType.PROVIDER_EVENT
        and call.kwargs.get("object_id") == f"{source}/keep_library"
    ]
    expected = {
        "keep": [(0, 1), (1, 1)],
        "empty": [(0, 1), (1, 1)],
        "unreadable": [(0, 1)],
        "discard": [],
    }[mode]
    assert [(p["playlists_copied"], p["playlists_total"]) for p in progress] == expected

    if mode == "discard":
        assert mass.config.get(config_key) is None
        builtin.import_playlist.assert_not_awaited()
        with pytest.raises(MediaNotFoundError):
            await playlists.get_library_item(saved.item_id)
        return

    current = await playlists.get_library_item(saved.item_id)
    if unreadable:
        assert mass.config.get(config_key) is not None
        builtin.import_playlist.assert_not_awaited()
        assert {mapping.provider_instance for mapping in current.provider_mappings} == {source}
    else:
        assert mass.config.get(config_key) is None
        assert {mapping.provider_instance for mapping in current.provider_mappings} == {"builtin"}
        assert current.is_editable
        assert not current.is_dynamic
        if mode == "empty":
            builtin.create_playlist.assert_awaited_once_with(saved.name, {MediaType.TRACK})
        else:
            m3u = builtin.import_playlist.await_args.args[0]
            assert [item.path for item in parse_m3u(m3u)] == [entry.uri for entry in entries]


@pytest.mark.parametrize("mode", ["gone", "as_member"])
async def test_keep_library_reads_as_the_server_and_skips_deleted_playlists(
    mass: MusicAssistant, mode: str
) -> None:
    """A playlist deleted on the service is skipped; the source is read as the server."""
    source = TIDAL_INSTANCE
    config_key = f"{CONF_PROVIDERS}/{source}"
    mass.config.set(config_key, {"domain": "tidal", "type": ProviderType.MUSIC.value})
    playlists = mass.music.playlists
    saved = await playlists.add_item_to_library(
        Playlist(
            item_id="saved",
            provider=source,
            name="Saved playlist",
            provider_mappings={
                ProviderMapping(
                    item_id="saved",
                    provider_instance=source,
                    provider_domain="tidal",
                    in_library=True,
                )
            },
        )
    )
    readers: list[Any] = []

    async def iter_tracks(*_args: Any, **_kwargs: Any) -> Any:
        readers.append(get_current_user())
        if mode == "gone":
            raise MediaNotFoundError("Playlist deleted on the service")
        yield Track(item_id="first", name="first", provider=source, provider_mappings=set())

    builtin = MagicMock(spec=BuiltinProvider)
    local = Playlist(
        item_id="local",
        provider="builtin",
        name=saved.name,
        is_editable=True,
        provider_mappings={
            ProviderMapping(item_id="local", provider_instance="builtin", provider_domain="builtin")
        },
    )
    builtin.import_playlist = AsyncMock(return_value=(local, 1))
    # a user who may remove the source, whatever its sharing hides from them
    member = User(user_id="member", username="member", role=UserRole.USER)
    with (
        patch.object(playlists, "_playlist_provider", return_value=MagicMock()),
        patch.object(playlists, "iter_tracks", side_effect=iter_tracks),
        patch.object(
            mass,
            "get_provider",
            side_effect=lambda *args, **_kwargs: builtin if args[0] == "builtin" else None,
        ),
        patch.object(mass.webserver.auth, "cleanup_user_shortcuts", new_callable=AsyncMock),
        patch.object(mass.config, "_check_provider_manage_permission"),
        user_auth_context(member),
    ):
        await mass.config.remove_provider_config(source, keep_library=True)

    assert mass.config.get(config_key) is None
    # the source's playlists are read as the server, not narrowed to that user
    assert readers == [None]
    if mode == "gone":
        # nothing is left to keep, and the rest of the removal went ahead
        builtin.import_playlist.assert_not_awaited()
        with pytest.raises(MediaNotFoundError):
            await playlists.get_library_item(saved.item_id)
    else:
        current = await playlists.get_library_item(saved.item_id)
        assert {mapping.provider_instance for mapping in current.provider_mappings} == {"builtin"}


@pytest.mark.parametrize(
    ("instance", "domain"), [(TIDAL_INSTANCE, "tidal"), (SPOTIFY_INSTANCE, "spotify")]
)
async def test_removing_provider_keeps_curated_albums_greyed_out(
    mass: MusicAssistant, instance: str, domain: str
) -> None:
    """Deleting a music source retains in-library albums while pruning cached ones."""
    curated = _make_album(
        "tidal-talktalk",
        instance,
        domain,
        "The Very Best Of",
        "Talk Talk",
        in_library=True,
        year=1997,
    )
    cached_only = _make_album(
        "tidal-cached",
        instance,
        domain,
        "Incidental Cached Album",
        "Some Random Artist",
        in_library=False,
        year=2001,
    )
    db_curated = await mass.music.albums.add_item_to_library(curated)
    db_cached = await mass.music.albums.add_item_to_library(cached_only)
    with_alternative = _make_album(
        "with-alternative", instance, domain, "Second Album", "Another Artist", in_library=True
    )
    with_alternative.provider_mappings.add(
        ProviderMapping(
            item_id="apple-catalog-album",
            provider_instance=APPLE_INSTANCE,
            provider_domain="apple_music",
            in_library=False,
        )
    )
    db_alternative = await mass.music.albums.add_item_to_library(with_alternative)
    curated_id = int(db_curated.item_id)
    cached_id = int(db_cached.item_id)

    # Use the same config removal entry point as the source settings dialog.
    config_key = f"{CONF_PROVIDERS}/{instance}"
    mass.config.set(config_key, {"domain": domain, "type": ProviderType.MUSIC.value})
    with patch.object(mass.webserver.auth, "cleanup_user_shortcuts", new_callable=AsyncMock):
        await mass.config.remove_provider_config(instance)
    assert mass.config.get(config_key) is None

    # Curated album survives, greyed out (zero mappings -> available=False), artists & cover intact
    retained = await mass.music.albums.get_library_item(curated_id)
    assert retained.name == "The Very Best Of"
    assert [a.name for a in retained.artists] == ["Talk Talk"]
    assert retained.provider_mappings == set()
    assert retained.available is False
    assert retained.metadata.images is not None
    assert len(retained.metadata.images) == 1

    # Still listed in the user's library and counted
    listed = await mass.music.albums.library_items()
    assert {a.item_id for a in listed} == {db_curated.item_id, db_alternative.item_id}
    assert await mass.music.albums.library_count() == 2
    alternate = await mass.music.albums.get_library_item(db_alternative.item_id)
    assert alternate.available
    assert {mapping.provider_instance for mapping in alternate.provider_mappings} == {
        APPLE_INSTANCE
    }
    assert await mass.music.albums.library_items(provider=APPLE_INSTANCE) == []
    with patch.object(mass.music.albums, "_ensure_provider_filter", return_value=[APPLE_INSTANCE]):
        assert {a.item_id for a in await mass.music.albums.library_items()} == {
            db_curated.item_id,
            db_alternative.item_id,
        }
    with patch.object(mass.music.albums, "_ensure_provider_filter", return_value=[FS_INSTANCE]):
        assert [a.item_id for a in await mass.music.albums.library_items()] == [db_curated.item_id]
    assert [a.item_id for a in await mass.music.albums.library_items(search="Talk Talk")] == [
        db_curated.item_id
    ]

    # Incidental cached album (in_library=False) WAS cleaned up
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(cached_id)

    # Periodic database cleanup must also preserve the retained album and its artist
    await mass.music._cleanup_database()
    after_cleanup = await mass.music.albums.get_library_item(curated_id)
    assert [a.name for a in after_cleanup.artists] == ["Talk Talk"]

    # Explicit removal by the user still deletes the album cleanly
    await mass.music.albums.remove_item_from_library(curated_id)
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(curated_id)
    assert await mass.music.albums.library_count() == 1


@pytest.mark.parametrize(
    ("instance", "domain"), [(TIDAL_INSTANCE, "tidal"), (SPOTIFY_INSTANCE, "spotify")]
)
async def test_readded_source_library_import_reuses_retained_album(
    mass: MusicAssistant, instance: str, domain: str
) -> None:
    """A saved release imported from a re-added source relinks its original library row."""
    original = await mass.music.albums.add_item_to_library(
        _make_album("source-release", instance, domain, "Talk Talk", "Talk Talk")
    )
    await mass.music.cleanup_provider(instance)
    greyed = await mass.music.albums.get_library_item(original.item_id)
    assert not greyed.available
    assert not greyed.provider_mappings

    replacement = f"{domain}--NewAccount"
    # A newly configured instance imports provider-library albums through this path.
    imported = await mass.music.albums.add_item_to_library(
        _make_album("source-release", replacement, domain, "Talk Talk", "Talk Talk")
    )
    assert imported.item_id == original.item_id
    assert imported.available
    assert {mapping.provider_instance for mapping in imported.provider_mappings} == {replacement}
    assert await mass.music.albums.library_count() == 1


async def test_refresh_item_rejects_wrong_artist_substitutions(mass: MusicAssistant) -> None:
    """Talk Talk/Hall & Oates and Dire Straits/BARTAN patterns must never corrupt albums."""
    talk_talk = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-tt",
            TIDAL_INSTANCE,
            "tidal",
            "The Very Best Of",
            "Talk Talk",
            in_library=True,
            year=1997,
        )
    )
    dire_straits = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-ds",
            TIDAL_INSTANCE,
            "tidal",
            "Money For Nothing",
            "Dire Straits",
            in_library=True,
            year=1988,
        )
    )

    # Remove Tidal so both albums are greyed out
    await mass.music.cleanup_provider(TIDAL_INSTANCE)

    # Spotify only returns unrelated artists with identical album titles
    hall_oates = _make_album(
        "sp-ho",
        SPOTIFY_INSTANCE,
        "spotify",
        "The Very Best Of",
        "Daryl Hall & John Oates",
        in_library=False,
        year=2001,
    )
    bartan = _make_album(
        "sp-bartan",
        SPOTIFY_INSTANCE,
        "spotify",
        "Money For Nothing",
        "BARTAN",
        in_library=False,
        year=2022,
    )
    spotify = _make_fake_streaming_provider(
        SPOTIFY_INSTANCE, "spotify", "Spotify", [hall_oates, bartan]
    )

    assert talk_talk.uri is not None
    assert dire_straits.uri is not None
    with (
        patch.object(
            type(mass.music), "providers", new_callable=PropertyMock, return_value=[spotify]
        ),
        patch.object(mass, "get_provider", return_value=spotify),
    ):
        with pytest.raises(MediaNotFoundError):
            await mass.music.refresh_item(talk_talk.uri)
        with pytest.raises(MediaNotFoundError):
            await mass.music.refresh_item(dire_straits.uri)

    # Neither album was overwritten or linked to the wrong artist
    tt_after = await mass.music.albums.get_library_item(int(talk_talk.item_id))
    assert tt_after.name == "The Very Best Of"
    assert [a.name for a in tt_after.artists] == ["Talk Talk"]
    assert tt_after.provider_mappings == set()
    assert tt_after.available is False

    ds_after = await mass.music.albums.get_library_item(int(dire_straits.item_id))
    assert ds_after.name == "Money For Nothing"
    assert [a.name for a in ds_after.artists] == ["Dire Straits"]
    assert ds_after.provider_mappings == set()
    assert ds_after.available is False


async def test_reconcile_greyed_out_album_propose_confirm_undo_and_retry(
    mass: MusicAssistant,
) -> None:
    """Full lifecycle: remove Tidal -> propose -> confirm -> undo -> second match attempt."""
    album = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-ds",
            TIDAL_INSTANCE,
            "tidal",
            "Money For Nothing",
            "Dire Straits",
            in_library=True,
            year=1988,
        )
    )
    album_id = int(album.item_id)

    # 1. Remove Tidal -> album stays in library, greyed out
    await mass.music.cleanup_provider(TIDAL_INSTANCE)
    greyed = await mass.music.albums.get_library_item(album_id)
    assert greyed.available is False

    # Spotify has an unrelated BARTAN album, a matching Dire Straits (1988),
    # and a plausible 2022 remaster (needs confirmation due to year diff)
    bartan = _make_album(
        "sp-bartan",
        SPOTIFY_INSTANCE,
        "spotify",
        "Money For Nothing",
        "BARTAN",
        year=2022,
    )
    sp_match = _make_album(
        "sp-ds-1988",
        SPOTIFY_INSTANCE,
        "spotify",
        "Money For Nothing",
        "Dire Straits",
        year=1988,
    )
    sp_remaster = _make_album(
        "sp-ds-2022",
        SPOTIFY_INSTANCE,
        "spotify",
        "Money For Nothing",
        "Dire Straits",
        year=2022,
    )
    apple_match = _make_album(
        "am-ds-1988",
        APPLE_INSTANCE,
        "apple_music",
        "Money For Nothing",
        "Dire Straits",
        year=1988,
    )
    spotify = _make_fake_streaming_provider(
        SPOTIFY_INSTANCE, "spotify", "Spotify", [bartan, sp_match, sp_remaster]
    )
    apple = _make_fake_streaming_provider(
        APPLE_INSTANCE, "apple_music", "Apple Music", [apple_match]
    )

    def _get_provider(prov_id: str, **_kwargs: Any) -> Any:
        if prov_id in (SPOTIFY_INSTANCE, "spotify"):
            return spotify
        if prov_id in (APPLE_INSTANCE, "apple_music"):
            return apple
        return None

    with (
        patch.object(
            type(mass.music),
            "providers",
            new_callable=PropertyMock,
            return_value=[spotify, apple],
        ),
        patch.object(mass, "get_provider", side_effect=_get_provider),
    ):
        # 2. Propose candidates for user confirmation: BARTAN is excluded, matches come first
        candidates = await mass.music.albums.match_candidates(album_id)
        candidate_ids = [c["item_id"] for c in candidates]
        assert "sp-bartan" not in candidate_ids
        assert "sp-ds-1988" in candidate_ids
        assert "am-ds-1988" in candidate_ids
        assert "sp-ds-2022" in candidate_ids
        by_id = {c["item_id"]: c for c in candidates}
        assert by_id["sp-ds-1988"]["evidence"] == "match"
        assert by_id["sp-ds-2022"]["evidence"] == "needs_confirmation"

        # 3. User confirms Spotify match -> album becomes playable, canonical identity preserved
        confirmed = await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")
        assert confirmed.available is True
        assert confirmed.name == "Money For Nothing"
        assert [a.name for a in confirmed.artists] == ["Dire Straits"]
        assert {(pm.provider_instance, pm.item_id) for pm in confirmed.provider_mappings} == {
            (SPOTIFY_INSTANCE, "sp-ds-1988")
        }

        history = await mass.music.albums.relink_history(album_id)
        assert len(history) == 1
        assert history[0]["undone"] is False
        assert history[0]["provider_item_id"] == "sp-ds-1988"

        # 4. User withdraws (undoes) the Spotify match -> returns to greyed out, NOT deleted
        undone = await mass.music.albums.undo_match(album_id)
        assert undone.available is False
        assert undone.provider_mappings == set()
        assert [a.name for a in undone.artists] == ["Dire Straits"]

        history_after = await mass.music.albums.relink_history(album_id)
        assert history_after[0]["undone"] is True

        # 5. Second matching attempt skips the rejected Spotify match and links Apple Music instead
        assert undone.uri is not None
        rematched = await mass.music.refresh_item(undone.uri)
        assert rematched is not None
        assert rematched.available is True
        assert {(pm.provider_instance, pm.item_id) for pm in rematched.provider_mappings} == {
            (APPLE_INSTANCE, "am-ds-1988")
        }


async def _greyed_out_money_for_nothing(mass: MusicAssistant) -> int:
    """Add a Tidal album to the library, remove Tidal and return the greyed-out album id."""
    album = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-ds",
            TIDAL_INSTANCE,
            "tidal",
            "Money For Nothing",
            "Dire Straits",
            in_library=True,
            year=1988,
        )
    )
    await mass.music.cleanup_provider(TIDAL_INSTANCE)
    return int(album.item_id)


def _patch_providers(mass: MusicAssistant, providers: list[Any]) -> Any:
    """Patch the music providers and provider lookup of mass to the given fakes."""
    by_id = {}
    for prov in providers:
        by_id[prov.instance_id] = prov
        by_id[prov.domain] = prov
    stack = contextlib.ExitStack()
    stack.enter_context(
        patch.object(
            type(mass.music), "providers", new_callable=PropertyMock, return_value=providers
        )
    )
    stack.enter_context(
        patch.object(mass, "get_provider", side_effect=lambda prov_id, **_kw: by_id.get(prov_id))
    )
    return stack


async def test_match_candidates_can_be_searched_per_provider(mass: MusicAssistant) -> None:
    """A client can list the searchable providers and search each of them on its own."""
    album_id = await _greyed_out_money_for_nothing(mass)
    spotify = _make_fake_streaming_provider(
        SPOTIFY_INSTANCE,
        "spotify",
        "Spotify",
        [
            _make_album(
                "sp-ds", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
            )
        ],
    )
    apple = _make_fake_streaming_provider(
        APPLE_INSTANCE,
        "apple_music",
        "Apple Music",
        [
            _make_album(
                "am-ds",
                APPLE_INSTANCE,
                "apple_music",
                "Money For Nothing",
                "Dire Straits",
                year=1988,
            )
        ],
    )
    with _patch_providers(mass, [spotify, apple]):
        providers = await mass.music.albums.match_candidate_providers(album_id)
        assert providers == [
            {
                "provider_instance": SPOTIFY_INSTANCE,
                "provider_domain": "spotify",
                "provider_name": "Spotify",
            },
            {
                "provider_instance": APPLE_INSTANCE,
                "provider_domain": "apple_music",
                "provider_name": "Apple Music",
            },
        ]
        apple_only = await mass.music.albums.match_candidates(
            album_id, provider_instance=APPLE_INSTANCE
        )
        assert [c["item_id"] for c in apple_only] == ["am-ds"]
        spotify.search.assert_not_awaited()

        everything = await mass.music.albums.match_candidates(album_id)
        assert sorted(c["item_id"] for c in everything) == ["am-ds", "sp-ds"]

        with pytest.raises(ProviderUnavailableError):
            await mass.music.albums.match_candidates(album_id, provider_instance=TIDAL_INSTANCE)


async def test_match_candidates_searches_providers_concurrently(mass: MusicAssistant) -> None:
    """A slow provider does not hold back the search of another provider."""
    album_id = await _greyed_out_money_for_nothing(mass)
    spotify = _make_fake_streaming_provider(
        SPOTIFY_INSTANCE,
        "spotify",
        "Spotify",
        [
            _make_album(
                "sp-ds", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
            )
        ],
    )
    apple = _make_fake_streaming_provider(
        APPLE_INSTANCE,
        "apple_music",
        "Apple Music",
        [
            _make_album(
                "am-ds",
                APPLE_INSTANCE,
                "apple_music",
                "Money For Nothing",
                "Dire Straits",
                year=1988,
            )
        ],
    )
    apple_searched = asyncio.Event()
    spotify_search = spotify.search.side_effect
    apple_search = apple.search.side_effect

    async def _slow_spotify_search(*args: Any, **kwargs: Any) -> Any:
        # Spotify only answers once Apple Music was searched: a sequential search would hang
        await apple_searched.wait()
        return await spotify_search(*args, **kwargs)

    async def _apple_search(*args: Any, **kwargs: Any) -> Any:
        apple_searched.set()
        return await apple_search(*args, **kwargs)

    spotify.search.side_effect = _slow_spotify_search
    apple.search.side_effect = _apple_search
    with _patch_providers(mass, [spotify, apple]):
        candidates = await asyncio.wait_for(mass.music.albums.match_candidates(album_id), 5)
    assert sorted(c["item_id"] for c in candidates) == ["am-ds", "sp-ds"]


async def test_match_candidates_skip_tracklists_without_a_base_tracklist(
    mass: MusicAssistant,
) -> None:
    """An album without a playable source has no tracklist, so candidates' are not fetched."""
    album_id = await _greyed_out_money_for_nothing(mass)
    # a different year leaves the remaster ambiguous, which used to fetch its tracklist
    remaster = _make_album(
        "sp-ds-2022", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=2022
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [remaster])
    with _patch_providers(mass, [spotify]):
        candidates = await mass.music.albums.match_candidates(album_id)
    assert [(c["item_id"], c["evidence"]) for c in candidates] == [
        ("sp-ds-2022", "needs_confirmation")
    ]
    spotify.get_album_tracks.assert_not_awaited()


@pytest.mark.parametrize(
    "case",
    ["match", "wrong_artist", "ambiguous", "claimed", "rejected", "private", "waiting", "given_up"],
)
async def test_readded_tidal_safely_links_spotify_relinked_albums(
    mass: MusicAssistant, case: str
) -> None:
    """Loading Tidal can add a second source without moving or replacing either album."""
    for domain, instance in (("tidal", TIDAL_INSTANCE), ("spotify", SPOTIFY_INSTANCE)):
        access = (
            ProviderAccess(owner="owner", sharing=ProviderSharing.PRIVATE)
            if case == "private" and domain == "spotify"
            else ProviderAccess(sharing=ProviderSharing.EVERYONE)
        )
        mass.config.set(
            f"{CONF_PROVIDERS}/{instance}",
            {"domain": domain, "type": ProviderType.MUSIC.value, "access": access.to_dict()},
        )
    saved = await mass.music.albums.add_item_to_library(
        _make_album("spotify-release", SPOTIFY_INSTANCE, "spotify", "The Wall", "Pink Floyd")
    )
    # the record of an earlier match to this Spotify release
    await mass.music.albums._save_relink_operation(
        int(saved.item_id),
        "spotify",
        SPOTIFY_INSTANCE,
        "spotify-release",
        list(saved.provider_mappings),
        evidence="user_confirmed",
    )
    saved_on_spotify = saved.provider_mappings
    unrelated = await mass.music.albums.add_item_to_library(
        _make_album("unrelated", SPOTIFY_INSTANCE, "spotify", "Other title", "Other Artist")
    )
    claimed = None
    if case == "claimed":
        claimed = await mass.music.albums.add_item_to_library(
            _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Another edition", "Pink Floyd")
        )
    if case == "rejected":
        await mass.music.albums.reject_match_candidate(
            saved.item_id, "tidal--removed", "tidal-release"
        )
    if case in ("waiting", "given_up"):
        # its own Tidal album, which this account can not read now, stays its Tidal album;
        # once it is no longer looked up, a matching Tidal release may be linked instead
        await mass.music.database.insert(
            DB_TABLE_LOST_PROVIDER_MAPPINGS,
            {
                "media_type": "album",
                "item_id": int(saved.item_id),
                "provider_domain": "tidal",
                "provider_item_id": "tidal-original",
                "lookups_not_found": LOST_LOOKUP_ATTEMPTS if case == "given_up" else 0,
            },
        )
    release = _make_album(
        "tidal-release",
        TIDAL_INSTANCE,
        "tidal",
        "The Wall",
        "Other Artist" if case == "wrong_artist" else "Pink Floyd",
    )
    releases = [release]
    if case == "ambiguous":
        releases.append(
            _make_album("second-release", TIDAL_INSTANCE, "tidal", "The Wall", "Pink Floyd")
        )
    tidal = _make_fake_streaming_provider(TIDAL_INSTANCE, "tidal", "Tidal", releases)
    tidal.initialized = asyncio.Event()
    tidal.unloading = False

    with (
        patch.object(mass.music, "schedule_provider_sync", new_callable=AsyncMock),
        patch.object(
            mass,
            "get_provider",
            side_effect=lambda name, **_: tidal if name == TIDAL_INSTANCE else None,
        ),
    ):
        await mass.music.on_provider_loaded(tidal)
        task = mass.get_task(f"restore_album_matches_{TIDAL_INSTANCE}")
        assert task is not None
        assert tidal.search.await_count == 0
        tidal.initialized.set()
        await task
        await mass.music.albums.restore_tidal_matches(tidal)

    restored = await mass.music.albums.get_library_item(saved.item_id)
    assert restored.name == saved.name
    assert (
        await mass.music.albums.get_library_item(unrelated.item_id)
    ).provider_mappings == unrelated.provider_mappings
    history = await mass.music.albums.relink_history(saved.item_id)
    if case in ("match", "given_up"):
        assert {mapping.provider_instance for mapping in restored.provider_mappings} == {
            SPOTIFY_INSTANCE,
            TIDAL_INSTANCE,
        }
        assert not next(
            mapping for mapping in restored.provider_mappings if mapping.provider_domain == "tidal"
        ).in_library
        assert len(history) == 2
        assert history[0]["evidence"] == "source_returned"
        await mass.music.albums.undo_match(saved.item_id, history[0]["id"])
        restored = await mass.music.albums.get_library_item(saved.item_id)
    else:
        assert len(history) == 1
    assert restored.provider_mappings == saved_on_spotify
    if claimed:
        assert (
            await mass.music.albums.get_library_item(claimed.item_id)
        ).provider_mappings == claimed.provider_mappings


async def test_migration_seeds_only_in_library_and_favorited_albums(mass: MusicAssistant) -> None:
    """Migration v76->v77 seeds retention only for in_library=1 and favorited albums."""
    in_lib = await mass.music.albums.add_item_to_library(
        _make_album("t1", TIDAL_INSTANCE, "tidal", "In Library", "Artist A", in_library=True)
    )
    cached = await mass.music.albums.add_item_to_library(
        _make_album("t2", TIDAL_INSTANCE, "tidal", "Cached Only", "Artist B", in_library=False)
    )
    # Clear retention table to simulate pre-migration v76 state
    await mass.music.database.execute(f"DELETE FROM {DB_TABLE_LIBRARY_RETENTION}")
    await mass.music.database.commit()

    async def _noop_create_tables() -> None:
        return None

    await _migrate_library_retention(mass.music.database, mass.music.logger, _noop_create_tables)
    # Run twice to verify idempotency
    await _migrate_library_retention(mass.music.database, mass.music.logger, _noop_create_tables)

    assert await mass.music.albums.is_retained(int(in_lib.item_id)) is True
    assert await mass.music.albums.is_retained(int(cached.item_id)) is False


NEW_TIDAL_INSTANCE = "tidal--NewAccount"


async def _remove_source(mass: MusicAssistant, instance: str, domain: str, keep: bool) -> None:
    """Remove a music source through the source settings dialog's entry point."""
    mass.config.set(
        f"{CONF_PROVIDERS}/{instance}", {"domain": domain, "type": ProviderType.MUSIC.value}
    )
    with patch.object(mass.webserver.auth, "cleanup_user_shortcuts", new_callable=AsyncMock):
        await mass.config.remove_provider_config(instance, keep_library=keep)


async def _lost_links(mass: MusicAssistant) -> set[tuple[int, str, str]]:
    """Return the lost links stored for kept albums, tracks and playlists (not artists)."""
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT item_id, provider_domain, provider_item_id FROM {DB_TABLE_LOST_PROVIDER_MAPPINGS} "
        "WHERE media_type != 'artist'"
    )
    return {(row["item_id"], row["provider_domain"], row["provider_item_id"]) for row in rows}


@pytest.mark.parametrize("keep", [True, False])
async def test_removing_a_source_remembers_the_links_of_kept_albums(
    mass: MusicAssistant, keep: bool
) -> None:
    """Keep remembers the album id each kept album had on the service; Remove keeps nothing."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-release", TIDAL_INSTANCE, "tidal", "Speaking in Tongues", "Talking Heads"
        )
    )
    cached = await mass.music.albums.add_item_to_library(
        _make_album("tidal-cached", TIDAL_INSTANCE, "tidal", "Cached", "Other", in_library=False)
    )

    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep)

    if keep:
        assert await _lost_links(mass) == {(int(saved.item_id), "tidal", "tidal-release")}
        await mass.music.albums.remove_item_from_library(saved.item_id)
    else:
        with pytest.raises(MediaNotFoundError):
            await mass.music.albums.get_library_item(saved.item_id)
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(cached.item_id)
    assert await _lost_links(mass) == set()


@pytest.mark.parametrize(
    "case", ["match", "gone", "unplayable", "claimed", "rejected", "linked", "unavailable"]
)
async def test_kept_album_is_linked_again_when_its_service_returns(
    mass: MusicAssistant, case: str
) -> None:
    """Another account of the removed service links the kept album by its old id."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-release", TIDAL_INSTANCE, "tidal", "Speaking in Tongues", "Talking Heads"
        )
    )
    album_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)

    release = _make_album(
        "tidal-release", NEW_TIDAL_INSTANCE, "tidal", "Speaking in Tongues", "Talking Heads"
    )
    if case == "unplayable":
        release.provider_mappings = {
            replace(mapping, available=False) for mapping in release.provider_mappings
        }
    claimed = None
    if case == "claimed":
        claimed = await mass.music.albums.add_item_to_library(
            _make_album(
                "tidal-release", NEW_TIDAL_INSTANCE, "tidal", "Other edition", "Talking Heads"
            )
        )
    if case == "rejected":
        await mass.music.albums.reject_match_candidate(album_id, TIDAL_INSTANCE, "tidal-release")
    linked = None
    if case == "linked":
        linked = ProviderMapping(
            item_id="other-release",
            provider_domain="tidal",
            provider_instance=NEW_TIDAL_INSTANCE,
            available=True,
        )
        await mass.music.albums.add_provider_mappings(album_id, [linked])
    tidal = _make_fake_streaming_provider(
        NEW_TIDAL_INSTANCE, "tidal", "Tidal", [] if case == "gone" else [release]
    )
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False
    if case == "unavailable":
        tidal.get_album.side_effect = ProviderUnavailableError("Tidal is down")

    await mass.music.albums.restore_lost_mappings(tidal)

    album = await mass.music.albums.get_library_item(album_id)
    history = await mass.music.albums.relink_history(album_id)
    tidal.search.assert_not_awaited()
    if case == "match":
        (mapping,) = album.provider_mappings
        assert (mapping.provider_instance, mapping.item_id) == (NEW_TIDAL_INSTANCE, "tidal-release")
        assert mapping.available
        assert not mapping.in_library
        assert album.available
        assert [entry["evidence"] for entry in history] == ["source_returned"]
        assert await _lost_links(mass) == set()
        await mass.music.albums.undo_match(album_id, history[0]["id"])
        assert not (await mass.music.albums.get_library_item(album_id)).provider_mappings
        return
    assert not history
    if case in ("unplayable", "unavailable", "gone"):
        # the service may play it at its next load, or another account may find it
        assert await _lost_links(mass) == {(album_id, "tidal", "tidal-release")}
    else:
        assert await _lost_links(mass) == set()
    if case == "linked":
        assert album.provider_mappings == {linked}
        tidal.get_album.assert_not_awaited()
    else:
        assert not album.provider_mappings
    if case == "rejected":
        tidal.get_album.assert_not_awaited()
    if claimed:
        assert (
            await mass.music.albums.get_library_item(claimed.item_id)
        ).provider_mappings == claimed.provider_mappings


async def test_an_album_one_account_can_not_find_is_restored_by_another(
    mass: MusicAssistant,
) -> None:
    """The stored id outlives an account that can not find the release."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Fear of Music", "Talking Heads")
    )
    album_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    other_account = "tidal--OtherRegion"
    accounts = []
    for instance, albums in (
        (NEW_TIDAL_INSTANCE, []),
        (
            other_account,
            [
                _make_album(
                    "tidal-release", other_account, "tidal", "Fear of Music", "Talking Heads"
                )
            ],
        ),
    ):
        account = _make_fake_streaming_provider(instance, "tidal", "Tidal", albums)
        account.initialized = asyncio.Event()
        account.initialized.set()
        account.unloading = False
        accounts.append(account)

    await mass.music.albums.restore_lost_mappings(accounts[0])
    assert await _lost_links(mass) == {(album_id, "tidal", "tidal-release")}
    assert not (await mass.music.albums.get_library_item(album_id)).provider_mappings

    await mass.music.albums.restore_lost_mappings(accounts[1])
    album = await mass.music.albums.get_library_item(album_id)
    (mapping,) = album.provider_mappings
    assert (mapping.provider_instance, mapping.item_id, mapping.in_library) == (
        other_account,
        "tidal-release",
        False,
    )
    assert [e["evidence"] for e in await mass.music.albums.relink_history(album_id)] == [
        "source_returned"
    ]
    assert await _lost_links(mass) == set()
    accounts[0].search.assert_not_awaited()
    accounts[1].search.assert_not_awaited()


@pytest.mark.parametrize("failing_step", ["_save_relink_operation", "_forget_lost_mappings"])
async def test_a_restore_cut_short_is_finished_with_one_undo_record(
    mass: MusicAssistant, failing_step: str
) -> None:
    """A restore that fails after linking the album is finished, and Undo still works."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Little Creatures", "Talking Heads")
    )
    album_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    apple = ProviderMapping(
        item_id="apple-release",
        provider_domain="apple_music",
        provider_instance=APPLE_INSTANCE,
        available=True,
    )
    await mass.music.albums.add_provider_mappings(album_id, [apple])
    release = _make_album(
        "tidal-release", NEW_TIDAL_INSTANCE, "tidal", "Little Creatures", "Talking Heads"
    )
    tidal = _make_fake_streaming_provider(NEW_TIDAL_INSTANCE, "tidal", "Tidal", [release])
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False

    with patch.object(
        mass.music.albums, failing_step, side_effect=RuntimeError("database write failed")
    ):
        # the failure is logged and counted as a lookup, it does not end the restore
        await mass.music.albums.restore_lost_mappings(tidal)
    # the album is linked, and its stored id is still there for the next load
    linked = await mass.music.albums.get_library_item(album_id)
    assert (NEW_TIDAL_INSTANCE, "tidal-release") in {
        (m.provider_instance, m.item_id) for m in linked.provider_mappings
    }
    assert await _lost_links(mass) == {(album_id, "tidal", "tidal-release")}

    await mass.music.albums.restore_lost_mappings(tidal)

    album = await mass.music.albums.get_library_item(album_id)
    assert {(m.provider_instance, m.item_id) for m in album.provider_mappings} == {
        (APPLE_INSTANCE, "apple-release"),
        (NEW_TIDAL_INSTANCE, "tidal-release"),
    }
    history = await mass.music.albums.relink_history(album_id)
    assert [(e["evidence"], e["undone"]) for e in history] == [("source_returned", False)]
    assert history[0]["added_mappings"] == [
        {
            "provider_domain": "tidal",
            "provider_instance": NEW_TIDAL_INSTANCE,
            "item_id": "tidal-release",
        }
    ]
    assert await _lost_links(mass) == set()

    await mass.music.albums.undo_match(album_id)
    album = await mass.music.albums.get_library_item(album_id)
    assert {(m.provider_instance, m.item_id) for m in album.provider_mappings} == {
        (APPLE_INSTANCE, "apple-release")
    }
    # the release is rejected, so a stored id for it does not link it again
    await mass.music.database.insert(
        DB_TABLE_LOST_PROVIDER_MAPPINGS,
        {
            "media_type": "album",
            "item_id": album_id,
            "provider_domain": "tidal",
            "provider_item_id": "tidal-release",
        },
    )
    tidal.get_album.reset_mock()
    await mass.music.albums.restore_lost_mappings(tidal)
    album = await mass.music.albums.get_library_item(album_id)
    assert {(m.provider_instance, m.item_id) for m in album.provider_mappings} == {
        (APPLE_INSTANCE, "apple-release")
    }
    tidal.get_album.assert_not_awaited()
    assert await _lost_links(mass) == set()


async def test_any_returning_service_links_its_kept_albums_on_load(mass: MusicAssistant) -> None:
    """Loading a service other than Tidal starts the lookup once the provider is ready."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album(
            "spotify-release", SPOTIFY_INSTANCE, "spotify", "Remain in Light", "Talking Heads"
        )
    )
    await _remove_source(mass, SPOTIFY_INSTANCE, "spotify", keep=True)
    new_instance = "spotify--NewAccount"
    spotify = _make_fake_streaming_provider(
        new_instance,
        "spotify",
        "Spotify",
        [
            _make_album(
                "spotify-release", new_instance, "spotify", "Remain in Light", "Talking Heads"
            )
        ],
    )
    spotify.initialized = asyncio.Event()
    spotify.unloading = False

    with patch.object(mass.music, "schedule_provider_sync", new_callable=AsyncMock):
        await mass.music.on_provider_loaded(spotify)
        task = mass.get_task(f"restore_album_matches_{new_instance}")
        assert task is not None
        await asyncio.sleep(0)
        spotify.get_album.assert_not_awaited()
        spotify.initialized.set()
        await task

    album = await mass.music.albums.get_library_item(saved.item_id)
    assert {mapping.provider_instance for mapping in album.provider_mappings} == {new_instance}


async def test_a_stale_copy_does_not_link_a_removed_source_again(mass: MusicAssistant) -> None:
    """A background job writing back an album it loaded before the removal adds no dead link."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Reckless", "Bryan Adams")
    )
    stale = await mass.music.albums.get_library_item(saved.item_id)

    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    await mass.music.albums.update_item_in_library(stale.item_id, stale)

    album = await mass.music.albums.get_library_item(saved.item_id)
    assert not album.provider_mappings
    assert await _lost_links(mass) == {(int(saved.item_id), "tidal", "tidal-release")}


async def test_links_to_deleted_accounts_are_repaired_when_the_service_loads(
    mass: MusicAssistant,
) -> None:
    """Dead links become lost links and are relinked; pending and configured accounts stay."""
    dead, pending, configured = "tidal--Deleted", "tidal--Pending", "tidal--NotLoaded"
    mass.config.set(
        f"{CONF_PROVIDERS}/{configured}", {"domain": "tidal", "type": ProviderType.MUSIC.value}
    )
    mass.config.set_raw_core_config_value("music", CONF_DELETED_PROVIDERS, [pending])
    kept = await mass.music.albums.add_item_to_library(
        _make_album("kept-release", dead, "tidal", "Reckless", "Bryan Adams")
    )
    await mass.music.albums.retain_item(int(kept.item_id), source="provider_removed")
    both = await mass.music.albums.add_item_to_library(
        _make_album("both-release", dead, "tidal", "The Wall", "Pink Floyd")
    )
    await mass.music.albums.add_provider_mappings(
        both.item_id,
        [
            ProviderMapping(
                item_id="spotify-wall",
                provider_domain="spotify",
                provider_instance=SPOTIFY_INSTANCE,
                available=True,
            )
        ],
    )
    await mass.music.albums.retain_item(int(both.item_id), source="provider_removed")
    cached = await mass.music.albums.add_item_to_library(
        _make_album("cached-release", dead, "tidal", "Cached", "Other", in_library=False)
    )
    waiting = await mass.music.albums.add_item_to_library(
        _make_album("pending-release", pending, "tidal", "Pending", "Other")
    )
    idle = await mass.music.albums.add_item_to_library(
        _make_album("idle-release", configured, "tidal", "Idle", "Other")
    )
    tidal = _make_fake_streaming_provider(
        NEW_TIDAL_INSTANCE,
        "tidal",
        "Tidal",
        [
            _make_album("kept-release", NEW_TIDAL_INSTANCE, "tidal", "Reckless", "Bryan Adams"),
            _make_album("both-release", NEW_TIDAL_INSTANCE, "tidal", "The Wall", "Pink Floyd"),
        ],
    )
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False

    await mass.music._restore_album_matches(tidal)

    def instances(album: Album) -> set[str]:
        return {mapping.provider_instance for mapping in album.provider_mappings}

    assert instances(await mass.music.albums.get_library_item(kept.item_id)) == {NEW_TIDAL_INSTANCE}
    assert instances(await mass.music.albums.get_library_item(both.item_id)) == {
        SPOTIFY_INSTANCE,
        NEW_TIDAL_INSTANCE,
    }
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(cached.item_id)
    assert instances(await mass.music.albums.get_library_item(waiting.item_id)) == {pending}
    assert instances(await mass.music.albums.get_library_item(idle.item_id)) == {configured}
    assert await _lost_links(mass) == set()
    # a job still holding a copy with the dead link does not bring it back
    await mass.music.albums.update_item_in_library(kept.item_id, kept)
    assert dead not in instances(await mass.music.albums.get_library_item(kept.item_id))


NEW_SPOTIFY_INSTANCE = "spotify--NewAccount"


async def _lost_ids(mass: MusicAssistant, media_type: str) -> set[tuple[int, str, str]]:
    """Return the stored service ids of one media type."""
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT item_id, provider_domain, provider_item_id FROM {DB_TABLE_LOST_PROVIDER_MAPPINGS} "
        "WHERE media_type = :media_type",
        {"media_type": media_type},
    )
    return {(row["item_id"], row["provider_domain"], row["provider_item_id"]) for row in rows}


def _provider_playlist(
    item_id: str, instance: str, domain: str, name: str, translation_key: str | None = None
) -> Playlist:
    """Build a saved playlist as a music service lists it."""
    return Playlist(
        item_id=item_id,
        provider=instance,
        name=name,
        translation_key=translation_key,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_instance=instance,
                provider_domain=domain,
                in_library=True,
            )
        },
    )


async def _remove_source_keeping_playlists(
    mass: MusicAssistant, instance: str, domain: str, keep: bool
) -> MagicMock:
    """Remove a source whose saved playlists are converted to local copies, without network."""
    created = 0

    def local_playlist(name: str) -> Playlist:
        nonlocal created
        created += 1
        return Playlist(
            item_id=f"local-{created}",
            provider="builtin",
            name=name,
            is_editable=True,
            provider_mappings={
                ProviderMapping(
                    item_id=f"local-{created}",
                    provider_instance="builtin",
                    provider_domain="builtin",
                )
            },
        )

    async def create_playlist(name: str, *_args: Any) -> Playlist:
        return local_playlist(name)

    async def iter_tracks(*_args: Any, **_kwargs: Any) -> Any:
        for _ in ():
            yield _

    builtin = MagicMock(spec=BuiltinProvider)
    builtin.create_playlist = AsyncMock(side_effect=create_playlist)
    playlists = mass.music.playlists
    mass.config.set(
        f"{CONF_PROVIDERS}/{instance}", {"domain": domain, "type": ProviderType.MUSIC.value}
    )
    with (
        patch.object(playlists, "_playlist_provider", return_value=MagicMock()),
        patch.object(playlists, "iter_tracks", side_effect=iter_tracks),
        patch.object(
            mass,
            "get_provider",
            side_effect=lambda *args, **_kwargs: builtin if args[0] == "builtin" else None,
        ),
        patch.object(mass.webserver.auth, "cleanup_user_shortcuts", new_callable=AsyncMock),
    ):
        await mass.config.remove_provider_config(instance, keep_library=keep)
    return builtin


async def _sync_playlists(
    mass: MusicAssistant, instance: str, domain: str, listed: list[Playlist]
) -> set[int]:
    """Run a music service's playlist library sync and return the library ids it holds."""
    provider = MusicProvider.__new__(MusicProvider)
    provider.mass = mass
    provider.config = MagicMock(instance_id=instance, get_value=MagicMock(return_value=[]))
    provider.manifest = MagicMock(domain=domain)
    provider.logger = MagicMock()

    async def get_library_playlists() -> Any:
        for playlist in listed:
            yield playlist

    def fail(_media_type: MediaType, _item_ref: str | None, err: Exception) -> None:
        raise err

    with patch.multiple(
        provider,
        get_library_playlists=get_library_playlists,
        _update_sync_task_item_status=MagicMock(),
        _handle_sync_item_failure=MagicMock(side_effect=fail),
    ):
        return await provider._sync_library_playlists()


@pytest.mark.parametrize("case", ["returns", "copy_deleted", "discard"])
async def test_a_kept_playlist_is_not_imported_again_when_its_service_returns(
    mass: MusicAssistant, case: str
) -> None:
    """The local copy stays the playlist's one library entry; Liked Songs is not copied."""
    playlists = mass.music.playlists
    saved = await playlists.add_item_to_library(
        _provider_playlist("road-trip", SPOTIFY_INSTANCE, "spotify", "Road trip")
    )
    liked = await playlists.add_item_to_library(
        _provider_playlist(
            f"liked_songs-{SPOTIFY_INSTANCE}",
            SPOTIFY_INSTANCE,
            "spotify",
            "Liked Songs",
            translation_key="liked_songs",
        )
    )
    keep = case != "discard"

    builtin = await _remove_source_keeping_playlists(mass, SPOTIFY_INSTANCE, "spotify", keep)

    with pytest.raises(MediaNotFoundError):
        await playlists.get_library_item(liked.item_id)
    if keep:
        builtin.create_playlist.assert_awaited_once_with("Road trip", {MediaType.TRACK})
        assert await _lost_ids(mass, "playlist") == {(int(saved.item_id), "spotify", "road-trip")}
    else:
        builtin.create_playlist.assert_not_awaited()
        assert await _lost_ids(mass, "playlist") == set()
    if case == "copy_deleted":
        await playlists.remove_item_from_library(saved.item_id)
        assert await _lost_ids(mass, "playlist") == set()

    # a returning account, the same one or another, always loads as a new instance
    instance = NEW_SPOTIFY_INSTANCE
    returning = _provider_playlist("road-trip", instance, "spotify", "Road trip")
    synced = await _sync_playlists(mass, instance, "spotify", [returning])

    imported = await playlists.get_library_item_by_prov_mappings(returning.provider_mappings)
    if case == "returns":
        assert imported is None
        assert synced == set()
        copy = await playlists.get_library_item(saved.item_id)
        assert {mapping.provider_domain for mapping in copy.provider_mappings} == {"builtin"}
    else:
        assert imported is not None
        assert synced == {int(imported.item_id)}
    # a second sync changes nothing
    assert await _sync_playlists(mass, instance, "spotify", [returning]) == synced


async def test_a_kept_playlist_does_not_hide_a_same_named_playlist(mass: MusicAssistant) -> None:
    """Only the copied service playlist is recognized, never another one with its name."""
    playlists = mass.music.playlists
    await playlists.add_item_to_library(
        _provider_playlist("road-trip", SPOTIFY_INSTANCE, "spotify", "Road trip")
    )
    await _remove_source_keeping_playlists(mass, SPOTIFY_INSTANCE, "spotify", keep=True)

    other = _provider_playlist("another-road-trip", NEW_SPOTIFY_INSTANCE, "spotify", "Road trip")
    synced = await _sync_playlists(mass, NEW_SPOTIFY_INSTANCE, "spotify", [other])

    imported = await playlists.get_library_item_by_prov_mappings(other.provider_mappings)
    assert imported is not None
    assert synced == {int(imported.item_id)}


def _saved_track(instance: str, domain: str) -> Track:
    """Build a saved track whose album is not saved."""
    album = _make_album(
        "album-of-baker-street",
        instance,
        domain,
        "City to City",
        "Gerry Rafferty",
        in_library=False,
    )
    return _make_track(
        "baker-street", "Baker Street", album, list(album.artists), [(instance, domain, True)]
    )


def _track_service(instance: str, domain: str, tracks: list[Track]) -> MagicMock:
    """Create a returning streaming service that can look up tracks by id."""
    by_id = {track.item_id: track for track in tracks}
    service = _make_fake_streaming_provider(instance, domain, domain.title(), [])

    async def get_track(prov_track_id: str) -> Track:
        if prov_track_id not in by_id:
            raise MediaNotFoundError(f"Track {prov_track_id} not found on {instance}")
        return by_id[prov_track_id]

    service.get_track = AsyncMock(side_effect=get_track)
    service.initialized = asyncio.Event()
    service.initialized.set()
    service.unloading = False
    return service


@pytest.mark.parametrize(
    "case", ["match", "gone", "unplayable", "claimed", "linked", "unavailable", "discard"]
)
async def test_kept_track_is_linked_again_when_its_service_returns(
    mass: MusicAssistant, case: str
) -> None:
    """A kept track is looked up by the id it had on the service and linked again."""
    saved = await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    track_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=case != "discard")
    if case == "discard":
        with pytest.raises(MediaNotFoundError):
            await mass.music.tracks.get_library_item(track_id)
        assert await _lost_ids(mass, "track") == set()
        return
    assert await _lost_ids(mass, "track") == {(track_id, "tidal", "baker-street")}

    found = _saved_track(NEW_TIDAL_INSTANCE, "tidal")
    found.provider_mappings = {
        replace(mapping, in_library=False, available=case != "unplayable")
        for mapping in found.provider_mappings
    }
    claimed = None
    if case == "claimed":
        other = _saved_track(NEW_TIDAL_INSTANCE, "tidal")
        other.name = "Another recording"
        other.provider_mappings = set(found.provider_mappings)
        claimed = await mass.music.tracks.add_item_to_library(other)
    linked = None
    if case == "linked":
        linked = ProviderMapping(
            item_id="baker-street-remaster",
            provider_domain="tidal",
            provider_instance=NEW_TIDAL_INSTANCE,
            available=True,
            in_library=True,
        )
        await mass.music.tracks.add_provider_mappings(track_id, [linked])
    tidal = _track_service(NEW_TIDAL_INSTANCE, "tidal", [] if case == "gone" else [found])
    if case == "unavailable":
        tidal.get_track.side_effect = ProviderUnavailableError("Tidal is down")

    await mass.music.tracks.restore_lost_mappings(tidal)

    track = await mass.music.tracks.get_library_item(track_id)
    if case == "match":
        (mapping,) = track.provider_mappings
        assert (mapping.provider_instance, mapping.item_id) == (NEW_TIDAL_INSTANCE, "baker-street")
        assert mapping.available
        assert not mapping.in_library
        assert await _lost_ids(mass, "track") == set()
        # the kept track stays in the library listing
        listed = await mass.music.tracks.library_items(limit=50)
        assert track_id in {int(item.item_id) for item in listed}
        return
    if case in ("unplayable", "unavailable", "gone"):
        assert await _lost_ids(mass, "track") == {(track_id, "tidal", "baker-street")}
    else:
        assert await _lost_ids(mass, "track") == set()
    if case == "linked":
        assert track.provider_mappings == {linked}
        tidal.get_track.assert_not_awaited()
    else:
        assert not track.provider_mappings
    if claimed:
        assert (
            await mass.music.tracks.get_library_item(claimed.item_id)
        ).provider_mappings == claimed.provider_mappings


async def test_the_track_restore_does_not_wait_for_the_returning_accounts_track_sync(
    mass: MusicAssistant,
) -> None:
    """A kept track is linked again at once, while the account's own track sync still runs."""
    saved = await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    found = _saved_track(NEW_TIDAL_INSTANCE, "tidal")
    found.provider_mappings = {replace(m, in_library=False) for m in found.provider_mappings}
    tidal = _track_service(NEW_TIDAL_INSTANCE, "tidal", [found])
    running = MagicMock(finished_at=None)

    with patch.object(mass.tasks, "get_tasks_by_metadata", return_value=[running]):
        # waiting for that sync would not end within the limit
        await asyncio.wait_for(mass.music.tracks.restore_lost_mappings(tidal), timeout=5)

    (mapping,) = (await mass.music.tracks.get_library_item(saved.item_id)).provider_mappings
    assert (mapping.provider_instance, mapping.item_id) == (NEW_TIDAL_INSTANCE, "baker-street")
    assert not mapping.in_library
    assert await _lost_ids(mass, "track") == set()

    # the account's sync, finishing later, adds the track the account saves: the same entry
    synced = await mass.music.tracks.add_item_to_library(_saved_track(NEW_TIDAL_INSTANCE, "tidal"))
    assert synced.item_id == saved.item_id
    (mapping,) = (await mass.music.tracks.get_library_item(saved.item_id)).provider_mappings
    assert mapping.in_library


async def test_database_cleanup_keeps_stored_ids_of_items_that_still_exist(
    mass: MusicAssistant,
) -> None:
    """Each stored service id is checked against the items of its own media type."""
    album = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Remain in Light", "Talking Heads")
    )
    # more tracks and playlists than albums, so their ids are no album ids
    for number in range(3):
        extra = _saved_track(TIDAL_INSTANCE, "tidal")
        extra.item_id = extra.name = f"extra-{number}"
        extra.provider_mappings = {
            replace(mapping, item_id=extra.item_id) for mapping in extra.provider_mappings
        }
        track = await mass.music.tracks.add_item_to_library(extra)
        playlist = await mass.music.playlists.add_item_to_library(
            _provider_playlist(f"list-{number}", TIDAL_INSTANCE, "tidal", f"List {number}")
        )
    assert int(track.item_id) not in {
        int(album.item_id) for album in await mass.music.albums.library_items()
    }
    assert int(playlist.item_id) not in {
        int(album.item_id) for album in await mass.music.albums.library_items()
    }
    rows = {
        ("album", int(album.item_id), "tidal-release"),
        ("track", int(track.item_id), "extra-2"),
        ("playlist", int(playlist.item_id), "list-2"),
        ("track", 999999, "gone-track"),
        ("playlist", 999998, "gone-playlist"),
        ("album", 999997, "gone-album"),
    }
    for media_type, item_id, provider_item_id in rows:
        await mass.music.database.insert(
            DB_TABLE_LOST_PROVIDER_MAPPINGS,
            {
                "media_type": media_type,
                "item_id": item_id,
                "provider_domain": "tidal",
                "provider_item_id": provider_item_id,
            },
        )

    await mass.music._cleanup_database()

    kept = {
        (media_type, *row[::2])
        for media_type in ("album", "track", "playlist")
        for row in await _lost_ids(mass, media_type)
    }
    assert kept == {
        ("album", int(album.item_id), "tidal-release"),
        ("track", int(track.item_id), "extra-2"),
        ("playlist", int(playlist.item_id), "list-2"),
    }


@pytest.mark.parametrize("case", ["track_album", "saved", "liked"])
async def test_matching_an_album_keeps_it_out_of_the_library_unless_it_is_there(
    mass: MusicAssistant, case: str
) -> None:
    """
    A match links the album of a track without adding it, and a saved album as in stock.

    Only a kept album, in the library without being saved on a source, gets a relink record.
    """
    for domain, instance in (("tidal", TIDAL_INSTANCE), ("spotify", SPOTIFY_INSTANCE)):
        mass.config.set(
            f"{CONF_PROVIDERS}/{instance}",
            {
                "domain": domain,
                "type": ProviderType.MUSIC.value,
                "access": ProviderAccess(sharing=ProviderSharing.EVERYONE).to_dict(),
            },
        )
    album = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-toto",
            TIDAL_INSTANCE,
            "tidal",
            "Toto",
            "TOTO",
            in_library=case == "saved",
            year=1978,
        )
    )
    album_id = int(album.item_id)
    if case == "liked":
        await mass.music.favorites.set(MediaType.ALBUM, album_id, True, ["user-a"])
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [])
    match = [
        ProviderMapping(
            item_id="spotify-toto",
            provider_domain="spotify",
            provider_instance=SPOTIFY_INSTANCE,
            available=True,
        )
    ]
    with (
        patch.object(
            type(mass.music), "providers", new_callable=PropertyMock, return_value=[spotify]
        ),
        patch.object(mass.music.albums, "_match_provider", AsyncMock(return_value=match)),
    ):
        await mass.music.albums.match_providers(await mass.music.albums.get_library_item(album_id))

    after = await mass.music.albums.get_library_item(album_id)
    assert {m.provider_domain for m in after.provider_mappings} == {"tidal", "spotify"}
    relinks = await mass.music.database.get_rows_from_query(
        "SELECT evidence FROM relink_operations WHERE media_type = 'album' AND item_id = :id",
        {"id": album_id},
        limit=0,
    )
    retained = await mass.music.albums.is_retained(album_id)
    if case == "track_album":
        assert relinks == []
        assert retained is False
    elif case == "saved":
        # a record would keep a saved album in the library after it is unsaved on its source;
        # the album is retained as saved, which unsaving it clears
        assert relinks == []
        assert retained is True
    else:
        assert [row["evidence"] for row in relinks] == ["match"]
        assert retained is True


async def test_undoing_a_match_keeps_the_album_as_it_was(mass: MusicAssistant) -> None:
    """Undoing one of two matches does not rebuild the kept album from the other edition."""
    album_id = await _greyed_out_money_for_nothing(mass)
    remaster = _make_album(
        "sp-ds-2022",
        SPOTIFY_INSTANCE,
        "spotify",
        "Money For Nothing (2022 Remaster)",
        "Dire Straits",
        year=2022,
    )
    apple_match = _make_album(
        "am-ds-1988", APPLE_INSTANCE, "apple_music", "Money For Nothing", "Dire Straits", year=1988
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [remaster])
    apple = _make_fake_streaming_provider(APPLE_INSTANCE, "apple_music", "Apple", [apple_match])
    with _patch_providers(mass, [spotify, apple]):
        await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-2022")
        await mass.music.albums.confirm_match(album_id, APPLE_INSTANCE, "am-ds-1988")
        undone = await mass.music.albums.undo_match(album_id)
    assert {(pm.provider_instance, pm.item_id) for pm in undone.provider_mappings} == {
        (SPOTIFY_INSTANCE, "sp-ds-2022")
    }
    assert undone.name == "Money For Nothing"
    assert undone.year == 1988


async def test_a_confirmed_match_is_not_saved_in_that_account(mass: MusicAssistant) -> None:
    """A confirmed match links the kept album for playback, it is not saved in the account."""
    album_id = await _greyed_out_money_for_nothing(mass)
    match = _make_album(
        "sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    with _patch_providers(mass, [spotify]):
        confirmed = await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")
    (mapping,) = confirmed.provider_mappings
    assert mapping.in_library is False
    assert await mass.music.albums.is_retained(album_id)


async def test_a_failed_undo_leaves_the_album_as_it_was(mass: MusicAssistant) -> None:
    """Undoing an album without a match raises and does not put the album in the library."""
    album = await mass.music.albums.add_item_to_library(
        _make_album("sp-x", SPOTIFY_INSTANCE, "spotify", "Murmur", "R.E.M.", in_library=False)
    )
    assert not await mass.music.albums.is_retained(int(album.item_id))
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.undo_match(album.item_id)
    assert not await mass.music.albums.is_retained(int(album.item_id))


async def test_undo_only_removes_what_the_match_added(mass: MusicAssistant) -> None:
    """A match reviving the user's own unavailable link records nothing to undo."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits")
    )
    album_id = int(saved.item_id)
    await mass.music.albums.set_provider_mappings(
        album_id, [replace(pm, available=False) for pm in saved.provider_mappings]
    )
    match = _make_album(
        "sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits"
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    with _patch_providers(mass, [spotify]):
        await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")
        assert await mass.music.albums.relink_history(album_id) == []
        with pytest.raises(MediaNotFoundError):
            await mass.music.albums.undo_match(album_id)
    album = await mass.music.albums.get_library_item(album_id)
    assert {(pm.provider_instance, pm.item_id) for pm in album.provider_mappings} == {
        (SPOTIFY_INSTANCE, "sp-ds-1988")
    }


async def test_a_rejected_release_stays_rejected_on_another_account(
    mass: MusicAssistant,
) -> None:
    """A release rejected on one account is not proposed again by another account."""
    album_id = await _greyed_out_money_for_nothing(mass)
    match = _make_album(
        "sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    with _patch_providers(mass, [spotify]):
        await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")
        await mass.music.albums.undo_match(album_id)
    other = _make_album(
        "sp-ds-1988",
        NEW_SPOTIFY_INSTANCE,
        "spotify",
        "Money For Nothing",
        "Dire Straits",
        year=1988,
    )
    new_spotify = _make_fake_streaming_provider(NEW_SPOTIFY_INSTANCE, "spotify", "Spotify", [other])
    with _patch_providers(mass, [new_spotify]):
        assert await mass.music.albums.match_candidates(album_id) == []


async def test_one_failing_service_leaves_the_other_candidates(mass: MusicAssistant) -> None:
    """A service that cannot answer does not throw away the candidates of the others."""
    album_id = await _greyed_out_money_for_nothing(mass)
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [])
    spotify.search.side_effect = ResourceTemporarilyUnavailable("rate limited")
    apple = _make_fake_streaming_provider(
        APPLE_INSTANCE,
        "apple_music",
        "Apple",
        [
            _make_album(
                "am-ds",
                APPLE_INSTANCE,
                "apple_music",
                "Money For Nothing",
                "Dire Straits",
                year=1988,
            )
        ],
    )
    with _patch_providers(mass, [spotify, apple]):
        candidates = await mass.music.albums.match_candidates(album_id)
        assert [c["item_id"] for c in candidates] == ["am-ds"]
        with pytest.raises(ResourceTemporarilyUnavailable):
            await mass.music.albums.match_candidates(album_id, provider_instance=SPOTIFY_INSTANCE)


async def test_one_unreadable_album_does_not_stop_the_restore_of_the_others(
    mass: MusicAssistant,
) -> None:
    """An album the returning service can not read is skipped, the next one is restored."""
    first = await mass.music.albums.add_item_to_library(
        _make_album("tidal-bad", TIDAL_INSTANCE, "tidal", "Broken Album", "Talking Heads")
    )
    second = await mass.music.albums.add_item_to_library(
        _make_album("tidal-good", TIDAL_INSTANCE, "tidal", "Remain in Light", "Talking Heads")
    )
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    release = _make_album(
        "tidal-good", NEW_TIDAL_INSTANCE, "tidal", "Remain in Light", "Talking Heads"
    )
    tidal = _make_fake_streaming_provider(NEW_TIDAL_INSTANCE, "tidal", "Tidal", [release])
    good_lookup: Callable[[str], Awaitable[Album]] = tidal.get_album.side_effect

    async def _get_album(prov_album_id: str) -> Album:
        if prov_album_id == "tidal-bad":
            raise InvalidDataError("unparsable album")
        return await good_lookup(prov_album_id)

    tidal.get_album.side_effect = _get_album
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False

    await mass.music.albums.restore_lost_mappings(tidal)

    assert not (await mass.music.albums.get_library_item(first.item_id)).provider_mappings
    restored = await mass.music.albums.get_library_item(second.item_id)
    assert {(pm.provider_instance, pm.item_id) for pm in restored.provider_mappings} == {
        (NEW_TIDAL_INSTANCE, "tidal-good")
    }
    assert (int(first.item_id), "tidal", "tidal-bad") in await _lost_links(mass)


async def test_discarding_an_account_keeps_albums_kept_from_an_earlier_one(
    mass: MusicAssistant,
) -> None:
    """An album kept from a removed account stays when a later account is discarded."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Fear of Music", "Talking Heads")
    )
    album_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    release = _make_album(
        "tidal-release", NEW_TIDAL_INSTANCE, "tidal", "Fear of Music", "Talking Heads"
    )
    tidal = _make_fake_streaming_provider(NEW_TIDAL_INSTANCE, "tidal", "Tidal", [release])
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False
    await mass.music.albums.restore_lost_mappings(tidal)
    (mapping,) = (await mass.music.albums.get_library_item(album_id)).provider_mappings
    assert (mapping.provider_instance, mapping.in_library) == (NEW_TIDAL_INSTANCE, False)

    await _remove_source(mass, NEW_TIDAL_INSTANCE, "tidal", keep=False)

    album = await mass.music.albums.get_library_item(album_id)
    assert await mass.music.albums.is_retained(album_id)
    assert album.name == "Fear of Music"


async def test_a_removed_source_added_again_is_no_longer_treated_as_removed(
    mass: MusicAssistant,
) -> None:
    """A single-account source removed and added back links its items again."""
    await mass.music.cleanup_provider("radiobrowser")
    assert mass.music.is_removed_provider_instance("radiobrowser")
    radiobrowser = _make_fake_streaming_provider("radiobrowser", "radiobrowser", "Radio", [])
    radiobrowser.is_streaming_provider = False
    with patch.object(mass.music, "schedule_provider_sync", new_callable=AsyncMock):
        await mass.music.on_provider_loaded(radiobrowser)
    assert not mass.music.is_removed_provider_instance("radiobrowser")


async def test_merging_a_kept_album_keeps_it_in_the_library(mass: MusicAssistant) -> None:
    """A kept album merged into a duplicate passes on that it is kept, and its stored ids."""
    kept = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Little Creatures", "Talking Heads")
    )
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    duplicate = await mass.music.albums.add_item_to_library(
        _make_album(
            "sp-lc",
            SPOTIFY_INSTANCE,
            "spotify",
            "Little Creatures",
            "Talking Heads",
            in_library=False,
            version="Remastered",
        )
    )
    # like the album of a library track: a row, but not in the library
    await mass.music.albums.clear_library_retention(int(duplicate.item_id))
    assert not await mass.music.albums.is_retained(int(duplicate.item_id))

    await mass.music.albums.merge_library_items(duplicate.item_id, kept.item_id)

    target_id = int(duplicate.item_id)
    assert await mass.music.albums.is_retained(target_id)
    assert (target_id, "tidal", "tidal-release") in await _lost_links(mass)
    assert [album.item_id for album in await mass.music.albums.library_items()] == [
        duplicate.item_id
    ]


async def test_kept_albums_count_in_the_letter_index(mass: MusicAssistant) -> None:
    """The A-Z index counts the kept albums the listing shows, so a letter starts right."""
    kept = await mass.music.albums.add_item_to_library(
        _make_album("tidal-abba", TIDAL_INSTANCE, "tidal", "Abba Gold", "ABBA")
    )
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    assert not (await mass.music.albums.get_library_item(kept.item_id)).provider_mappings
    await mass.music.albums.add_item_to_library(
        _make_album("sp-cars", SPOTIFY_INSTANCE, "spotify", "Cars", "The Cars")
    )
    listing = [album.name for album in await mass.music.albums.library_items(order_by="name")]
    assert listing == ["Abba Gold", "Cars"]
    index = await mass.music.albums.letter_index()
    assert {entry["letter"]: entry["offset"] for entry in index} == {"A": 0, "C": 1}


async def test_kept_tracks_are_found_by_artist_name(mass: MusicAssistant) -> None:
    """A search by artist name also finds the artist's kept tracks."""
    track = await mass.music.tracks.add_item_to_library(
        Track(
            item_id="tidal-psycho",
            provider=TIDAL_INSTANCE,
            name="Psycho Killer",
            duration=260,
            artists=UniqueList(
                [
                    Artist(
                        item_id="tidal-th",
                        provider=TIDAL_INSTANCE,
                        name="Talking Heads",
                        provider_mappings={
                            ProviderMapping(
                                item_id="tidal-th",
                                provider_domain="tidal",
                                provider_instance=TIDAL_INSTANCE,
                            )
                        },
                    )
                ]
            ),
            provider_mappings={
                ProviderMapping(
                    item_id="tidal-psycho",
                    provider_domain="tidal",
                    provider_instance=TIDAL_INSTANCE,
                    in_library=True,
                )
            },
        )
    )
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    assert await mass.music.tracks.is_retained(int(track.item_id))
    found = await mass.music.tracks.library_items(search="talking heads")
    assert [t.item_id for t in found] == [track.item_id]


async def test_one_unreadable_track_does_not_stop_the_restore_of_the_others(
    mass: MusicAssistant,
) -> None:
    """A track the returning service can not read is skipped, the next one is linked again."""
    broken = _saved_track(TIDAL_INSTANCE, "tidal")
    broken.item_id = "broken"
    broken.name = "The Right Down Line"
    broken.provider_mappings = {replace(m, item_id="broken") for m in broken.provider_mappings}
    first = await mass.music.tracks.add_item_to_library(broken)
    second = await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    found = _saved_track(NEW_TIDAL_INSTANCE, "tidal")
    found.provider_mappings = {replace(m, in_library=False) for m in found.provider_mappings}
    tidal = _track_service(NEW_TIDAL_INSTANCE, "tidal", [found])
    lookup: Callable[[str], Awaitable[Track]] = tidal.get_track.side_effect

    async def get_track(prov_track_id: str) -> Track:
        if prov_track_id == "broken":
            raise InvalidDataError("unparsable track")
        return await lookup(prov_track_id)

    tidal.get_track.side_effect = get_track

    await mass.music.tracks.restore_lost_mappings(tidal)

    assert not (await mass.music.tracks.get_library_item(first.item_id)).provider_mappings
    (mapping,) = (await mass.music.tracks.get_library_item(second.item_id)).provider_mappings
    assert (mapping.provider_instance, mapping.item_id) == (NEW_TIDAL_INSTANCE, "baker-street")
    assert (int(first.item_id), "tidal", "broken") in await _lost_ids(mass, "track")


@pytest.mark.parametrize("keep", [True, False])
async def test_removing_a_source_stops_its_sync_first(mass: MusicAssistant, keep: bool) -> None:
    """A sync still running could add back what the removal deletes, so it is stopped first."""
    album = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Fear of Music", "Talking Heads")
    )
    retained_when_stopped: list[bool] = []

    async def stop_syncs(*_args: Any, **_kwargs: Any) -> None:
        retained_when_stopped.append(await mass.music.albums.is_retained(int(album.item_id)))

    with patch.object(mass.music, "unschedule_provider_sync", side_effect=stop_syncs) as stop:
        await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=keep)

    # stopped before anything was removed, its schedule kept should the removal fail
    assert stop.await_args_list[0].args == (TIDAL_INSTANCE,)
    assert stop.await_args_list[0].kwargs == {"clear_persisted_state": False}
    assert retained_when_stopped[0]


async def test_a_removal_that_fails_starts_the_sync_again(mass: MusicAssistant) -> None:
    """When Keep library can not copy the playlists, the source stays and syncs again."""
    config_key = f"{CONF_PROVIDERS}/{TIDAL_INSTANCE}"
    mass.config.set(config_key, {"domain": "tidal", "type": ProviderType.MUSIC.value})
    with (
        patch.object(mass.music, "unschedule_provider_sync", new_callable=AsyncMock),
        patch.object(mass.music, "schedule_provider_sync", new_callable=AsyncMock) as resume,
        patch.object(
            mass.music.playlists,
            "preserve_provider_playlists",
            side_effect=ProviderUnavailableError("Tidal is down"),
        ),
        pytest.raises(ProviderUnavailableError),
    ):
        await mass.config.remove_provider_config(TIDAL_INSTANCE, keep_library=True)

    assert mass.config.get(config_key) is not None
    resume.assert_awaited_once_with(TIDAL_INSTANCE)


async def _restore_until_given_up(
    mass: MusicAssistant, media_type: str, service: MagicMock, loads: int
) -> None:
    """Load a returning service the given number of times."""
    controller = mass.music.albums if media_type == "album" else mass.music.tracks
    for _ in range(loads):
        await controller.restore_lost_mappings(service)


@pytest.mark.parametrize("case", ["gone", "unplayable"])
async def test_a_kept_album_is_looked_up_ten_times_at_most(mass: MusicAssistant, case: str) -> None:
    """After ten loads without a playable copy the stored id is kept but no longer looked up."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Little Creatures", "Talking Heads")
    )
    album_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    release = _make_album(
        "tidal-release", NEW_TIDAL_INSTANCE, "tidal", "Little Creatures", "Talking Heads"
    )
    release.provider_mappings = {
        replace(mapping, available=False) for mapping in release.provider_mappings
    }
    tidal = _make_fake_streaming_provider(
        NEW_TIDAL_INSTANCE, "tidal", "Tidal", [] if case == "gone" else [release]
    )
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False

    await _restore_until_given_up(mass, "album", tidal, LOST_LOOKUP_ATTEMPTS + 2)

    assert tidal.get_album.await_count == LOST_LOOKUP_ATTEMPTS
    # the album stays kept, with its stored id, and can be matched by hand
    assert await mass.music.albums.is_retained(album_id)
    assert await _lost_links(mass) == {(album_id, "tidal", "tidal-release")}


async def test_a_load_that_can_not_reach_the_service_is_not_counted(
    mass: MusicAssistant,
) -> None:
    """Only a load that asked the service and got no playable copy counts as a miss."""
    saved = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Naked", "Talking Heads")
    )
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    tidal = _make_fake_streaming_provider(NEW_TIDAL_INSTANCE, "tidal", "Tidal", [])
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False
    tidal.get_album.side_effect = ProviderUnavailableError("Tidal is down")

    await _restore_until_given_up(mass, "album", tidal, LOST_LOOKUP_ATTEMPTS + 2)

    assert tidal.get_album.await_count == LOST_LOOKUP_ATTEMPTS + 2
    row = await mass.music.database.get_row(
        DB_TABLE_LOST_PROVIDER_MAPPINGS, {"media_type": "album", "item_id": int(saved.item_id)}
    )
    assert row is not None
    assert row["lookups_not_found"] == 0


async def test_a_kept_track_is_looked_up_ten_times_at_most(mass: MusicAssistant) -> None:
    """A kept track the service never finds is no longer looked up after ten loads."""
    saved = await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    tidal = _track_service(NEW_TIDAL_INSTANCE, "tidal", [])

    await _restore_until_given_up(mass, "track", tidal, LOST_LOOKUP_ATTEMPTS + 2)

    assert tidal.get_track.await_count == LOST_LOOKUP_ATTEMPTS
    assert await mass.music.tracks.is_retained(int(saved.item_id))
    assert await _lost_ids(mass, "track") == {(int(saved.item_id), "tidal", "baker-street")}


async def test_a_library_from_before_the_count_gets_it_at_startup(mass: MusicAssistant) -> None:
    """The count is added to an existing table of stored ids, which keeps its rows."""
    database = mass.music.database
    await database.insert(
        DB_TABLE_LOST_PROVIDER_MAPPINGS,
        {"media_type": "album", "item_id": 1, "provider_domain": "tidal", "provider_item_id": "x"},
    )
    await database.execute(
        f"ALTER TABLE {DB_TABLE_LOST_PROVIDER_MAPPINGS} DROP COLUMN lookups_not_found"
    )

    await mass.music._MusicDatabaseSetupMixin__create_database_tables()  # type: ignore[attr-defined]

    rows = await database.get_rows_from_query(
        f"SELECT provider_item_id, lookups_not_found FROM {DB_TABLE_LOST_PROVIDER_MAPPINGS}"
    )
    assert [(row["provider_item_id"], row["lookups_not_found"]) for row in rows] == [("x", 0)]


def _saved_artist(instance: str, domain: str) -> Artist:
    """Build an artist the account follows."""
    return Artist(
        item_id="gerry-rafferty",
        provider=instance,
        name="Gerry Rafferty",
        provider_mappings={
            ProviderMapping(
                item_id="gerry-rafferty",
                provider_domain=domain,
                provider_instance=instance,
                available=True,
                in_library=True,
            )
        },
    )


def _artist_service(instance: str, domain: str, artists: list[Artist]) -> MagicMock:
    """Create a returning streaming service that can look up artists by id."""
    by_id = {artist.item_id: artist for artist in artists}
    service = _track_service(instance, domain, [])

    async def get_artist(prov_artist_id: str) -> Artist:
        if prov_artist_id not in by_id:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found on {instance}")
        return by_id[prov_artist_id]

    service.get_artist = AsyncMock(side_effect=get_artist)
    return service


@pytest.mark.parametrize("case", ["match", "gone", "linked", "unavailable"])
async def test_kept_artist_is_linked_again_when_its_service_returns(
    mass: MusicAssistant, case: str
) -> None:
    """A kept artist is looked up by the id it had on the service and linked again."""
    saved = await mass.music.artists.add_item_to_library(_saved_artist(TIDAL_INSTANCE, "tidal"))
    artist_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    assert await _lost_ids(mass, "artist") == {(artist_id, "tidal", "gerry-rafferty")}

    found = _saved_artist(NEW_TIDAL_INSTANCE, "tidal")
    found.provider_mappings = {
        replace(mapping, in_library=False) for mapping in found.provider_mappings
    }
    linked = None
    if case == "linked":
        linked = ProviderMapping(
            item_id="gerry-rafferty-2",
            provider_domain="tidal",
            provider_instance=NEW_TIDAL_INSTANCE,
            available=True,
            in_library=True,
        )
        await mass.music.artists.add_provider_mappings(artist_id, [linked])
    tidal = _artist_service(NEW_TIDAL_INSTANCE, "tidal", [] if case == "gone" else [found])
    if case == "unavailable":
        tidal.get_artist.side_effect = ProviderUnavailableError("Tidal is down")

    await mass.music.artists.restore_lost_mappings(tidal)

    artist = await mass.music.artists.get_library_item(artist_id)
    if case == "match":
        (mapping,) = artist.provider_mappings
        assert (mapping.provider_instance, mapping.item_id) == (
            NEW_TIDAL_INSTANCE,
            "gerry-rafferty",
        )
        assert not mapping.in_library
        assert await _lost_ids(mass, "artist") == set()
        assert await mass.music.artists.is_retained(artist_id)
        return
    if case == "linked":
        assert artist.provider_mappings == {linked}
        tidal.get_artist.assert_not_awaited()
        assert await _lost_ids(mass, "artist") == set()
        return
    assert not artist.provider_mappings
    assert await _lost_ids(mass, "artist") == {(artist_id, "tidal", "gerry-rafferty")}
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT lookups_not_found FROM {DB_TABLE_LOST_PROVIDER_MAPPINGS} "
        "WHERE media_type = 'artist'"
    )
    # a service that is down did not say the artist is gone
    assert [row["lookups_not_found"] for row in rows] == [1 if case == "gone" else 0]


async def _relink_report(mass: MusicAssistant, instance: str) -> str | None:
    """Return the report of the relink summary task, once it has run."""
    task_id = f"restored_links_report_{instance}"
    for _ in range(200):
        with contextlib.suppress(InvalidDataError):
            task = mass.tasks.get_task(task_id)
            if task.report and task.finished_at:
                return task.report
        await asyncio.sleep(0.01)
    return None


async def test_a_returning_service_shows_what_it_linked_again(mass: MusicAssistant) -> None:
    """After the lookups a summary counts what was linked again and what was not found."""
    album = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Reckless", "Bryan Adams")
    )
    await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    await mass.music.artists.add_item_to_library(_saved_artist(TIDAL_INSTANCE, "tidal"))
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    mass.config.set(f"{CONF_PROVIDERS}/{NEW_TIDAL_INSTANCE}", {"domain": "tidal", "type": "music"})
    found_artist = _saved_artist(NEW_TIDAL_INSTANCE, "tidal")
    found_artist.provider_mappings = {
        replace(mapping, in_library=False) for mapping in found_artist.provider_mappings
    }
    # the album and the followed artist are still on the service, the track is gone
    tidal = _artist_service(NEW_TIDAL_INSTANCE, "tidal", [found_artist])
    returned = _make_album(
        "tidal-release", NEW_TIDAL_INSTANCE, "tidal", "Reckless", "Bryan Adams", in_library=False
    )
    tidal.get_album = AsyncMock(return_value=returned)
    tidal.get_album_tracks = AsyncMock(return_value=[])

    with patch.object(mass.music.albums, "restore_tidal_matches", new_callable=AsyncMock):
        await mass.music._restore_album_matches(tidal)

    report = await _relink_report(mass, NEW_TIDAL_INSTANCE)
    assert report is not None
    assert "Albums: 1 linked again, 0 not linked" in report
    assert "Tracks: 0 linked again, 1 not linked" in report
    # the album's own artist, followed in the account too, is not on the service
    assert "Artists: 1 linked again, 1 not linked" in report
    assert (await mass.music.albums.get_library_item(album.item_id)).provider_mappings

    # a later load with nothing to look up shows no new summary
    await _restore_until_given_up(mass, "track", tidal, LOST_LOOKUP_ATTEMPTS)
    for _ in range(LOST_LOOKUP_ATTEMPTS):
        await mass.music.artists.restore_lost_mappings(tidal)
    with (
        patch.object(mass.music.albums, "restore_tidal_matches", new_callable=AsyncMock),
        patch.object(mass.music, "_report_restored_links", new_callable=AsyncMock) as report_mock,
    ):
        await mass.music._restore_album_matches(tidal)
    report_mock.assert_not_awaited()


async def test_removing_a_source_leaves_no_settings_behind(mass: MusicAssistant) -> None:
    """A removed source's sync schedules and Keep library choice are not kept."""
    states_key = "core/tasks/scheduled_task_states"
    sync_state = {"status": "success", "schedule_enabled": True}
    mass.config.set(
        states_key,
        {
            f"music_sync_{TIDAL_INSTANCE}_track": sync_state,
            f"music_sync_{TIDAL_INSTANCE}_playlist": sync_state,
        },
    )

    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)

    assert mass.config.get(states_key, {}) == {}
    values = mass.config.get("core/music/values", {})
    assert f"discard_library_{TIDAL_INSTANCE}" not in values


async def test_settings_of_sources_removed_earlier_are_forgotten_at_startup(
    mass: MusicAssistant,
) -> None:
    """Leftovers of removed sources go, those of configured or pending sources stay."""
    states_key = "core/tasks/scheduled_task_states"
    sync_state = {"status": "success", "schedule_enabled": True}
    mass.config.set(f"{CONF_PROVIDERS}/{SPOTIFY_INSTANCE}", {"domain": "spotify", "type": "music"})
    mass.config.set_raw_core_config_value("music", CONF_DELETED_PROVIDERS, [APPLE_INSTANCE])
    mass.config.set(
        states_key,
        {
            f"music_sync_{TIDAL_INSTANCE}_track": sync_state,
            f"music_sync_{SPOTIFY_INSTANCE}_track": sync_state,
            f"music_sync_{APPLE_INSTANCE}_album": sync_state,
            "music_library_backup": sync_state,
        },
    )
    for instance in (TIDAL_INSTANCE, SPOTIFY_INSTANCE, APPLE_INSTANCE):
        mass.config.set_raw_core_config_value("music", f"discard_library_{instance}", None)

    mass.music._forget_removed_source_settings()

    assert set(mass.config.get(states_key, {})) == {
        f"music_sync_{SPOTIFY_INSTANCE}_track",
        f"music_sync_{APPLE_INSTANCE}_album",
        "music_library_backup",
    }
    values = mass.config.get("core/music/values", {})
    assert {key for key in values if key.startswith("discard_library_")} == {
        f"discard_library_{SPOTIFY_INSTANCE}",
        f"discard_library_{APPLE_INSTANCE}",
    }


async def _kept_album_with_track(mass: MusicAssistant) -> tuple[int, int]:
    """Add a saved Tidal album with one track, remove Tidal and return (album id, track id)."""
    album = _make_album("tidal-ds", TIDAL_INSTANCE, "tidal", "Money For Nothing", "Dire Straits")
    saved_album = await mass.music.albums.add_item_to_library(album)
    track = await mass.music.tracks.add_item_to_library(
        _make_track(
            "tidal-sultans",
            "Sultans of Swing",
            album,
            list(album.artists),
            [(TIDAL_INSTANCE, "tidal", False)],
        )
    )
    await mass.music.cleanup_provider(TIDAL_INSTANCE)
    return int(saved_album.item_id), int(track.item_id)


@pytest.mark.parametrize("saved_in_account", [False, True])
async def test_undoing_a_match_unlinks_the_tracks_it_linked(
    mass: MusicAssistant, saved_in_account: bool
) -> None:
    """Undo also removes the album tracks' links into the withdrawn release, unless saved."""
    album_id, track_id = await _kept_album_with_track(mass)
    match = _make_album(
        "sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
    )
    release_track = _make_track(
        "sp-sultans",
        "Sultans of Swing",
        match,
        list(match.artists),
        [(SPOTIFY_INSTANCE, "spotify", False)],
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    spotify.get_album_tracks = AsyncMock(return_value=[release_track])
    with _patch_providers(mass, [spotify]):
        await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")
        # opening the album links its tracks to the release's tracks
        await mass.music.tracks.add_unclaimed_provider_mappings(
            track_id,
            [
                ProviderMapping(
                    item_id="sp-sultans",
                    provider_domain="spotify",
                    provider_instance=SPOTIFY_INSTANCE,
                    available=True,
                    in_library=saved_in_account,
                )
            ],
        )
        with patch.object(
            mass.music.albums,
            "_get_provider_album_tracks",
            AsyncMock(return_value=[release_track]),
        ):
            await mass.music.albums.undo_match(album_id)

    track = await mass.music.tracks.get_library_item(track_id)
    links = {(pm.provider_instance, pm.item_id) for pm in track.provider_mappings}
    if saved_in_account:
        assert links == {(SPOTIFY_INSTANCE, "sp-sultans")}
    else:
        assert links == set()
        # the kept album keeps its track, without a link
        assert [t.item_id for t in await mass.music.albums.get_library_album_tracks(album_id)] == [
            str(track_id)
        ]


async def test_confirming_a_release_of_another_library_album_does_not_merge_them(
    mass: MusicAssistant,
) -> None:
    """A confirmed match never merges two library albums: it is refused with a clear error."""
    album_id = await _greyed_out_money_for_nothing(mass)
    # another library album that holds the release, as an earlier wrong match left it
    other = await mass.music.albums.add_item_to_library(
        _make_album("sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Brothers in Arms", "Mark Knopfler")
    )
    match = _make_album(
        "sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    with _patch_providers(mass, [spotify]), pytest.raises(InvalidDataError):
        await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")

    kept = await mass.music.albums.get_library_item(album_id)
    assert kept.provider_mappings == set()
    assert await mass.music.albums.relink_history(album_id) == []
    still = await mass.music.albums.get_library_item(other.item_id)
    assert {(pm.provider_instance, pm.item_id) for pm in still.provider_mappings} == {
        (SPOTIFY_INSTANCE, "sp-ds-1988")
    }


async def test_matching_the_album_of_a_track_by_hand_keeps_it_out_of_the_library(
    mass: MusicAssistant,
) -> None:
    """Confirming a match for an album that is not in the library only links it."""
    album = await mass.music.albums.add_item_to_library(
        _make_album("tidal-x", TIDAL_INSTANCE, "tidal", "Murmur", "R.E.M.", in_library=False)
    )
    album_id = int(album.item_id)
    match = _make_album("sp-murmur", SPOTIFY_INSTANCE, "spotify", "Murmur", "R.E.M.")
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    with _patch_providers(mass, [spotify]):
        linked = await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-murmur")
    assert (SPOTIFY_INSTANCE, "sp-murmur") in {
        (pm.provider_instance, pm.item_id) for pm in linked.provider_mappings
    }
    assert await mass.music.albums.relink_history(album_id) == []
    assert not await mass.music.albums.is_retained(album_id)


async def test_confirming_a_release_clears_its_rejection_on_every_account(
    mass: MusicAssistant,
) -> None:
    """A release rejected on one account and confirmed on another is no longer rejected."""
    album_id = await _greyed_out_money_for_nothing(mass)
    match = _make_album(
        "sp-ds-1988", SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits", year=1988
    )
    spotify = _make_fake_streaming_provider(SPOTIFY_INSTANCE, "spotify", "Spotify", [match])
    with _patch_providers(mass, [spotify]):
        await mass.music.albums.confirm_match(album_id, SPOTIFY_INSTANCE, "sp-ds-1988")
        await mass.music.albums.undo_match(album_id)
    assert await mass.music.albums._get_rejected_candidates(album_id)
    other = _make_album(
        "sp-ds-1988", NEW_SPOTIFY_INSTANCE, "spotify", "Money For Nothing", "Dire Straits"
    )
    new_spotify = _make_fake_streaming_provider(NEW_SPOTIFY_INSTANCE, "spotify", "Spotify", [other])
    with _patch_providers(mass, [new_spotify]):
        await mass.music.albums.confirm_match(album_id, NEW_SPOTIFY_INSTANCE, "sp-ds-1988")
    assert not await mass.music.albums._get_rejected_candidates(album_id)


async def test_an_unexpected_error_does_not_stop_the_restore_of_the_others(
    mass: MusicAssistant,
) -> None:
    """An album the restore can not handle is logged and counted; the next one is restored."""
    first = await mass.music.albums.add_item_to_library(
        _make_album("tidal-bad", TIDAL_INSTANCE, "tidal", "Broken Album", "Talking Heads")
    )
    second = await mass.music.albums.add_item_to_library(
        _make_album("tidal-good", TIDAL_INSTANCE, "tidal", "Remain in Light", "Talking Heads")
    )
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    release = _make_album(
        "tidal-good", NEW_TIDAL_INSTANCE, "tidal", "Remain in Light", "Talking Heads"
    )
    tidal = _make_fake_streaming_provider(NEW_TIDAL_INSTANCE, "tidal", "Tidal", [release])
    good_lookup: Callable[[str], Awaitable[Album]] = tidal.get_album.side_effect

    async def _get_album(prov_album_id: str) -> Album:
        if prov_album_id == "tidal-bad":
            raise KeyError("unexpected answer")
        return await good_lookup(prov_album_id)

    tidal.get_album.side_effect = _get_album
    tidal.initialized = asyncio.Event()
    tidal.initialized.set()
    tidal.unloading = False

    await mass.music.albums.restore_lost_mappings(tidal)

    assert (await mass.music.albums.get_library_item(second.item_id)).provider_mappings
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT lookups_not_found FROM {DB_TABLE_LOST_PROVIDER_MAPPINGS} "
        "WHERE item_id = :item_id AND media_type = 'album'",
        {"item_id": int(first.item_id)},
    )
    assert [row["lookups_not_found"] for row in rows] == [1]


async def test_one_failing_step_does_not_stop_the_other_restores(mass: MusicAssistant) -> None:
    """A restore step that fails is logged; the later steps still run."""
    tidal = _make_fake_streaming_provider(NEW_TIDAL_INSTANCE, "tidal", "Tidal", [])
    with (
        patch.object(
            mass.music.albums,
            "restore_lost_mappings",
            AsyncMock(side_effect=RuntimeError("broken")),
        ),
        patch.object(mass.music.albums, "restore_tidal_matches", new_callable=AsyncMock),
        patch.object(mass.music.tracks, "restore_lost_mappings", new_callable=AsyncMock) as tracks,
        patch.object(mass.music.tracks, "link_parts_of_kept_tracks", new_callable=AsyncMock),
        patch.object(
            mass.music.artists, "restore_lost_mappings", new_callable=AsyncMock
        ) as artists,
    ):
        await mass.music._restore_album_matches(tidal)
    tracks.assert_awaited_once_with(tidal)
    artists.assert_awaited_once_with(tidal)


async def test_a_service_without_albums_starts_the_restore(mass: MusicAssistant) -> None:
    """A service with tracks and artists but no albums (SoundCloud) links its kept music too."""
    service = _make_fake_streaming_provider("soundcloud--Qr12", "soundcloud", "SoundCloud", [])
    service.supported_media_types = {MediaType.TRACK, MediaType.ARTIST, MediaType.PLAYLIST}
    started: list[str] = []

    def create_task(target: Any, *_args: Any, task_id: str | None = None, **_kwargs: Any) -> None:
        target.close()
        started.append(task_id or "")

    with (
        patch.object(mass.music, "schedule_provider_sync", new_callable=AsyncMock),
        patch.object(mass, "create_task", side_effect=create_task),
    ):
        await mass.music.on_provider_loaded(service)
    assert started == ["restore_album_matches_soundcloud--Qr12"]


async def test_a_new_removal_looks_up_an_id_again_that_was_given_up(
    mass: MusicAssistant,
) -> None:
    """Storing an id again at a later removal starts its lookups afresh."""
    album = await mass.music.albums.add_item_to_library(
        _make_album("tidal-release", TIDAL_INSTANCE, "tidal", "Reckless", "Bryan Adams")
    )
    await mass.music.database.insert(
        DB_TABLE_LOST_PROVIDER_MAPPINGS,
        {
            "media_type": "album",
            "item_id": int(album.item_id),
            "provider_domain": "tidal",
            "provider_item_id": "tidal-release",
            "lookups_not_found": LOST_LOOKUP_ATTEMPTS,
        },
    )
    await mass.music._remember_lost_links(TIDAL_INSTANCE)
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT lookups_not_found FROM {DB_TABLE_LOST_PROVIDER_MAPPINGS} "
        "WHERE media_type = 'album' AND item_id = :item_id",
        {"item_id": int(album.item_id)},
    )
    assert [row["lookups_not_found"] for row in rows] == [0]


async def test_removing_a_source_keeps_only_its_own_liked_albums(mass: MusicAssistant) -> None:
    """A removal retains the liked albums of the source removed, not those of other sources."""
    own = await mass.music.albums.add_item_to_library(
        _make_album(
            "tidal-own", TIDAL_INSTANCE, "tidal", "Reckless", "Bryan Adams", in_library=False
        )
    )
    other = await mass.music.albums.add_item_to_library(
        _make_album("sp-other", SPOTIFY_INSTANCE, "spotify", "Murmur", "R.E.M.", in_library=False)
    )
    for album in (own, other):
        await mass.music.favorites.set(MediaType.ALBUM, int(album.item_id), True, ["user-a"])
    await mass.music.cleanup_provider(TIDAL_INSTANCE)
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT item_id FROM {DB_TABLE_LIBRARY_RETENTION} "
        "WHERE media_type = 'album' AND source = 'favorite'",
        limit=0,
    )
    assert {row["item_id"] for row in rows} == {int(own.item_id)}


async def test_turning_a_sync_off_keeps_its_saved_schedule(mass: MusicAssistant) -> None:
    """Unregistering a sync that is not registered keeps its state; a removal forgets it."""
    task_id = mass.music._get_sync_task_id(SPOTIFY_INSTANCE, MediaType.ALBUM)
    mass.tasks._set_persisted_task_states({task_id: {"paused": True}})
    mass.tasks.unregister_scheduled_task(task_id)
    assert task_id in mass.tasks._get_persisted_task_states()
    await mass.music.unschedule_provider_sync(SPOTIFY_INSTANCE)
    assert task_id not in mass.tasks._get_persisted_task_states()


async def test_database_cleanup_forgets_stored_ids_of_deleted_artists(
    mass: MusicAssistant,
) -> None:
    """A stored service id of an artist that no longer exists is removed by the cleanup."""
    await mass.music.database.insert(
        DB_TABLE_LOST_PROVIDER_MAPPINGS,
        {
            "media_type": "artist",
            "item_id": 999996,
            "provider_domain": "tidal",
            "provider_item_id": "gone-artist",
        },
    )
    await mass.music._cleanup_database()
    assert await _lost_ids(mass, "artist") == set()


async def test_keep_library_leaves_a_playlist_another_account_saves_live(
    mass: MusicAssistant,
) -> None:
    """A playlist another account still saves is not frozen into a local copy."""
    playlists = mass.music.playlists
    shared = _provider_playlist("road-trip", SPOTIFY_INSTANCE, "spotify", "Road trip")
    shared.provider_mappings.add(
        ProviderMapping(
            item_id="road-trip",
            provider_instance=NEW_SPOTIFY_INSTANCE,
            provider_domain="spotify",
            in_library=True,
        )
    )
    saved = await playlists.add_item_to_library(shared)

    builtin = await _remove_source_keeping_playlists(mass, SPOTIFY_INSTANCE, "spotify", True)

    builtin.create_playlist.assert_not_awaited()
    live = await playlists.get_library_item(saved.item_id)
    assert {(pm.provider_instance, pm.item_id) for pm in live.provider_mappings} == {
        (NEW_SPOTIFY_INSTANCE, "road-trip")
    }


async def test_a_kept_playlist_does_not_stand_in_for_another_users_account(
    mass: MusicAssistant,
) -> None:
    """Another user's account imports its own live copy of a playlist kept for someone else."""
    playlists = mass.music.playlists
    await playlists.add_item_to_library(
        _provider_playlist("road-trip", SPOTIFY_INSTANCE, "spotify", "Road trip")
    )
    await _remove_source_keeping_playlists(mass, SPOTIFY_INSTANCE, "spotify", keep=True)
    mass.config.set(
        f"{CONF_PROVIDERS}/{NEW_SPOTIFY_INSTANCE}",
        {
            "domain": "spotify",
            "type": ProviderType.MUSIC.value,
            "access": ProviderAccess(owner="user-b", sharing=ProviderSharing.PRIVATE).to_dict(),
        },
    )
    returning = _provider_playlist("road-trip", NEW_SPOTIFY_INSTANCE, "spotify", "Road trip")
    synced = await _sync_playlists(mass, NEW_SPOTIFY_INSTANCE, "spotify", [returning])
    imported = await playlists.get_library_item_by_prov_mappings(returning.provider_mappings)
    assert imported is not None
    assert synced == {int(imported.item_id)}


async def test_keep_library_explains_a_source_that_is_not_connected(
    mass: MusicAssistant,
) -> None:
    """Keep library on a source it can not read refuses before anything is copied."""
    playlists = mass.music.playlists
    saved = await playlists.add_item_to_library(
        _provider_playlist("road-trip", SPOTIFY_INSTANCE, "spotify", "Road trip")
    )
    with (
        patch.object(playlists, "_playlist_provider", return_value=None),
        pytest.raises(ProviderUnavailableError, match="not connected"),
    ):
        await playlists.preserve_provider_playlists(SPOTIFY_INSTANCE)
    unchanged = await playlists.get_library_item(saved.item_id)
    assert {pm.provider_domain for pm in unchanged.provider_mappings} == {"spotify"}


async def test_a_source_being_removed_does_not_start_its_sync_again(
    mass: MusicAssistant,
) -> None:
    """While a source is prepared for removal, nothing schedules or starts its sync."""
    mass.music._removing_provider_instances.add(SPOTIFY_INSTANCE)
    with patch.object(
        mass.music, "_schedule_provider_mediatype_sync", new_callable=AsyncMock
    ) as schedule:
        await mass.music.schedule_provider_sync(SPOTIFY_INSTANCE)
        assert await mass.music.start_sync(providers=[SPOTIFY_INSTANCE]) == []
    schedule.assert_not_awaited()


async def test_the_album_and_artist_of_a_kept_track_are_linked_again(
    mass: MusicAssistant,
) -> None:
    """Once a kept track is linked again, its unlinked album and artist are linked too."""
    saved = await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    track_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    kept = await mass.music.tracks.get_library_item(track_id)
    assert kept.album is not None
    album_id = int(kept.album.item_id)
    artist_id = int(kept.artists[0].item_id)
    assert not (await mass.music.albums.get_library_item(album_id)).provider_mappings

    found = _saved_track(NEW_TIDAL_INSTANCE, "tidal")
    found.provider_mappings = {
        replace(mapping, in_library=False) for mapping in found.provider_mappings
    }
    tidal = _track_service(NEW_TIDAL_INSTANCE, "tidal", [found])
    await mass.music.tracks.restore_lost_mappings(tidal)
    await mass.music.tracks.link_parts_of_kept_tracks(tidal)

    album = await mass.music.albums.get_library_item(album_id)
    assert {
        (pm.provider_instance, pm.item_id, pm.in_library) for pm in album.provider_mappings
    } == {(NEW_TIDAL_INSTANCE, "album-of-baker-street", False)}
    artist = await mass.music.artists.get_library_item(artist_id)
    assert {(pm.provider_instance, pm.in_library) for pm in artist.provider_mappings} == {
        (NEW_TIDAL_INSTANCE, False)
    }
    assert not await mass.music.albums.is_retained(album_id)


async def test_kept_track_parts_that_can_not_be_linked_do_not_hold_back_the_others(
    mass: MusicAssistant,
) -> None:
    """The parts looked at per load are picked at random, so the rest are reached later."""
    saved = await mass.music.tracks.add_item_to_library(_saved_track(TIDAL_INSTANCE, "tidal"))
    track_id = int(saved.item_id)
    await _remove_source(mass, TIDAL_INSTANCE, "tidal", keep=True)
    kept = await mass.music.tracks.get_library_item(track_id)
    assert kept.album is not None
    album_id = int(kept.album.item_id)
    # a second album credited on the kept track whose name the service does not know
    other = await mass.music.albums.add_item_to_library(
        _make_album("greatest-hits", "builtin", "builtin", "Greatest Hits", "Someone Else")
    )
    other_id = int(other.item_id)
    assert other_id > album_id
    for table in (DB_TABLE_PROVIDER_MAPPINGS, DB_TABLE_LIBRARY_RETENTION):
        await mass.music.database.execute(
            f"DELETE FROM {table} WHERE media_type = 'album' AND item_id = :item_id",
            {"item_id": other_id},
        )
    await mass.music.database.insert(
        DB_TABLE_ALBUM_TRACKS,
        {"track_id": track_id, "album_id": other_id, "disc_number": 1, "track_number": 1},
    )

    found = _saved_track(NEW_TIDAL_INSTANCE, "tidal")
    found.provider_mappings = {
        replace(mapping, in_library=False) for mapping in found.provider_mappings
    }
    tidal = _track_service(NEW_TIDAL_INSTANCE, "tidal", [found])
    await mass.music.tracks.restore_lost_mappings(tidal)

    def newest_first(rows: list[Any]) -> None:
        rows.sort(key=lambda row: -int(row["item_id"]))

    def oldest_first(rows: list[Any]) -> None:
        rows.sort(key=lambda row: int(row["item_id"]))

    with patch(f"{tracks_module.__name__}._KEPT_TRACK_PARTS_PER_LOAD", 1):
        with patch.object(random, "shuffle", side_effect=newest_first):
            await mass.music.tracks.link_parts_of_kept_tracks(tidal)
        assert not (await mass.music.albums.get_library_item(album_id)).provider_mappings
        with patch.object(random, "shuffle", side_effect=oldest_first):
            await mass.music.tracks.link_parts_of_kept_tracks(tidal)

    album = await mass.music.albums.get_library_item(album_id)
    assert {(pm.provider_instance, pm.item_id) for pm in album.provider_mappings} == {
        (NEW_TIDAL_INSTANCE, "album-of-baker-street")
    }
    assert not (await mass.music.albums.get_library_item(other_id)).provider_mappings
