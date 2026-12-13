# Music Assistant: Keep-Library fork

> **An unofficial fork** of the [Music Assistant server](https://github.com/music-assistant/server), based on **2.11.0rc3**. It is not affiliated with or supported by the Music Assistant project, so please don't report problems with this fork in their issue tracker: use this repo's Issues instead. The fork's screens are in the companion repo [music-assistant-frontend-keep-library](https://github.com/mr16610/music-assistant-frontend-keep-library), based on web interface 2.17.392.

> **No credit needed.** Anyone, including the Music Assistant project, is welcome to take any part of this fork (code, ideas, texts, screenshots) and use it however they like, without mentioning this fork or its author. The code stays under the Apache 2.0 licence, like Music Assistant itself.

**Your music library belongs to you, not to your streaming subscription.**

Music Assistant brings Spotify, Tidal, Apple Music and your own music files together in one library. That works well until something changes: a subscription ends, you switch from Spotify to Tidal, or you reconnect an account to fix a login problem. In stock Music Assistant the library then quietly shrinks, and saved albums, liked songs and playlists that only came from that service disappear.

The goal of this fork is a central library in Music Assistant that doesn't depend on any music source or account. Streaming services play the music, and they can keep syncing with the library as they do now, both ways where Music Assistant supports it, but they don't control it. So you can move to another service or subscription without losing access to your library. When a source goes away, you decide what stays, and a kept album can be linked to any other service that has it. When the source comes back, with any account, your music links up with it again by itself. The fork never downloads audio, and it never changes anything in your streaming accounts unless you ask it to.

## At a glance

| When this happens… | Stock Music Assistant | This fork |
| --- | --- | --- |
| You remove a streaming service | Every album, song, artist and playlist that only came from it is deleted | You choose: **Keep library** (everything stays, greyed out while nothing can play it) or a clean removal |
| …and it had playlists you saved | They are deleted with the service | They become your own Music Assistant playlists |
| The service comes back, with any account | Only what that account still saves comes back, as new entries | Your kept music links up again by itself, and a summary shows the result |
| An album can't play anywhere | *Refresh* can overwrite it with a wrong album | **Find on your music services**: you confirm, reject or undo a match |
| You turn off a sync option | What it already imported stays | You choose to keep it or remove it |
| Two services have the same album in the same quality | The tie goes to the service whose internal name comes first alphabetically, so Spotify beats Tidal | Your **preferred music service** plays it |
| Your library database | No regular copy | A copy every night, the last 14 kept |

## What the fork does, in practice

### 1. Remove a service without losing your library

**Stock:** removing a music service deletes every album, song and playlist that only came from that service, including albums you saved years ago.

**Fork:** when you remove a service, you choose what happens:

- **Keep library**: every album, song and artist you saved or liked stays in your library, as the same entry. Anything that nothing can play right now shows greyed out, with its cover, track list and artists intact.
- **Remove associated library**: a clean removal (see [part 5](#5-a-clean-removal-when-you-do-want-one)).

![The dialog for removing Tidal, with Keep library and Remove associated library](docs/keep-library/remove-service-choice.png)

*Example:* your Tidal subscription ends and you remove Tidal with **Keep library**. *Laughing Stock* by Talk Talk, which you only had on Tidal, stays in your albums: greyed out, but complete. Nothing is deleted, and nothing changes in your Tidal account.

### 2. Your playlists survive

**Stock:** playlists disappear together with the service.

**Fork:** with **Keep library**, every playlist you saved from that service becomes your own Music Assistant playlist: same songs, same order, repeated songs included, and you can edit it like any other playlist. Spotify's *Liked Songs* and Tidal's *Favorite Tracks* aren't copied, because the liked songs themselves are already kept.

### 3. When a service comes back, your music comes back with it

**Stock:** a returning account only brings back what that account still has saved, and as new entries. Sign in with a new or a family account and nothing comes back at all.

**Fork:** the fork remembers which album, song and artist each kept item was on that service. When **any** account of that service connects, it links them up again in the background: the same entries, the same play history, the same playlists. Your kept playlist copy stays the only one, so there are no duplicates.

When it's done, a summary appears in *Settings → System → Background tasks*. Anything that can't be found stays in your library, and you can match it yourself ([part 4](#4-find-a-playable-edition-safely)).

![The finished task in Background tasks](docs/keep-library/relink-task.png)

![The task's report: 16 albums and 25 tracks linked again, none left over](docs/keep-library/relink-report.png)

*Example:* after Tidal was added back on the test server, 16 albums and 25 tracks were linked again, with nothing left over.

### 4. Find a playable edition, safely

**Stock:** *Refresh* on an album that can't play searches for its title and may overwrite the album with the first search result, without a warning and with no way back. In testing, a Talk Talk album turned into a Hall & Oates album.

**Fork:** the menu of an album that nothing can play has **Find on your music services**. It shows suggestions from every connected service, checked against the album's artist, edition and track list. Obvious mismatches, such as another artist, are left out. Then you decide:

- **Confirm match** adds that release as a way to play the album. The album keeps its own name, artists and place in your library.
- **Reject** remembers that the suggestion is wrong, so it's never offered again.
- **Undo match** takes back exactly what a match added, nothing more.

Confirming a match never merges two albums.

![The album menu with Find on your music services and Undo match, next to the greyed-out Laughing Stock](docs/keep-library/find-on-music-services.png)

![Review album matches: a Spotify release of Money For Nothing with Confirm match and Reject](docs/keep-library/review-album-matches.png)

![The confirmation: Album linked](docs/keep-library/album-linked.png)

### 5. A clean removal, when you do want one

**Stock:** removing a service always deletes its music. There's no choice to make.

**Fork:** **Remove associated library** asks for a second, clearly worded confirmation first, so a library can't be wiped by accident, and a quick double click can't skip it. It removes only music that no other service provides: albums that still play from somewhere else stay.

While the removal runs, the window shows what it's doing, so a slow service doesn't look stuck. If something goes wrong, it stays open and tells you, so you can try again or cancel.

![The second confirmation: Remove Tidal and its library](docs/keep-library/remove-confirmation.png)

![The removal in progress: Removing Spotify…](docs/keep-library/removal-progress.png)

### 6. Turned off a sync option? Clean up what it added

**Stock:** turning off *Sync library artists* (or albums, tracks, playlists) for a service only stops future syncs. Everything it already imported stays, so you can be left with hundreds of artists you never wanted in your library.

**Fork:** when you save the setting, Music Assistant asks what to do with what that sync added. The setup wizard asks the same question.

- **Keep in library**: nothing changes, as in stock.
- **Remove from library**: what that service added is removed. Music another service also provides stays, and nothing changes in your streaming account. Turn the sync back on and everything comes back at the next sync.

![The question after turning off Apple Music's syncs: Remove from library or Keep in library](docs/keep-library/sync-off-cleanup.png)

*Example:* Apple Music imports every artist you follow on your phone. Turn off its artist sync, choose **Remove from library**, and only the Apple-only artists leave your artists list.

### 7. Choose which service plays

**Stock:** when Spotify and Tidal have the same album in the same quality, Spotify wins, simply because its name comes first in the alphabet. If you pay for Tidal to hear it, *Best quality* doesn't help.

**Fork:** in *Settings → Library → Source selection → Preferred music service*, pick a service, and its copy plays whenever it has the music:

- A whole album only plays from it when it has every track, so an album never plays half from one service and half from another.
- Your other rules still come first: playing from where you started, local files, your own accounts and the quality upgrade setting.
- It remembers the service, not the account, so it keeps working after you switch accounts.

![The Preferred music service setting, with Apple Music, Spotify and Tidal to choose from](docs/keep-library/preferred-music-service.png)

### 8. A safety copy every night

With the fork, your library holds music that no service remembers anymore. So it copies the library database every night at 04:30 and keeps the last 14 copies, in the `library_backups` folder of Music Assistant's data folder. You can also start one any time: *Library backup* in *Settings → System → Background tasks*. If the disk is too full for a copy, the task stops with a clear message instead of filling the disk.

## Good to know

- What's kept is kept for the whole server, not per user.
- A kept album can only play again when a service offers it. Until then it stays greyed out, and you can match it yourself.
- When a service returns, the fork only looks up the items you kept. It doesn't scan the service's catalogue, and it never downloads audio.
- Once your library depends on the fork, stay on it. Stock's nightly cleanup deletes music that no service can play, so going back to stock would remove your greyed-out albums.

## Trying it

The fork is tested with more than 200 automated tests and with real Spotify, Tidal and Apple Music accounts on a test server.

There's no ready-made image or Home Assistant app. Run the server from source (see [Running from source](#running-from-source-development) below). Then build the web interface in its repo with `pnpm install && pnpm build`, and install it with `pip install .` into the server's virtual environment, in place of the stock `music-assistant-frontend` package. As with any build that isn't official, the streaming service credentials bundled with official builds aren't included (see [Supported installation methods](#supported-installation-methods)).

**Before you switch,** back up your library database: the fork upgrades it (schema 76 to 77).

---

*Below is Music Assistant's own README, unchanged.*

Music Assistant
==================================

**Music Assistant Server**

Music Assistant is a free, opensource Media library manager that connects to your streaming services and a wide range of connected speakers. The server is the beating heart, the core of Music Assistant and must run on an always-on device like a Raspberry Pi, a NAS or an Intel NUC or alike.

**Documentation and support**

Documentation https://music-assistant.io

Beta Documentation https://beta.music-assistant.io

For issues, please go to [the issue tracker](https://github.com/music-assistant/support/issues).

For feature requests, please see [feature requests](https://github.com/music-assistant/support/discussions/categories/feature-requests-and-ideas).

____________


## Running the server

Music Assistant can be operated as a complete standalone product but it is actually tailored to use side by side with Home Assistant, it is meant with automation in mind, hence our recommended installation method is to run the server as a Home Assistant app.


### Supported installation methods

The only officially supported ways to run the Music Assistant server are:

- **Home Assistant app** (recommended) — see https://music-assistant.io/installation/
- **Docker container** — `ghcr.io/music-assistant/server`

Both bundle every system dependency the server needs. Although Music Assistant's main code is Python, it depends on external/OS components — a recent **ffmpeg (8.0+)** with a specific codec set, native libraries (e.g. jemalloc and CIFS/NFS client libraries) and a few bundled binaries — which a plain PyPI/`pip` install can't provide. The server is therefore **not published to PyPI**; run it via the app or container above.

Third-party packages (e.g. Linux distributions) are not supported, and issues reported from them may be closed. The bundled credentials for the services Music Assistant integrates with are only licensed for our official builds (see [NOTICE](NOTICE)), so such builds must supply their own (see `music_assistant/helpers/app_vars.py`).

[repository-badge]: https://img.shields.io/badge/Add%20repository%20to%20my-Home%20Assistant-41BDF5?logo=home-assistant&style=for-the-badge
[repository-url]: https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fmusic-assistant%2Fhome-assistant-addon

### Running from source (development)

For local development you provide the system dependencies yourself — **Python 3.14+** and **ffmpeg 8.0+** are required.

- `scripts/setup.sh` — create the virtualenv and install dependencies and pre-commit hooks
- `python -m music_assistant --log-level debug` — run the server locally (listens on http://localhost:8095)
- `pytest` runs the tests; `pre-commit run --all-files` runs the linters

---

[![A project from the Open Home Foundation](https://www.openhomefoundation.org/badges/ohf-project.png)](https://www.openhomefoundation.org/)
