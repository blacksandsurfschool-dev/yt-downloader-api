# yt-downloader

Gives ReelMatrix the audio of the YouTube song it picked for a reel. Runs on Railway as the
`yt-downloader-api` service in the `pap-reels` project. ReelMatrix calls
`GET /download_audio?url=<YouTube link>&key=<API_KEY>` (see `reelmatrix/src/pipeline/licensed-music.js`).

Built on yt-dlp, signed in to YouTube with a **spare Google account**. Since about
21 Dec 2026, YouTube refuses most downloads from server addresses ("Sign in to confirm
you're not a bot"). A signed-in session gets through. This replaced the old pytubefix
service, whose code was stored in a Railway variable.

## Railway service settings

Set on the service itself, because Railway no longer reads `railway.json`:

| Setting | Value |
| --- | --- |
| Builder | the `Dockerfile` (Python 3.12 + Node 22) |
| Health check | `/health`, timeout 180 s |
| Restart | on failure, up to 10 times |
| Region | `us-west2`, 1 replica (the sign-in was tested from there) |
| Domain | public `*.up.railway.app`; ReelMatrix's `LICENSED_MUSIC_URL` points at it |

Deploy from this folder with `railway up -s yt-downloader-api`. Once this repo is on GitHub,
connect the service to it so that pushes to `main` deploy.

## Variables (set in Railway, never committed)

| Name | What |
| --- | --- |
| `API_KEY` | The key ReelMatrix sends. It must match ReelMatrix's `LICENSED_MUSIC_KEY`. |
| `YT_COOKIES` | The spare account's `cookies.txt`, pasted as text (or base64). |
| `CHECK_VIDEO_ID` | Optional: the video `/health?check=1` asks about. |

## Is it working?

Open `https://<service domain>/health?check=1`:

- `"youtube": "ok"` means signed in and working.
- `"youtube": "blocked"` means the sign-in has expired or YouTube refused it. Redo the cookies (below).
- `"signed_in_cookies": false` means the cookies were exported while signed out.

ReelMatrix's logs show `licensed music failed … YouTube sign-in expired` when the sign-in
lapses. Reels keep going out with the backup music in the meantime.

## Exporting the cookies (redo this when the sign-in expires)

Use the spare account only, never the business account: YouTube can ban an account used like this.

1. Install the Chrome extension **Get cookies.txt LOCALLY**. In its settings, allow it in incognito.
2. Open a **private (incognito) window** and sign in to YouTube with the spare account.
3. In that same tab, go to `https://www.youtube.com/robots.txt`, click the extension and export (Netscape format).
4. **Close the private window without signing out.** Signing out, or using the account in
   normal Chrome afterwards, makes YouTube cancel these cookies.
5. In Railway, open `yt-downloader-api` → Variables, and paste the whole file into `YT_COOKIES`.
   Railway redeploys the service.
6. Check `/health?check=1` shows `"youtube": "ok"`. Then delete the cookies file from your computer.

## When yt-dlp itself breaks

YouTube changes its player every few weeks. If downloads fail with "signature" or
"n challenge" errors while the sign-in is fine, bump `yt-dlp` in `requirements.txt` to the
newest release and push.

## Develop

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest -v          # no network
API_KEY=dev .venv/bin/gunicorn main:app --bind 127.0.0.1:8099 --workers 1 --threads 4
```

## History

- **2026-12-27:** replaced the pytubefix service, which YouTube had blocked from Railway
  since about 2026-12-21. Tested from Railway: with no sign-in, every yt-dlp client was refused
  (403, empty file, or no audio formats). Signed in, 10 out of 10 recently failed songs
  downloaded in about 9 s each. The old service was deleted, along with its code (it was
  stored in a Railway variable and never kept anywhere else). ReelMatrix's
  `LICENSED_MUSIC_URL` and `LICENSED_MUSIC_KEY` were pointed at this service, with a new key.

