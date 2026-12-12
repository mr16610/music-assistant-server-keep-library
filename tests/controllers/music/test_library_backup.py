"""Tests for the nightly copy of the library database."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from music_assistant_models.media_items import Playlist, ProviderMapping

from music_assistant.controllers.music.controller import (
    LIBRARY_BACKUP_FOLDER,
    LIBRARY_BACKUP_TASK_ID,
    LIBRARY_BACKUPS_KEPT,
)
from music_assistant.helpers.datetime import local_clock_time_to_utc
from music_assistant.mass import MusicAssistant


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_audio_analysis: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a real library database."""
    return music_mass_with_audio_analysis


async def test_the_backup_is_a_readable_copy_of_the_running_library(mass: MusicAssistant) -> None:
    """The copy is made while the server holds its database, and holds the library."""
    playlist = await mass.music.playlists.add_item_to_library(
        Playlist(
            item_id="kept",
            provider="builtin",
            name="Kept playlist",
            provider_mappings={
                ProviderMapping(
                    item_id="kept",
                    provider_instance="builtin",
                    provider_domain="builtin",
                    in_library=True,
                )
            },
        )
    )

    target = Path(await mass.music._backup_library_database())

    assert target.parent == Path(mass.storage_path, LIBRARY_BACKUP_FOLDER)
    assert target.name.startswith("library-")
    assert target.suffix == ".db"
    assert not Path(f"{target}.part").exists()
    copy = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    try:
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        names = {row[0] for row in copy.execute("SELECT name FROM playlists")}
    finally:
        copy.close()
    assert playlist.name in names
    # the server keeps working on its own database afterwards
    assert await mass.music.playlists.library_count() >= 1


async def test_only_the_newest_backups_are_kept(mass: MusicAssistant) -> None:
    """Older copies beyond the kept number are removed; other files stay."""
    folder = Path(mass.storage_path, LIBRARY_BACKUP_FOLDER)
    folder.mkdir(parents=True, exist_ok=True)
    old = [folder / f"library-2020010{day}-000000.db" for day in range(1, 10)]
    old += [folder / f"library-202001{day}-000000.db" for day in range(10, 20)]
    for path in old:
        path.write_bytes(b"")
    other = folder / "notes.txt"
    other.write_text("not a backup")

    target = Path(await mass.music._backup_library_database())

    remaining = sorted(path.name for path in folder.glob("library-*.db"))
    assert len(remaining) == LIBRARY_BACKUPS_KEPT
    assert remaining[-1] == target.name
    assert remaining[0] == sorted(path.name for path in old)[-(LIBRARY_BACKUPS_KEPT - 1)]
    assert other.exists()


async def test_the_backup_runs_every_night_before_the_cleanup(mass: MusicAssistant) -> None:
    """The task is scheduled daily at 04:30 local time, before the 05:00 database cleanup."""
    task = mass.music._register_library_backup_task()

    assert mass.tasks.get_task(LIBRARY_BACKUP_TASK_ID) is task or (
        mass.tasks.get_task(LIBRARY_BACKUP_TASK_ID).schedule == task.schedule
    )
    assert task.schedule is not None
    hour, minute = local_clock_time_to_utc(4, 30)
    assert (task.schedule.hour, task.schedule.minute) == (hour, minute)
