# AD5X Print Queue — Home Assistant Addon

Adds the AD5X Print Queue as a native Home Assistant addon, accessible through the HA sidebar and remote via Nabu Casa.

## Installation

1. In Home Assistant go to **Settings → Add-ons → Add-on Store**
2. Click the three-dot menu (⋮) → **Repositories**
3. Add: `https://github.com/joeShuff/printer-queue`
4. Find **AD5X Print Queue** and click **Install**

## Configuration

| Option | Required | Description |
|---|---|---|
| `printer_ip` | ✅ | AD5X local IP — from Settings → Network → LAN Mode |
| `printer_serial` | ✅ | Serial number from LAN mode screen |
| `printer_check_code` | ✅ | Check code from LAN mode screen |
| `camera_stream_url` | — | Override camera URL (e.g. go2rtc MJPEG endpoint) |

## Connecting OrcaSlicer

OrcaSlicer connects **directly** to the addon on port 8898 — not through the HA ingress. Use your HA host's local IP:

| Field | Value |
|---|---|
| IP Address | Your HA host IP (e.g. `192.168.1.10`) |
| Port | `8898` |
| Serial Number | Same as `printer_serial` in addon config |
| Check Code | Your own check code, from the **Connect** button in the queue UI |

Click the **Connect** button in the queue UI to see these values. Each user has their own check code, which is how uploads land in their queue. The printer's real `printer_check_code` still works and uploads as the admin.

## Users

The first time you open the queue you create the admin account. Existing prints are given to the admin. Other people can create accounts while the admin has **Allow signups** turned on in the admin page. Each user sees only their own queue. Other users' prints show as "Another user's print", and the camera and light are only available during your own print. An admin can grant more from **Permissions** on each user, and can cap how many jobs a user has queued at once.

The queue has its own logins, separate from Home Assistant users, so you log in once inside the HA panel too.

### Home Assistant automations

Calls to the queue API now need a token. Create one from your account in the queue UI (an admin's token for `/queue/next`) and send it as a header:

```yaml
rest_command:
  print_queue_next:
    url: "http://<ha-host>:8898/queue/next"
    method: post
    headers:
      Authorization: "Bearer pq_xxxxxxxx"
```

## Web UI

The queue UI is accessible:
- **Locally**: via the HA sidebar → Print Queue
- **Remotely**: via Nabu Casa / HA Cloud, same sidebar link
- **Direct**: `http://<ha-host>:8898` on your LAN

## Data storage

Files and the queue database are stored in `/share/printer-queue` — shared HA storage that survives addon updates and reinstalls.
### Moving from the Docker image

Your queue, users, tokens and slicer check codes carry over by copying the old data folder:

1. Stop the old container (`docker compose down` or `docker stop printer-queue`) so the database is not mid-write.
2. Copy `queue.db` and the `uploads/` folder out of its `/data` volume (`docker cp printer-queue:/data ./printer-queue-data`).
3. Stop this add-on, then put both into `/share/printer-queue/` (the **share** folder over Samba, or `/share/printer-queue` over SSH), replacing any `queue.db` the add-on made.
4. Start the add-on. On start it points the jobs at their files in the new folder.
5. In OrcaSlicer, change the printer's IP to your HA host. Check codes stay the same.
