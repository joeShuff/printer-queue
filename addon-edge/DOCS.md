# AD5X Print Queue (Edge)

The latest `develop` branch of the print queue, for trying changes before they are released. Home Assistant builds it on your machine from the code on GitHub, so it doesn't wait for a release.

## Installing

Add the repository with the branch on the end, in **Settings → Add-ons → Add-on store → ⋮ → Repositories**:

```
https://github.com/joeShuff/printer-queue#develop
```

Then install **AD5X Print Queue (Edge)**. The first build takes a few minutes.

## Updating

Open the add-on and press **Rebuild**. It downloads the current `develop` branch and restarts.

Rebuild only updates the app. The add-on's own settings, such as its Home Assistant permissions, come from the branch in the repository URL you added. Without `#develop` on the end that's `main`, so those changes arrive with the next release.

## Running it alongside the normal add-on

Both add-ons use port 8898 (where OrcaSlicer connects) and the same data folder, `/share/printer-queue`, so the edge build sees your real queue and users. **Stop one before you start the other.** Keep a backup (Admin → Backup) before switching: a newer build may change the database in a way an older one can't read.

Options and everything else are the same as the normal add-on; see its documentation.
