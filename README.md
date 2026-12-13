# Music Assistant: Keep-Library fork

> **An unofficial fork** of the [Music Assistant server](https://github.com/music-assistant/server), based on **2.11.0rc3**. It is not affiliated with or supported by the Music Assistant project, so please don't report problems with this fork in their issue tracker: use this repo's Issues instead. The fork's screens are in the companion repo [music-assistant-frontend-keep-library](https://github.com/mr16610/music-assistant-frontend-keep-library), based on web interface 2.17.392.

**Your music library belongs to you, not to your streaming subscription.** In stock Music Assistant, removing or reconnecting a streaming service removes the albums, songs and playlists that only came from it. This fork lets your library keep them:

- **Keep library when you remove a service.** Saved albums, liked songs and artists stay, greyed out while nothing can play them. Saved playlists become your own Music Assistant playlists.
- **Your music links up again when the service returns**, with any account of that service, and a summary shows what was linked.
- **Safe album matching.** A greyed-out album can be matched to a release on any connected service, checked against its artist, edition and track list. You confirm, reject or undo each match, and albums are never merged behind your back.
- **A clean removal when you want one**, behind a second confirmation, removing only music that no other service provides.
- **Clean up after turning off a sync option**: remove what that sync imported, or keep it.
- **A preferred music service** that plays whenever it has the music.
- **A copy of the library database every night**, keeping the last 14.

The fork never downloads audio, and it never changes your streaming accounts unless you ask it to. It's tested with more than 200 automated tests and with real Spotify, Tidal and Apple Music accounts.

**Trying it.** There's no ready-made image or Home Assistant app. Run the server from source (see [Running from source](#running-from-source-development) below). Then build the web interface in its repo with `pnpm install && pnpm build`, and install it with `pip install .` into the server's virtual environment, in place of the stock `music-assistant-frontend` package. As with any build that isn't official, the streaming service credentials bundled with official builds aren't included (see [Supported installation methods](#supported-installation-methods)).

**Before you switch,** back up your library database: the fork upgrades it (schema 76 to 77). Once your library depends on the fork, stay on it. Stock's nightly cleanup deletes music that no service can play, so going back would remove your greyed-out albums.

---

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
