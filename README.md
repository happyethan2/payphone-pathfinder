# Payphone Pathfinder

Payphone Pathfinder plans routes for [Payphone Tag](https://payphonetag.com) anywhere in Australia, on foot, by bicycle or by car. You select phones on the map. The app calculates the fastest order to visit them, then guides you from stop to stop. You host it yourself with Docker.

## Requirements

- Docker with Docker Compose
- About 16 GB of free disk space
- On Windows: Git Bash or WSL

## Install

```bash
git clone https://github.com/happyethan2/payphone-pathfinder.git
cd payphone-pathfinder
cp .env.example .env   # then set CARTO_API_KEY (free key: https://carto.com/basemaps/apikey)

mkdir -p osrm-data/{foot,bicycle,car}
curl -L -o osrm-data/foot/australia-latest.osm.pbf \
  https://download.geofabrik.de/australia-oceania/australia-latest.osm.pbf
cp osrm-data/foot/australia-latest.osm.pbf osrm-data/bicycle/
cp osrm-data/foot/australia-latest.osm.pbf osrm-data/car/

./deploy.sh --reprocess-osrm   # builds the routing data (1–3 hours), then starts the app
```

On Windows Git Bash, run the last command as `MSYS_NO_PATHCONV=1 ./deploy.sh --reprocess-osrm`.

Open **http://localhost:8000**. Do not delete the `.osm.pbf` files. `deploy.sh` needs them to rebuild the routing data.

## Use

1. Enter your in-game name with the top-right button. Without a name, the app cannot show which phones you or your cellmates hold.
2. Set a start point. The end point is optional. Without an end point, the route finishes at the last phone.
3. Select phones. Tap a phone, or use **Lasso** to draw around a group. Once the plan has a start and an end (or a stop), the road between them shows on the map, and **Path** in the tool bar selects every phone within 500 m, 1 km or 2 km of it. The eye button next to **Add Stop** hides or shows the road.
4. Tap **Find Optimal Route**.
5. Follow the route. **Open in Google Maps** opens the current leg. When you tag the current phone, the app marks the stop as done and moves to the next stop, usually within 10 seconds. **Skip** moves to the next stop without tagging. If a skipped phone turns out to be tagged, its stop is marked as done. If the current phone has photos on the Payphone Tag wiki, the camera button on the card shows them.

**Stops** make the route pass through places you choose, in order, for example a town on the way. **Add Stop** adds one (up to 8). Drag the ≡ handle to reorder the start, the stops and the end. Stops also split the route into sections, and each phone joins the section it is closest to. A route without stops can have up to 198 phones. With stops it can have up to 500, with at most 198 in each section. If a section has too many, the error names it: add a stop inside it or deselect some phones.

**Saved plans:** the profile button keeps up to 20 named plans on this device. Opening one replaces the current plan (Undo brings it back). You can't open a plan while you are following a route.

**Wiki photos:** tap a phone that has photos and a **Photos** button appears above the tools. Photos come from the [Payphone Tag wiki](https://wiki.payphonetag.com) and its contributors. Each photo links to the phone's wiki page. Photos need a connection: they are not saved with the offline map.

**Orienteering** mode chooses the phones for you. It finds the most phones you can tag between the start and the end before the **Arrive By** time. It needs your in-game name and an end point.

The gear button opens **Settings**: highlight filters, map style, and navigation options. The **ⓘ** button in Settings opens **About**: the map legend, the version and the credits.

---

## Details

### Updating

```bash
./deploy.sh
```

This command pulls the latest code and images, rebuilds the backend, and runs a health check. It stops if tracked files have local changes.

`main` changes only when a release is published, so `./deploy.sh` gives you the latest release. Unreleased work is on the `development` branch. Send pull requests to `development`.

The About page (the info button in Settings) and `/api/health` show the version the server runs: `v2.1.0` for a release, or `v2.1.0-3-gdb9a587` for 3 commits after it. `deploy.sh` sets the version from git. An image built another way shows `unknown`. The About page also shows the latest release. The server checks GitHub for it at most every 6 hours.

If the OSRM image has changed, the command asks to rebuild the routing data. Answer yes. If you answer no, OSRM crash-loops on startup. To rebuild the routing data at any time, run `./deploy.sh --reprocess-osrm`.

### CARTO basemap key

Since August 2026, CARTO requires an API key for its basemaps. Without a key, the map works, but every tile shows "API KEY REQUIRED". The key is free, needs no account, and allows 5 million tiles per month.

- Each instance needs its own key. The quota is per key.
- The key is visible in tile URLs, so it is not secret. Keep it in `.env`, which git ignores. Do not put it in `.env.example`.
- Keep the CARTO and OpenStreetMap attribution on the map. The free tier requires it.

### GPS on phones

Browsers allow GPS only over HTTPS. Use one of these two methods. The phone steps are for iOS.

**Tailscale:** run `tailscale serve --bg 8000`, then open your Tailscale HTTPS URL.

**Self-signed certificate (access by IP address):** create a certificate in `backend/certs/`. When a certificate is there, the backend serves HTTPS.

```bash
mkdir -p backend/certs
docker run --rm -v "$(pwd)/backend/certs:/certs" alpine/openssl \
  req -x509 -newkey rsa:2048 -days 365 -nodes \
  -keyout /certs/key.pem -out /certs/cert.pem \
  -subj '/CN=payphone-pathfinder' \
  -addext "subjectAltName=IP:YOUR_LOCAL_IP,IP:YOUR_TAILSCALE_IP,IP:127.0.0.1" \
  -addext "extendedKeyUsage=serverAuth"
docker compose restart backend
```

Then, on the iPhone:

1. Open `https://YOUR_IP:8000/cert.pem` in Safari and install the profile.
2. Go to **Settings → General → About → Certificate Trust Settings** and turn the certificate on. Step 2 is required. Installing the profile alone is not enough.

### Public access (Cloudflare Tunnel)

To put an instance on the internet without opening router ports, run a Cloudflare Tunnel. It connects out to Cloudflare, gives the site a real HTTPS certificate, and exposes only the hostname you route.

1. In the Cloudflare dashboard, open **Zero Trust → Networks → Tunnels** and create a Cloudflared tunnel. Copy its token.
2. Add a public hostname to the tunnel. Point it at `https://backend:8000` and turn on **No TLS Verify**, because the backend's own certificate is self-signed.
3. In `.env`, set `COMPOSE_PROFILES=tunnel` and `CLOUDFLARE_TUNNEL_TOKEN=<token>`, then run `./deploy.sh`.

Route-finding runs on your server's CPU. A Cloudflare rate-limiting rule on `/api/route` and `/api/orienteer` stops anyone from hammering it. The road preview (`/api/path`) and wiki photos (`/api/phone-photos`) are protected by the server itself: the preview is cached and runs at most 4 at a time, and photos make at most 30 uncached requests to the game every 10 seconds. Keep them out of the Cloudflare rule, because editing a plan calls the preview often and would use up the quota for Find Route.

### Indoor phones

`backend/data/hints.json` lists phones that are probably indoors or probably never open to the public. It can also list other phones that need a warning, for example a phone in a remote community. The app uses it in three places:

- The **Indoor** filter adds a dashed ring to the phones that are probably indoors or never public.
- A route stop for one of these phones always has a dashed ring.
- During navigation, the current stop shows up to three lines:
  1. "Probably Indoors", "Possibly Not Public" or "Probably Locked", with a confidence level (High or Medium). The line is red and says "Probably Locked" outside the phone's hours or on a day it is probably closed.
  2. The type of place and a warning, for example "University · May be closed weekends".
  3. The hours: listed opening hours from OpenStreetMap when they are known, otherwise the hours when players usually tag the phone, for example "Est. 08:00–21:00 from 42 captures". The estimate is a rough guide only.

  A stop that isn't in the file shows "Probably Outdoors" in green, with no confidence level: the file only lists phones that are probably indoors or not public.

The file is a fixed snapshot. This repository does not include the tool that made it. To change the list, edit the file, then run `./deploy.sh`. The file is built into the backend image, so a restart alone does not load a new file. Format:

```json
{"phones": {"<phone id>": {"kind": "indoor", "conf": "high", "place": "University", "warn": "May be closed weekends",
                           "days": [0, 1, 2, 3, 4], "listed": null, "open": [8, 21], "n": 42}}}
```

- `kind`: `indoor` (probably indoors), `never` (probably never public), or `null` for a phone that is only listed for its warning.
- `conf`: `high` or `medium`; `null` when `kind` is `null`.
- `place`: a short name for the type of place, or `null`.
- `warn`: a short warning, or `null`.
- `days`: the days the phone is probably reachable, Monday = 0 to Sunday = 6, or `null` for every day.
- `listed`: opening hours from OpenStreetMap: 7 lists (Monday first) of `[from, to]` in minutes after midnight, or `null`. An empty list means closed that day.
- `open`: `[from_hour, to_hour]` estimated from capture times, or `null` if unknown. The range can cross midnight, for example `[22, 6]`.
- `n`: the number of captures the estimate is based on.

All times are the phone's local time. The app compares them with the device's clock.

### Phone reports

If a phone's access is wrong or missing, report it:

- During navigation, tap **Report** at the end of the current stop's access line. It reports the current stop, and **Report Previous Stop** reports the one you just left. Once every stop is visited, it reports the last stop.
- While planning in Routing mode, tap a phone, then the **Report** chip on the map. Orienteering hides the map tools, so the chip isn't there.

Choose **Indoors** (inside a building, so only open some hours), **Outdoors** (anyone can reach it any time) or **Locked** (no public access). To add details such as opening hours, type a short note (up to 140 characters) before choosing. Reporting needs your agent name in the profile, and the name must be a player in the game.

A report sends the phone, your choice, any note, your agent name and this server's web address to the Pathfinder developer's server. It sends no locations or IP addresses. Reports are checked by hand and arrive later as a change to `hints.json`. If you sent the wrong choice, send the right one: the newest report wins.

To turn reporting off on your server, set `REPORTS_URL=off` in `.env`, then run `./deploy.sh`. The Report buttons go away.

The server that collects reports sets `REPORTS_FILE=/app/reports/reports.jsonl` instead: it stores each report as one JSON line and sends nothing on. Read them with `docker compose exec backend tail -n 50 /app/reports/reports.jsonl`. The file stops taking reports at 5 MB, so move it aside after a review. It is kept in the `reports` Docker volume, which `docker compose down -v` deletes.

### Address search

The start and end fields search for addresses with [Photon](https://github.com/komoot/photon), through this app's backend (`/api/geocode`). By default, the backend uses komoot's free public server at photon.komoot.io. That server is for light use. The backend caches each search for one day and limits results to Australia.

An instance with many users should run its own Photon server and set `PHOTON_URL` in `.env`, for example `PHOTON_URL=http://photon:2322`. GraphHopper publishes a weekly Photon database for Australia and Oceania (about 2 GB). See the Photon documentation for setup. If address search is unavailable, **Choose on Map** still works.

### How the app sees your captures

The game's phone feed shows every capture about 5 minutes late. During a route, the app also asks the game about your current stop, and about the next stop when you are near it. It asks every 10 seconds when you are within 100 m of a stop, for 2 minutes after you leave one, and when your location is unknown or inaccurate. Otherwise it asks every 40 seconds. The app only checks whether you hold the phone. It does not show who else holds it before the feed does.

### Share links

The share button next to **Find Optimal Route** copies a link to your current plan. During navigation, the share icon at the top of the navigation card does the same. The link contains the transport mode, the start, the end, and every selected phone. Opening the link replaces the recipient's own selection.

Stops are repeated `via=lat,lon` parameters, in order. Links made before stops existed still work.

The link does not contain your in-game name or the calculated route. The recipient's app calculates the route again from the recipient's own game data. The recipient does not need a name to open the link. Phone IDs are the same for every player, so a link works on any instance that runs this version.

### Offline route map

**Save Route Map Offline** (in the profile popover, during a route) saves map tiles along the route, at zooms 12 to 16, if that comes to 50 MB or less. The size is estimated before saving: a tile in a town is about 40 KB on a high-resolution screen, and a tile of open country about 3 KB. Phones mark the towns. For a longer route, it saves an overview of the road (zoom 12) and street detail within about 1 km of each stop (zooms 15 and 16). Zooms 13 and 14 are then blank offline. The confirmation shows the number of tiles and the estimated size. The map is deleted when the route ends, or after 30 days.

### Running tests

The backend tests replace every external service with a mock, so they need no Docker and no network access. GitHub Actions runs them on every push and pull request.

```bash
cd backend
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests -v
```

### Troubleshooting

- **OSRM commands fail on Windows:** put `MSYS_NO_PATHCONV=1` before the command.
- **GPS is denied on iOS:** go to **Settings → Privacy & Security → Location Services → Safari** and choose "While Using".
- **Tiles show "API KEY REQUIRED":** `CARTO_API_KEY` is not set. If you set it recently, do a hard refresh, because the browser can keep old tiles. To see what the server sends, run `curl http://localhost:8000/api/config.js`.
- **"A routing service (OSRM or Vroom) did not respond":** a routing container is stopped or still loading. OSRM needs one to two minutes to load after startup. Check `docker compose ps` and `docker compose logs osrm-car vroom`.
- **Vroom returns no routes:** the selected phones cannot be reached with that transport mode. Try a different mode or area.
- **OSRM reports a fingerprint mismatch on startup:** the routing data does not match the OSRM image. Run `./deploy.sh --reprocess-osrm`.
- **The app is not reachable over Tailscale on Linux:** Docker's iptables rules can block the traffic. Run:
  ```bash
  sudo iptables -I FORWARD -i tailscale0 -j ACCEPT
  sudo iptables -I FORWARD -o tailscale0 -j ACCEPT
  ```
