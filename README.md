<!--
  ⚠️ AI-Assisted Project
  This project was developed with the assistance of Claude (Anthropic).
  All code has been reviewed, tested, and modified by a professional developer.
  Use at your own risk — always review code before deploying to your network.
-->

# 🖨️ AD5X Print Queue

A self-hosted print queue server for the **FlashForge AD5X** with IFS (Integrated Filament System).

Upload sliced jobs directly from OrcaSlicer, manage them from a web UI, and print them when you're ready — without leaving OrcaSlicer open or babysitting the printer.

> **AI Disclosure:** This project was developed with AI assistance (Claude by Anthropic). All code has been reviewed, tested, and modified by a professional developer before deployment.

📖 **[API Documentation](https://joeshuff.github.io/printer-queue)** — full endpoint reference via Swagger UI

---

## Screenshots

### Web UI — Queue overview
<!-- screenshot: screenshots/queue-overview.png -->
> _Screenshot: main queue view showing queued jobs, thumbnails, and stats strip_

### Web UI — Printer panel (printing)
<!-- screenshot: screenshots/printer-panel-printing.png -->
> _Screenshot: printer panel with active print, thumbnail, progress bar, and controls_

### Web UI — Printer panel (expanded)
<!-- screenshot: screenshots/printer-panel-expanded.png -->
> _Screenshot: expanded printer panel showing all four IFS slots and extra stats_

### Web UI — Connection modal
<!-- screenshot: screenshots/connection-modal.png -->
> _Screenshot: OrcaSlicer connection details modal_

### OrcaSlicer — Device tab
<!-- screenshot: screenshots/orcaslicer-device-tab.png -->
> _Screenshot: the Device tab in OrcaSlicer showing live printer status via the proxy_

---

## How it works

```
OrcaSlicer ──/uploadGcode──► Queue server ──FlashForge HTTP API──► AD5X
                                   │
                                Web UI
```

The server acts as a **transparent proxy** between OrcaSlicer and your printer:

- **Status queries** are forwarded live — OrcaSlicer's IFS material picker shows your actual loaded spools
- **Uploads** are intercepted, saved to disk, and queued — nothing prints yet
- **Dispatch** replays the original upload to the printer, preserving all material mappings you selected in OrcaSlicer
- **Auto-dispatch** fires immediately if the printer is idle when you hit Print

---

## Features

- 🖨️ **Transparent FlashForge proxy** — OrcaSlicer connects as if talking directly to the printer
- 🎨 **Live IFS slot picker** — real filament colours and types from the printer, not cached data
- 📋 **Drag-to-reorder queue** — reorganise jobs before they print
- 🖼️ **Model thumbnails** — extracted from `.gcode.3mf`, correct plate selected automatically
- ✏️ **Change filament** — reassign IFS slots on queued jobs before dispatch
- ⏸️ **Printer controls** — pause, resume, cancel, clear platform, light toggle
- 🔔 **Notifications per user** — each person hears about their own prints, on any service [Apprise](https://appriseit.com/services/) supports
- 📱 **Mobile-friendly UI** — responsive layout
- 🔄 **Per-job actions** — Send Now, Requeue, Remove
- 🩺 **Readable printer errors** — what an error code means, a link to the fix, and a Dismiss button. If a slot runs out of filament mid-print, it says which one
- 🐳 **Docker** — single container, multi-arch (`amd64` + `arm64`)

---

## Requirements

- Docker + Docker Compose
- FlashForge AD5X with LAN mode enabled
- OrcaSlicer 2.4.1+
- A static IP assigned to the printer on your LAN

---

## Installation

### 1. Clone the repo

```bash
git clone https://github.com/joeShuff/printer-queue.git
cd printer-queue
```

### 2. Find your printer credentials

On the AD5X touchscreen:

```
Settings → Network → LAN Mode → Enable
```

Note the **Serial Number** and **Check Code**. Set a static IP for the printer in your router's DHCP settings.

### 3. Configure docker-compose.yml

```yaml
services:
  printer-queue:
    image: ghcr.io/joeshuff/printer-queue:latest
    ports:
      - "8898:8898"
    volumes:
      - printer-queue-data:/data
    environment:
      PRINTER_IP: "192.168.1.XXX"
      PRINTER_SERIAL: "SNXXXXXXXX"
      PRINTER_CHECK_CODE: "xxxxxxxx"
      DATA_DIR: "/data"

volumes:
  printer-queue-data:
```

### 4. Start the container

```bash
docker compose up -d
docker compose logs -f
```

### 5. Verify

Open `http://<server-ip>:8898`. On a new installation you're asked to create the admin account first. If you're upgrading, every print already in the queue is given to that admin.

---

## Users

Everyone gets their own queue. Users only see their own prints; the admin sees everyone's, with the owner's name on each job.

- **Signups** are off by default. The admin turns on **Allow signups** in the admin page (the people icon in the header) while someone creates an account, then turns it off again. The admin can also make other admins, reset passwords, disable or delete users.
- **One printer, one order.** Jobs print in one shared order. A user can drag their own jobs around, but only within the places they already hold, so nobody can jump ahead of someone else. The admin can reorder everything and is the only one who can press **Send Next**. A user can **Send Now** only when the printer is idle and their job is next.
- **Your own print.** While your job is on the printer you can see it, watch the camera, switch the light, pause, resume or cancel it, and clear the platform when it's done. Everyone else sees "Another user's print" with no name, thumbnail or camera; progress and temperatures stay visible. Prints started from the printer's own screen count as someone else's.
- **Permissions.** Admins can do everything. From the admin page, **Permissions** on a user grants any of: clear the bed, pause/resume/cancel, see the print, watch the camera, or switch the light for *anyone's* print; set temperatures; change IFS filament; and send their own jobs ahead of other people's. The same panel sets the most jobs they can have queued at once (empty means unlimited).
- **Notifications.** Click your name in the header and add one or more [Apprise URLs](https://appriseit.com/services/), then pick the events: finished, paused, printer error. Only finished is on at first. A picture from the camera goes with it on services that take one, such as Discord, Telegram, ntfy, Pushover and email; the rest get the text. You hear about your own prints; a print that wasn't started from the queue notifies the admins. Only you can see your URLs. To use Home Assistant, see [Notifications through Home Assistant](#notifications-through-home-assistant).
- **History.** Everyone always sees their own sent and removed jobs.
- **Home Assistant and scripts** use an API token, created from your account (click your name in the header). Send it as `Authorization: Bearer <token>`. A token acts as its owner, so use an admin's token for `/queue/next`. Viewers that can't send headers can watch the camera at `/printer/stream?token=<token>`; with a regular user's token that only works during their own prints unless they've been granted the camera.

---

## Notifications through Home Assistant

Send the message to a webhook and let an automation decide what to do with it. The webhook carries the picture as base64 text, which Home Assistant's notify actions can't use directly, so the automation takes its own.

1. In your account in the queue, add this URL, with an ID of your own that's hard to guess:

   ```
   json://homeassistant:8123/api/webhook/my-prints-8f3k2?:attachments=
   ```

   `?:attachments=` leaves the picture out, since the automation doesn't need it. `homeassistant` works from the add-on. From Docker, use Home Assistant's IP address. Use `jsons://` if Home Assistant is served over HTTPS.

2. Create the automation in Home Assistant:

   ```yaml
   alias: Print notifications
   mode: queued
   triggers:
     - trigger: webhook
       webhook_id: my-prints-8f3k2
       allowed_methods: [POST]
       local_only: true
   actions:
     - action: camera.snapshot
       target:
         entity_id: camera.printer
       data:
         filename: /config/www/print.jpg
     - action: notify.my_devices
       data:
         title: "{{ trigger.json.title }}"
         message: "{{ trigger.json.message }}"
         data:
           image: "/local/print.jpg?{{ now().timestamp() }}"
   ```

3. Press **Send test** in the queue. Home Assistant accepts a webhook even when no automation uses its ID, so check the notification really arrives.

`trigger.json.type` is `success` when a print finishes, `warning` when it pauses, `failure` for a printer error and `info` for a test. Anyone can use their own webhook, or share one and add `&:who=emma` to the URL, which arrives as `trigger.json.who`.

---

## Connecting OrcaSlicer

> Point OrcaSlicer at this proxy server, **not** directly at the printer.

1. In OrcaSlicer open **Printer settings → General**
2. Set connection type to **FlashForge**
3. Click the **Connect** button on the printer card — it shows the exact values to enter:

| Field | Value |
|---|---|
| IP Address | IP of the machine running the queue server |
| Port | `8898` |
| Serial Number | same as `PRINTER_SERIAL` in docker-compose |
| Check Code | **your own** check code, shown in the Connect dialog and in your account |

Each user's check code is personal: it's how an upload lands in the right queue. The printer's real check code still works and uploads as the admin, so an existing OrcaSlicer profile keeps working.

4. Click **Test** in OrcaSlicer
5. Open the **Device** tab in OrcaSlicer to see live printer status

---

## Uploading a job

<!-- screenshot: screenshots/orcaslicer-send.png -->
> _Screenshot: OrcaSlicer IFS material picker_

1. Slice your model as normal
2. Click **Print** — the IFS material picker shows your live loaded spools
3. Assign each slicer tool to the correct physical IFS slot
4. Click **Send** — the file is added to the queue

---

## Changing filament assignments

<!-- screenshot: screenshots/filament-picker.png -->
> _Screenshot: filament picker modal showing live IFS slot colours_

Click **Filament** on any queued multi-tool job to open the picker. It shows your currently loaded spools (fetched live from the printer) and lets you reassign which physical slot each slicer tool uses. Save before dispatching. If a slot holds a different material than the file was sliced for, the picker and the job card say so.

---

## API

📖 **[Interactive API docs](https://joeshuff.github.io/printer-queue)** — Swagger UI with full endpoint reference, request/response schemas, and control command examples.

Also available on your running server at:
- `/docs` — Swagger UI (interactive)
- `/redoc` — ReDoc
- `/openapi.json` — raw OpenAPI spec

---

## Environment variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `PRINTER_IP` | ✅ | — | AD5X local IP address |
| `PRINTER_SERIAL` | ✅ | — | Serial number from LAN mode screen |
| `PRINTER_CHECK_CODE` | ✅ | — | Check code from LAN mode screen |
| `DATA_DIR` | — | `./data` / `/data` in Docker | Storage directory |

---

## File structure

```
printer-queue/
├── app/
│   ├── access.py       # Who may do what: job ownership, print privacy, slicer codes
│   ├── accounts.py     # Login, setup, account and admin endpoints
│   ├── auth.py         # Passwords, sessions, API tokens, login middleware
│   ├── config.py       # Environment variable settings
│   ├── db.py           # SQLite queue store (jobs)
│   ├── printer_link.py # Requests to the printer's LAN API
│   ├── main.py         # FastAPI application
│   ├── notify.py       # Watches the printer and notifies each print's owner with Apprise
│   ├── threemf.py      # .gcode.3mf metadata + thumbnail extractor
│   ├── users_db.py     # Users, sessions, API tokens, settings
│   └── ui.html         # Self-contained React UI (served at GET /)
├── docs/
│   ├── index.html      # GitHub Pages — Swagger UI
│   └── openapi.json    # Generated OpenAPI spec
├── tests/              # pytest suite (pip install -r requirements-dev.txt)
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── run.py              # Local dev entry point
```

---

## Local development

```bash
git clone https://github.com/joeShuff/printer-queue.git
cd printer-queue
pip install -r requirements.txt

export PRINTER_IP=192.168.1.XXX
export PRINTER_SERIAL=SNXXXXXXXX
export PRINTER_CHECK_CODE=xxxxxxxx

python run.py
```

In PyCharm: script `run.py`, working directory = project root, add the three env vars.

Run the tests with:

```bash
pip install -r requirements-dev.txt
pytest
```

---

## Contributing

Issues and PRs welcome. Keep it small.

---

## Licence

Licensed under the **GNU Affero General Public Licence v3.0 (AGPL-3.0)**.

- ✅ Free to use, modify, and self-host
- ⚠️ Modified versions run as a network service must publish their source under the same licence

See [choosealicense.com/licenses/agpl-3.0](https://choosealicense.com/licenses/agpl-3.0/) for a plain-English summary.