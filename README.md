# hls-normaliser: fix Jellyfin Live TV freezing at ad breaks

A small Docker service that sits between your IPTV playlist and Jellyfin. It stops the
"Source error", freezes and stalls that happen on some channels when an ad break starts, and
shows a placeholder screen with the channel logo instead of the ads.

## The problem it fixes

Some streaming channels put ads in on the server ("server-side ad insertion"). In Australia that's
the **10** family (Google ad system) and the **Seven** family plus most of the free 24/7 "FAST"
channels (Yospace). At each ad break the stream suddenly changes:

- the clock inside the video (the timestamps) jumps or resets, and
- the ad often has a different audio or video layout from the programme.

Jellyfin's ffmpeg copies the stream without re-encoding it, and it can't cope with those jumps.
Playback stalls, buffers or errors out with "Source error". This is a known Jellyfin bug
([jellyfin-ffmpeg#57](https://github.com/jellyfin/jellyfin-ffmpeg/issues/57),
[jellyfin-ffmpeg#759](https://github.com/jellyfin/jellyfin-ffmpeg/issues/759)). A proposed fix,
[jellyfin#18389](https://github.com/jellyfin/jellyfin/pull/18389), was still unmerged at the time
of writing.

Nine, ABC and SBS aren't affected: their ads are part of the broadcast itself, so the stream
never changes.

## What the proxy does

1. **Sorts channels.** It reads your normal M3U and checks each channel once. Channels with
   server-side ads get the full repair below. Everything else (Nine, ABC, SBS, Sky Racing,
   Racing.com…) is a light pass-through: the video still comes straight from the source, exactly
   as before and just as live. (They pass through the proxy only so leftover streams can be cut
   off; see "Orphan cleanup".)
2. **Repairs the affected channels.** It reads the channel's segments, decrypts them if needed
   and rewrites them onto one continuous timeline with a fixed stream layout. Jellyfin sees a
   perfectly steady stream.
3. **Replaces the ads.** Ad segments are swapped for a placeholder of the same length: the
   channel logo and "Ad break in progress", over silence. The programme comes back at the right
   moment.
4. **Serves it back as a normal live HLS playlist.** Several viewers on one channel share a
   single upstream stream. The proxy publishes the first playable live segment as soon as it's
   ready. If a live channel sends `#EXT-X-ENDLIST`, the proxy checks the playlist once more
   before it tells players the stream has ended. Players can still fetch the final segments
   until the channel has been idle for 45 seconds.

Resources: about 30 MB of memory when idle. It only does real work while someone is watching a
proxied channel.

## What it doesn't do

- **Broadcast ads stay.** It only removes ads the streaming service inserts. Nine/ABC/SBS ads, and
  10's broadcast ads when Google has no ad to insert, are part of the programme and look identical
  to it, so you'll still see those. They play smoothly because they cause no jump.
- **Recordings** of proxied channels get the placeholder in place of ads. It doesn't cut them out.
- **Already finished streams** are limited to the last 10 segments on repaired channels. Use
  `FORCE_DIRECT` for an on-demand video if you need the whole programme.
- **It doesn't make streams more live.** Delay is the same as before (it starts 3 segments behind
  live, as Jellyfin does). Channels often open faster than before, about 2–3 s instead of 5–7 s.

## Requirements

- Docker with docker compose.
- Jellyfin with Live TV set up from an **M3U tuner**. Built and tested on Jellyfin 12.4 with the
  i.mjh.nz Australian playlists, viewed in Wholphin on an NVIDIA Shield. Other M3U sources with
  server-side ads should work, but are untested.

## Install

You don't need to download or build anything: the image is published ready to run
(`ghcr.io/nnufti/hls-normaliser:latest`, for both Intel/AMD and ARM machines).

### 1. Add the service

Copy the service from [compose.example.yaml](compose.example.yaml) into your compose file, then:

- Set `UPSTREAM_M3U` to the playlist your Jellyfin tuner uses now. Find it under
  Dashboard → Live TV → your M3U tuner.
- Pick the `ports` setting:
  - **Jellyfin installed directly on the machine:** keep `127.0.0.1:8555:8555`. Jellyfin uses
    `http://localhost:8555/playlist.m3u`.
  - **Jellyfin in Docker on the same compose network:** remove the `ports` line. Jellyfin uses
    `http://hls-normaliser:8555/playlist.m3u`.
- Optional but recommended: create a Jellyfin API key (Dashboard → API Keys) and add
  `JELLYFIN_API_KEY=<key>` to the `.env` file next to your compose file. This turns on
  orphan cleanup (see below).

Start it:

```
docker compose up -d hls-normaliser
```

Keep the proxy on a private network. It has no login, so don't expose its port to the internet.

### 2. Check it

The first start takes a minute or two while it checks every channel. Then open
`http://localhost:8555/status` (or use `curl`):

- Each channel shows `"mode": "proxy"` or `"mode": "direct"` with the reason.
- With the Sydney playlist, about 100 of 170 channels come out as proxy (all of 10/Seven and the
  FAST channels).

### 3. Point Jellyfin at the proxy

Dashboard → Live TV → edit your M3U tuner:

1. Change the URL to the proxy address from step 1 (`.../playlist.m3u`).
2. **Untick "Allow stream sharing".** This matters. With it ticked, Jellyfin plays the proxied
   channels in a way that Android TV players handle badly: constant buffering and jumping back
   and forth. With it off, Jellyfin repackages the stream with ffmpeg as normal. Several viewers
   on one channel still share one upstream stream inside the proxy.
3. Check **"Ignore DTS" is off**.
4. Save, then Dashboard → Scheduled Tasks → **Refresh Guide** → run it.

Leave the guide (XMLTV) settings alone. Channels keep their guide IDs, so the guide keeps working.

**Heads-up: favourites and scheduled recordings for Live TV channels will need re-adding.**
Jellyfin builds each channel's internal ID from the tuner URL, so changing the URL makes every
channel "new". Note your favourite channels and any series recordings before switching.

### Optional Windows tuner script

This needs a copy of the repo (Code → Download ZIP on GitHub, or `git clone`). Run this from
the repo folder in PowerShell to preview the change. No files change by default.
`-ExecutionPolicy Bypass` is needed because Windows blocks downloaded scripts by default.

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\switch-tuner.ps1 -Url http://localhost:8555/playlist.m3u
```

If you have more than one M3U tuner, add `-CurrentUrl '<existing playlist URL>'` to select
exactly one. Use `-ConfigPath '<path to livetv.xml>'` if Jellyfin uses a different config path.

Stop the Jellyfin service and any Jellyfin server or tray processes yourself, then repeat the
command with `-Apply`. The script refuses to save while Jellyfin is running. It backs up
`livetv.xml` beside the original as `livetv.xml.bak-<unique id>`, changes the selected tuner's
URL, and turns stream sharing off. Other tuners, "Ignore DTS", and scheduled tasks stay as they are.

Start Jellyfin yourself, check "Ignore DTS" and "Allow stream sharing" are both off, then run
**Refresh Guide** in the dashboard. To roll back, do the same with your original playlist as
`-Url`, adding `-AllowStreamSharing` if you had sharing on before.

## Getting updates

Every fix pushed to this repo is built and published automatically as a new `:latest` image.
To update, pull it the same way as your other containers:

```
docker compose pull hls-normaliser
docker compose up -d hls-normaliser
```

If you run Diun or Watchtower, they treat it like any other image, so you get a notification
(or an automatic update) when a fix lands. Updating restarts the proxy, so anyone watching a
live channel at that moment has to reopen it. That includes pass-through channels like ABC.
Recordings in progress are interrupted too.

To go back to an earlier build, every build is also tagged `sha-<commit>` (listed under
Packages on the repo page). Put that tag in place of `latest`.

<details>
<summary>Building it yourself instead</summary>

Clone the repo next to your compose file and swap the `image:` line for
`build: ./hls-normaliser`, then `docker compose up -d --build hls-normaliser`.
`git pull` and the same command again updates it.
</details>

## Testing it

1. Restart the Jellyfin app on the TV so it loads the new channel list.
2. Watch a FAST channel such as Air Crash Investigations for about 15 minutes, through an ad
   break. You should see the logo placeholder for the break, no spinner, and a clean return to
   the programme.
3. Watch 10 or Seven for 10 minutes. Same check.
4. Flip between a few channels and note how long they take to open.
5. Watch a direct channel such as Sky Racing or ABC to confirm nothing changed.

`http://localhost:8555/status` lists active streams and recent ad breaks, which helps match up
anything odd you saw. The container log (`docker logs hls-normaliser`) shows each stream start
and each ad break. Ad breaks are also logged to `data/adbreaks.jsonl`.

### Offline tests

From the repo folder, install the Python dependencies and run the unittest suite.

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests
```

On Windows, run the tuner script's fixture tests in PowerShell.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tests\test_switch_tuner.ps1
```

The fixture tests use temporary files and mock Jellyfin's service and process checks. They
don't change your Jellyfin config or stop or start Jellyfin.

## Settings (environment variables)

| Variable | Default | What it does |
|---|---|---|
| `UPSTREAM_M3U` | i.mjh.nz Sydney | Your source playlist |
| `SLATE` | `1` | `0` passes ads through, repaired but not hidden |
| `SLATE_TEXT` | `Ad break in progress` | Text under the logo |
| `FORCE_PROXY` | – | Comma-separated tvg-ids to always proxy |
| `FORCE_DIRECT` | – | Comma-separated tvg-ids to never proxy |
| `EXTRA_AD_PATTERN` | – | Extra regex for ad segment URLs, if a provider isn't detected |
| `PORT` | `8555` | Listen port |

The `data/` folder holds the channel classification (`classify.json`), cached logos and
placeholder clips, and the ad-break log. Delete `classify.json` to make it re-check all channels.
Note that a channel switching between proxy and direct changes its URL, and so its Jellyfin ID.

## Undo

Put the original playlist URL back in the Jellyfin tuner (you can turn stream sharing back on if
you had it on before), run Refresh Guide, and stop the container. Channel IDs change back, so
favourites need re-adding again.

## Troubleshooting

- **A channel is slow to start.** If the first playlist request times out or the source returns
  a temporary error, the proxy tries up to twice more. The player can give up before the proxy's
  two-minute startup limit.
- **A channel has finished.** Reopen the channel when the broadcast resumes. The proxy
  checks the source on request every 10 seconds. Repeated opens don't delay the next check.
  If segment numbers start over, the proxy may need a second check to confirm the restart.
- **A playlist request fails.** HTTP 502 means the source failed or returned an invalid playlist.
  HTTP 504 means an upstream request timed out. HTTP 503 during startup means there's no playable
  segment yet. Check the container log for the operation and any HTTP status from the source.
- **No channels show as proxy:** the source may not use server-side ads, or uses an ad system the
  proxy doesn't recognise. Check `/status` for the reasons, and try `FORCE_PROXY` for one channel.
- **A channel won't play through the proxy:** add its tvg-id to `FORCE_DIRECT`. It then plays
  straight from the source, as before.
- **Buffering or jumping back:** check "Allow stream sharing" is off on the tuner.
- **Don't turn on the tuner's "Ignore DTS" option.** The proxy relies on it being off.

## Orphan cleanup (2026-12-17)

If Jellyfin stops abruptly (crash, force-restart, power blip), the live TV ffmpeg processes it
started carry on by themselves, downloading streams nobody watches, indefinitely. Docker on Windows
can't see Windows processes, so the proxy deals with it from its side:

- **Every HLS channel goes through the proxy.** Channels without server-side ads are a light
  pass-through: the proxy serves the source's playlists (rewritten so every reload comes back here)
  and the video segments still come straight from the source.
- **Once a minute it asks Jellyfin's API what's in use**: playback sessions (`/Sessions`) and
  recordings in progress (`/LiveTv/Timers?IsActive=true`), matched by Jellyfin channel ID (worked out from the tuner and stream URLs, because guide data can rename channels in Jellyfin; for example "10 Drama" shows as "Drama"). If Jellyfin is playing a channel the proxy can't match, nothing is cut that round.
- **A channel still being requested that Jellyfin doesn't list for 3 checks in a row is refused.**
  The leftover ffmpeg fails to reload its playlist and exits by itself, which takes a few seconds.
  The block lifts as soon as Jellyfin shows the channel in use (checked on the spot, so a real new
  viewer gets in at once), or after 30 s without requests.
- **It fails open.** If Jellyfin can't be reached, nothing is cut.
- One known gap: right after an orphan is cut off, a new viewer starting that same channel may need
  one retry.

Settings: `JELLYFIN_URL` (e.g. `http://host.docker.internal:8096`, or `http://jellyfin:8096` on a
compose network), `JELLYFIN_API_KEY` (Dashboard → API Keys; keep it in `.env`),
`ORPHAN_CHECK_SECONDS` (60), `ORPHAN_STRIKES` (3). Without URL and key the cleanup is off, but
channels still go through the proxy. Set `FORCE_DIRECT` to give a channel its original URL instead.
