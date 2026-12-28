# Personal fork

This is [Frigate](https://github.com/blakeblackshear/frigate) plus the features below. `main` is the latest merged upstream release with the fork's commits on top.

## Cold storage

Moves recordings to a second disk or network share once they reach a certain age. They stay in the UI and play as usual.

```yaml
record:
  enabled: true
  continuous:
    days: 7
  alerts:
    retain:
      days: 365
  detections:
    retain:
      days: 90
  cold_storage:
    enabled: true
    path: /media/frigate_cold
    after_days: 14
```

The regular retention settings still decide what is kept and for how long. In this example, continuous footage is gone after 7 days, so only alert and detection clips are left to move at 14 days. To archive continuous footage too, keep it for longer than `after_days`.

All three options can be overridden per camera. `after_days` is at least 1.

### Mounting a network share

Mount the share in the container at the configured path. With Docker Compose, let Docker mount it, so the container does not start on an empty directory when the server is away:

```yaml
services:
  frigate:
    volumes:
      - /path/to/fast/disk:/media/frigate
      - frigate_cold:/media/frigate_cold

volumes:
  frigate_cold:
    driver_opts:
      type: nfs
      device: ":/volume1/frigate"
      o: "addr=192.0.2.10,rw,nfsvers=4,soft"
```

For SMB:

```yaml
volumes:
  frigate_cold:
    driver_opts:
      type: cifs
      device: "//192.0.2.10/frigate"
      o: "addr=192.0.2.10,username=frigate,password=${SMB_PASSWORD},vers=3.0,soft"
```

Use `soft`. With a hard mount, a move that is in progress when the server goes away blocks recording cleanup until the server is back.

### What to expect

- Recordings move once per `record.expire_interval` (hourly by default), oldest first, for up to 30 minutes at a time. The first run on a large library takes several passes.
- The original is deleted only after the copy has been flushed to the share, its size checked, and the database updated.
- While the share is offline, nothing moves and archived recordings do not play, but they are not forgotten. Recording and normal cleanup continue.
- When the recordings disk runs low, Frigate deletes the oldest recordings on that disk. It never deletes cold ones to make room, since that would not free any space.
- Moving stops when less than 1 GB is free on the cold disk. Nothing is deleted from it early.
- The storage page counts only the recordings disk.
- Snapshots, thumbnails, previews and exports stay where they are.
- Archived recordings of a camera removed from the config expire after the global continuous or motion retention, like any other recording.

### Replacing the cold disk

Frigate puts a `cold_recordings/.frigate_cold_storage` file on the disk to tell a mounted disk from an empty directory. If that file is missing while the database still has recordings there, Frigate refuses to write. Copy the whole `cold_recordings` directory, including hidden files, to the new disk.

### Turning it off

Set `enabled: false` and keep the share mounted. Archived recordings stay playable until they expire. The official Frigate image can also play them, but its emergency cleanup may delete them when the recordings disk is full.

## Building

The image is the official release with the fork's backend copied in, so once the official image is pulled it builds in seconds:

```bash
docker build -f fork/Dockerfile -t frigate-fork .
```

For a hardware-specific image, add `--build-arg FRIGATE_VARIANT=-tensorrt` (or `-rocm` and so on).

The web interface comes from the official image. A feature that changes `web/` needs the full upstream build instead.

## Updating

```bash
fork/update.sh          # newest stable release
fork/update.sh v0.18.5  # a specific release
```

This merges the release into an `update/<tag>` branch and updates the image version. Push the branch and open a pull request against `main` to run the checks. If there are conflicts, the script lists the files.

Upstream's own workflows are disabled in the repository settings. An update can add new ones, so check the Actions page afterwards.
