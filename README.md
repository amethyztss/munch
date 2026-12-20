# Munch

Paste a link, pick video or audio, quality and a file name, get an MP4 or MP3.
The page runs in any browser; the server runs yt-dlp + FFmpeg.

## Run it on your own PC (Windows)
1. Install Python 3.9+ (tick "Add Python to PATH"), FFmpeg (`winget install Gyan.FFmpeg`) and Node.js (`winget install OpenJS.NodeJS.LTS`; YouTube needs it), then reopen the terminal.
2. Double-click `run.bat`, then open http://127.0.0.1:5000
3. Phone on the same Wi-Fi? Uncomment `set HOST=0.0.0.0` in `run.bat` and open `http://<your-pc-ip>:5000` on the phone.

## Put it online (so any device can use it)
Any host that runs Docker works (Render, Railway, Fly.io, a VPS...).
```
docker build -t munch .
docker run -p 8000:8000 munch
```
Rebuild now and then (`pip install -U yt-dlp` runs during the build); sites change often and old yt-dlp versions break.

## Settings (environment variables)
| Variable | Default | Meaning |
|---|---|---|
| MAX_FILESIZE_MB | 500 | Biggest file the server will produce |
| MAX_DURATION_MIN | 180 | Longest video/track accepted |
| FILE_TTL_MIN | 30 | Minutes before finished files are deleted |
| MAX_WORKERS | 2 | Conversions running at the same time |
| JOBS_PER_10MIN | 10 | Conversions per visitor (IP) per 10 minutes |
| TRUST_PROXY | 0 (Docker: 1) | Set to 1 when behind a proxy so rate limits see real IPs |
| YTDLP_COOKIES_FILE | none | Optional cookies.txt for login-only posts |

## Good to know
- Blocks DRM services (Spotify, Netflix, Apple Music...) and private-network addresses.
- Login-only Instagram/Facebook posts won't work on a shared server unless you supply a cookies file (and then everyone shares that account's access, so think twice).
- Running a public download service can break some hosts' terms and may carry legal risk for you as the operator. Check your host's rules, and consider keeping it private (home network, or behind a password).

## Raspberry Pi (Pi 2 or newer; not the Pico)
```
sudo apt update && sudo apt install -y python3-venv ffmpeg nodejs unzip
unzip munch.zip && cd munch
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
MAX_WORKERS=1 MAX_FILESIZE_MB=200 gunicorn app:app -b 0.0.0.0:8000 -w 1 --threads 8 --timeout 300
```
Then open `http://raspberrypi.local:8000` from any device on your Wi-Fi.
