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
| `camera_stream_url` | — | Override camera URL with an HTTP MJPEG stream, e.g. go2rtc or Frigate: `http://<host>:1984/api/stream.mjpeg?src=<camera>` (not an `rtsp://` URL) |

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

### Notifications

The add-on can tell each user about their own prints, using the notify actions already in your Home Assistant.

1. In the queue, open **Admin**. Under **Notifications**, choose a camera if you want its picture sent too.
2. Press **Notifications** on a user and tick where theirs go, such as `mobile_app_pixel` or a notify group. **Send test** checks it.
3. Each user picks the events from their account (click your name): print finished, print paused, printer error. Only finished is on at first.

Prints that weren't started from the queue notify the admins. If you already have automations that announce prints, turn them off or you'll be told twice. Only `notify.<name>` actions are listed, not notify entities used through `notify.send_message`. Camera pictures are documented for Android phones.

If the page says Home Assistant refused access, the installed add-on is older than this feature: update it.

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

Your queue, users, tokens and slicer check codes carry over with a backup:

1. In the old install, open **Admin → Backup → Export backup**. The zip is built on the server; when the export shows **Ready**, press **Download**. Ready exports are kept for 7 days.
2. Stop the old container so nothing new is queued there.
3. Start this add-on and open it. On the "Create the admin account" screen, choose **Restore a backup** and pick the zip.
4. Log in with your old account.
5. In OrcaSlicer, change the printer's IP to your HA host. Check codes stay the same.

An admin can also import later from **Admin → Backup**, which replaces everything on this install.

## Trying unreleased changes

The **AD5X Print Queue (Edge)** add-on runs the latest `develop` branch, built on your machine. Add `https://github.com/joeShuff/printer-queue#develop` as a repository to get it, and see its documentation for how to update it and switch between the two.
