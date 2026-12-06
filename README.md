# YouTube Cast for Home Assistant

Ad-free YouTube on your Google Cast TV, with a video browser built into the
Home Assistant sidebar. Works the way Music Assistant does: the server fetches
the stream itself and casts it to the TV's built-in Cast player, so YouTube's
player (and its ads) is never involved.

- **Video browser**: Home (your recommendations), Subscriptions, Watch later,
  Liked, Search, channel pages, "More like this". Paste a link into search to play it.
- **Built-in Google Cast**: finds TVs on your network; pick one in Settings and change it any time.
- **Queue + autoplay**: Play now / Play next / Add to queue, YouTube's own
  "up next" pick with a cancellable countdown.
- **SponsorBlock**: skips in-video sponsor segments (choose categories).
- **Two accounts**: your main account only *reads* feeds; an optional spare
  account is used for playback when YouTube insists on a sign-in.
- **Quality**: 720p / 1080p (H.264), 1440p / 4K (VP9, experimental).
- **Home Assistant entities** (optional): `media_player.youtube_cast` and
  `switch.youtube_cast_autoplay` for automations and voice.

## Repository layout

```
repository.yaml              Home Assistant add-on repository
youtube_cast/                the add-on (server + web UI)
custom_components/youtube_cast/   optional HA integration (install via HACS)
```

## Install

1. Push this folder to a GitHub repository (already done for HA-YouTube). If you fork it, replace the repo URL
   in `repository.yaml`, `youtube_cast/config.yaml` and
   `custom_components/youtube_cast/manifest.json`.
2. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ → Repositories**,
   add your repo URL.
3. Install **YouTube Cast**, turn on **Start on boot** and **Show in sidebar**,
   and start it. The first build takes a few minutes (it downloads the base image and installs Python and ffmpeg).
4. Open **YouTube** in the sidebar. Settings opens on first run:
   - **TV**: pick your TV.
   - **Main account → Sign in**: follow the steps (see below).
   - **Playback account → Sign in** (optional, recommended): use a spare Google account.

### Optional: Home Assistant entities

Add this repo to HACS as a custom repository (type *Integration*), install
**YouTube Cast**, restart HA, then **Settings → Devices & services → Add
integration → YouTube Cast** and keep the default address
(`http://127.0.0.1:8765`).

```yaml
# Play a video from an automation or script
action: media_player.play_media
target:
  entity_id: media_player.youtube_cast
data:
  media_content_type: video
  media_content_id: https://www.youtube.com/watch?v=VIDEO_ID
  enqueue: add      # optional: add | next | play
```

## About "Sign in"

Google doesn't let third-party apps sign in to the YouTube home feed (its
official API dropped recommendations years ago). So signing in imports the
cookies of a browser session:

1. Install **Get cookies.txt LOCALLY** in Brave and allow it in private windows.
2. Open a **private window** and sign in to youtube.com with the account.
3. Export cookies with the extension, then **close the private window without signing out**.
4. Paste or upload the file in Settings. The add-on checks it with YouTube
   and shows the account name.

Change or remove either account in Settings at any time. Cookies are stored
only in the add-on's private `/data` folder.

**Account safety.** The main account is only used for a few page-sized
requests when you open a feed. That's low risk, but it isn't zero. It's never
used for stream downloads, which is the activity YouTube flags. Videos play
with no account unless YouTube refuses, and then the playback account is
used. Set "Playback account" to *Never* to turn that off.

## How playback works

```
TV (Default Media Receiver) ──GET /stream/<token>.mp4──▶ add-on
    add-on: ffmpeg joins video + audio (no re-encode) ◀── /raw proxy (10 MB range chunks)
                                                       ◀── YouTube (streams found by yt-dlp + PO tokens)
```

- Seeking restarts the stream at the new time (about a 1–2 s rebuffer).
  Seeking with the TV remote may not work. Use the app or HA instead.
- If a stream drops mid-video, it resumes where it stopped automatically.
- yt-dlp updates itself to the latest nightly each time the add-on starts
  (option `update_ytdlp_on_start`), because YouTube changes often.

## Troubleshooting

- **"The TV refused the stream"**: try 1080p. VP9 (1440p/4K) depends on the TV's Cast player.
- **TV can't reach the stream**: set **Settings → Advanced → Stream address
  override** to Home Assistant's LAN IP.
- **Port 8765 already in use**: another add-on uses it. Change `ingress_port`
  in `config.yaml` and set `PORT` in `run.sh` to match.
- **Feeds stop loading**: the main account's cookies expired. Sign in again.
- **Playback errors after a YouTube change**: restart the add-on to pull the latest yt-dlp.
- Logs: **Settings → Add-ons → YouTube Cast → Log**.
