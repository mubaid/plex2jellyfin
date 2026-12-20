# plex2jellyfin

Migrate your Plex setup to Jellyfin over the HTTP APIs of both servers:

- **Libraries** - recreates every Plex library in Jellyfin with the same name,
  folder paths and library type, or adds missing paths to libraries that
  already exist.
- **Watched state** - copies watched flags, play counts and last-played dates
  from a Plex account to a Jellyfin user.
- **Resume positions** - copies partially watched items so they appear in
  Jellyfin's *Continue Watching* at the same minute/second as in Plex.
- **Scan schedule** - sets Jellyfin's library scan interval to Plex's own
  (`ScheduledLibraryUpdateInterval`), or to a value you choose.

One Python file, standard library only. No database surgery, no downtime.

```console
$ python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ
Jellyfin 10.11.0 at http://localhost:8096 | Plex at http://localhost:32400
== Libraries
  + create 'Movies' (movies) with 2 path(s): /media/movies, /media/movies2
  + create 'TV Shows' (tvshows) with 1 path(s): /media/tv
  = 'Music' already exists with all paths
  -> 2 created, 0 path(s) added, 1 unchanged
  + set scan interval to 2h (Plex, was 12h)
== Watch state
  Jellyfin user: admin
  Jellyfin media items with a path: 4210
  watched: The Matrix  [The.Matrix.1999.mkv]
  resume 43m12s: Dune
  -> Plex items seen: 3800, matched files: 355, watched set: 312, resume set: 43, already in sync: 0, unmatched: 0
```

## Requirements

- Python 3.8+, nothing else.
- Both servers reachable from where you run the script.
- The media must be visible to both servers under the same file paths. If
  they see it under different roots (common with Docker), use `--path-map`.

## Getting tokens

- **Plex token**: <https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/>
- **Jellyfin API key**: Dashboard → API Keys → **+**

## Usage

```console
# Preview everything, change nothing
python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ --dry-run

# Full migration
python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ

# Containers: Plex sees /media, Jellyfin sees /data
python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ --path-map /media=/data

# Only watch state, and count anything >= 90% watched as watched
python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ \
    --skip-libraries --watched-threshold 90

# Different Jellyfin user
python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ --jellyfin-user alice

# Force a 6 hour scan interval instead of inheriting Plex's
python3 plex2jellyfin.py --plex-token ABC --jellyfin-api-key XYZ --scan-interval 6h
```

Tokens can also come from `$PLEX_TOKEN` and `$JELLYFIN_API_KEY`.

### Options

| Option | Meaning |
| --- | --- |
| `--plex-url` | Plex URL (default `http://localhost:32400`) |
| `--plex-token` | Plex token, migrates the account it belongs to |
| `--jellyfin-url` | Jellyfin URL (default `http://localhost:8096`) |
| `--jellyfin-api-key` | Jellyfin API key |
| `--jellyfin-user` | Jellyfin user that receives the watch state (default `admin`) |
| `--skip-libraries` | Do not touch Jellyfin libraries |
| `--skip-watch-state` | Do not copy watch state |
| `--scan-interval DURATION` | Scan interval to set (`30m`, `2h`, `1d`...). Default: inherit Plex's |
| `--no-scan-interval` | Leave Jellyfin's scan interval alone |
| `--watched-threshold PCT` | Treat items at `PCT`% or more as watched |
| `--match-basename` | Fall back to file-name matching when paths differ |
| `--path-map FROM=TO` | Translate paths, repeatable |
| `--no-refresh` | Do not trigger a library scan after changes |
| `--dry-run` | Print actions without changing anything |
| `--insecure` | Skip TLS certificate verification |
| `--timeout SECONDS` | HTTP timeout (default 60) |

## How matching works

Media is matched **by file path** between the two servers, normalised with
`--path-map` first. If a file cannot be matched it is reported, never guessed
(unless you pass `--match-basename`).

The watch state is copied **one way, Plex → Jellyfin**, and only adds
information: it never unplays or clears something you already did in Jellyfin.
Running it again is safe - only items that differ are updated.

Multi-part Plex items are supported: the watched flag goes to every part, and
the resume position goes to the part that contains the offset.

## Limitations

- Migrates the Plex account that owns `--plex-token` (the owner, or a shared
  user if you give their token). Plex *managed users* are not supported.
- Plex must be able to see its own media (it reads file paths from the API).
- Library type changes are not possible in Jellyfin; if a library with the same
  name exists with a different type, only missing paths are added.
- Ratings, playlists, collections and metadata are out of scope.

## Related projects

There are existing tools that cover parts of this:

- [qdm12/plex-to-jellyfin](https://github.com/qdm12/plex-to-jellyfin) - watch
  states (watched/unwatched/partial), CLI + web UI, Go.
- [wilmardo/migrate-plex-to-jellyfin](https://github.com/wilmardo/migrate-plex-to-jellyfin) -
  watched status by file name, Python.
- [Chalanxe/plex-to-jellyfin-library-automapper](https://github.com/Chalanxe/plex-to-jellyfin-library-automapper) -
  library/path mapping only.
- [Artiume/Plex2Jellyfin](https://github.com/Artiume/Plex2Jellyfin) - users,
  ratings and playlists (partially unmaintained).

`plex2jellyfin` combines libraries + watched + resume in one dependency-free
script, at the price of being less feature-rich than the dedicated tools.

## License

MIT
