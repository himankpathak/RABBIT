# Configure RABBIT

RABBIT creates [a starter file](../config.local.example.toml) in the state folder on first run. Use [config.toml](../config.toml) to look up the defaults. Only put the values you want to change in `config.local.toml`. A list such as `extensions` replaces the whole default list.

1. Click the eye icon to show filenames, then open **Settings**.
2. Edit the text or choose **Open file** to load your own TOML file (UTF-8, up to 16 KiB). **Download** saves a copy of the text in the editor.
3. Choose **Save settings**. RABBIT checks the file and replaces your overrides. It keeps the previous version in `config.local.toml.bak`.
4. Restart RABBIT when the queue is idle. Saving changes leaves the current encode running.

You can also edit the file directly in the folder you mounted at `/state` (`STATE_PATH` in Compose). To use your own settings from the first job, put the file there before startup. Set mount points in Docker. In the dashboard you can choose folders inside those mounts.

## Docker and Portainer

[compose.yaml](../compose.yaml) runs the code and defaults in the image. Set the paths and credentials in [`.env`](../.env.example) or in your Portainer stack. Keep passwords out of TOML because RABBIT logs its configuration.

- `WEB_USERNAME` defaults to `admin`. Set `WEB_PASSWORD` before starting RABBIT. Use these credentials on the sign-in page. Sign in again after a restart or after seven days.
- `WEB_PORT` sets the dashboard port on the host. It defaults to `8600`. The container listens on `8080`.
- `PUID` and `PGID` set the user and group IDs for the container. Both default to `1000`. If you used `NAS_UID` and `NAS_GID`, rename them before you redeploy.
- `TZ` sets the dashboard and container time zone. Use a name such as `Europe/Paris`. The default is `UTC`. RABBIT keeps timestamps in JSON logs and error reports in UTC and rotates logs at midnight UTC.

Use the same Compose file in Portainer. The existing `/state` mount covers your settings.

If you previously mounted `/app/config.local.toml`, copy that file into your state folder before removing the old mount. You can also open **Settings** and save the existing file there while the old mount is still attached. RABBIT reads the state copy first and falls back to the older location only when the state copy is missing.

Recreate the container after changing environment variables or mounts. With Compose and a locally built image, run `docker compose up -d --pull never`.

## Search progress

During a VMAF search, the bar counts samples scored for the current CRF. It starts over for each attempt. The last mean VMAF belongs to the most recently completed attempt. The search decides how many attempts to make as it runs.

Check **Last progress** on Overview or open **Logs** for individual sample scores. After 30 seconds of silence, RABBIT checks whether ab-av1 is still running and logs how long it has been since the last update. A slow sample can take several minutes. A running process alone cannot confirm that the search is advancing.

## Metadata cleanup

By default, RABBIT leaves metadata handling to FFmpeg. Some formats support tags that MP4 cannot store. To remove specific tags from both AV1 encodes and stream copies, put their lowercase names in `config.local.toml`.

```toml
[media]
remove_tags = ["title", "comment", "comments", "description"]
```

RABBIT clears these tags on the output file, its streams and its chapters. Removing `title` also clears chapter names. Set `remove_tags = []` to turn cleanup off.

## Import a folder

Set `INPUT_PATH` to the host folder that contains your media. The dashboard shows it as `/library`. If the host folder is `/srv/media`, choose `/library/Series` to scan `/srv/media/Series`. You must select a subfolder. RABBIT never queues the whole library from the dashboard.

1. Show filenames with the eye icon. Choose **Add folder** on Overview or Queue.
2. Use **Browse** or type a full path for each folder. The output defaults to `/library/output`. Choose any writable folder under `/library`, or check **Save in an output folder inside the input folder** to use `/library/Series/output`. RABBIT creates missing destination folders when the job starts.
3. Turn on **Include subfolders** to scan all levels. **Keep subfolders** preserves the layout below the selected folder. **Flat** puts every file directly in the destination.
4. Choose **Preview scan** and check the sample paths and skipped files. Confirm the scan to add the files to Queue. New files wait for your next scan.

For example, scanning `/library/Series` finds `Show/Season 1/One.mkv`.

| Output folder | Layout | Result |
| --- | --- | --- |
| `/library/Encoded` | Keep subfolders | `/library/Encoded/Show/Season 1/One.mp4` |
| `/library/Series/output` | Flat | `/library/Series/output/One.mp4` |
| `/output/TV` (separate mount) | Flat | `/output/TV/One.mp4` |

### Separate output mount

To keep an existing `/output` mount or use another drive, set `OUTPUT_PATH` and uncomment its volume in [compose.yaml](../compose.yaml). With `docker run`, add `-v /srv/results:/output:rw`. RABBIT then defaults to `/output`. The output picker lets you switch between **Library** and **Output**. You can now set `LIBRARY_MODE=ro` in Compose to make the library read-only. Recreate the container after changing mounts.

Finish the queue before changing mount points, including a move from `/watch` to `/library`. Keep the same `/state` folder. Changing the input or default output path can make completed files appear new.

### Rescans and edits

RABBIT skips hidden files, symbolic links, its selected output folder, state and error directories, empty files, unchanged completed inputs and known results. It never overwrites existing files. If two videos would both become `One.mp4`, the scan skips both. Keep subfolders or queue them with different destinations.

In **Queue**, choose **Edit job** to browse to another folder, type a full MP4 path or change the profile before a job starts. Pause the queue first if you need time. Restarting keeps the queue, edits and queue pause state. A file interrupted during encoding starts over.

Dashboard imports leave originals in place. If a file changes after the scan, check **History** and rescan once the file is stable. You can also rescan to retry failed jobs. Show filenames to search History by source or destination.

## Encoding profiles

Choose a profile for the whole import or leave it on **Default**. By default, files under `/library/grain` and `/library/anime` use their matching profiles. Other files use the profile in `[encode]`. Change the folder names in `[watch.folders]`.

Choosing **VQ**, **Film grain** or **Anime** overrides folder rules and automatic grain detection. Choose **Default** to restore those rules.

Each profile inherits `preset` and `tune` from `[encode]` unless it sets its own values. See the [SVT-AV1-HDR guide](https://github.com/juliobbv-p/SVT-AV1-HDR#quick-overview) for preset and tune recommendations.

For eligible live-action videos, RABBIT logs a `grain_hint` when you leave the profile choice to the app. Motion and camera noise can look like grain. Compare the hints with a few videos you know. To let RABBIT select the grain profile automatically, set `mode = "auto"` under `[grain_detection]`.

### Test grain detection

Put a few grainy and clean clips in a separate folder outside the library. Use progressive SDR H.264 or HEVC clips at least 30 seconds long with the default settings. Include a clip with camera movement or low-light noise.

```sh
docker run --rm --read-only --tmpfs /tmp \
  -v /path/to/clips:/samples:ro rabbit:latest --check-grain /samples
```

To test your own settings, add `-v /path/to/state:/state:ro` before the image name. You can also run `uv run python -m rabbit --check-grain /path/to/clips` with FFmpeg and FFprobe installed.

The command reads individual files or the top level of a folder. It simulates automatic detection without folder overrides. It can score an existing AV1 file too. In that case, `auto=passthrough` means the worker would keep the original stream regardless of the hint. It only writes temporary frame samples. It leaves the queue, media files and settings alone.

By default, RABBIT checks two consecutive frames at 20%, 50% and 80% of the clip. Two scores of at least 2.5 trigger `auto=grain`. `auto=live` keeps VQ. A score of `n/a` means the sample lacked usable detail or could not be read. If the hint is `unknown`, RABBIT keeps the default profile. Leave `mode = "suggest"` while testing.

## Quality and file size

Start with a dark scene, a fast pan or a grainy shot. Compare the output with the original and look at the savings in History. Change one setting at a time.

- If you see more banding or lose detail, raise `baseline_vmaf` under `[encode]`. A higher score asks for a closer match on the samples.
- If you only want to encode files that shrink by at least a quarter, set `min_savings = 25`. RABBIT counts the audio and other tracks, too.
- If a player needs 8-bit AV1, set `pixel_format = "yuv420p"`.
- To scale eligible 4K videos to 1080p, set `downscale_4k_to_1080p = true`.

Bit depth and scaling apply only to AV1 encodes. A stream copy keeps the original bit depth and resolution.

For capped CRF, set `max_video_kbps` in `[encode]`. For example, `6000` asks SVT to limit video to 6 Mbps during both the VMAF search and the final encode. The default is `0` (off). Audio and subtitles are excluded. The encoder can overshoot. RABBIT logs a warning if the final video averages more than the cap and keeps the output. If no sampled CRF meets the quality and size requirements, normal Passthrough rules apply. Passthrough keeps the source bitrate.

`max_encoded_percent` limits the size of a test encode. A sample can fit that limit while the whole file misses `min_savings`. For example, if a 10 GB file contains 4 GB of audio, shrinking the 6 GB video by 25% saves only 1.5 GB overall. At the default 20% threshold, RABBIT copies the streams.

### Lower VMAF targets

By default, RABBIT only logs suggestions. It considers a lower score after the first search meets both the quality and savings targets. The source dimensions, video bitrate and profile limit which suggestions apply.

To allow a second search for clean sources, set `quality = "clean"` under `[encode]` and `auto_lower = true` in the relevant profile, such as `[profiles.live]`. RABBIT uses the second result only if it meets the lower target and saves at least `min_extra_savings` more percentage points. For example, a change from 40% to 42% saves two extra points.

## Development with Docker

The [development override](../compose.dev.yaml) mounts `rabbit/` and `config.toml` read-only. The container user needs permission to read both on the host. Use the same `.env` and state folder as the standard setup.

```sh
docker compose -f compose.yaml -f compose.dev.yaml up -d --build
```

Restart the container to pick up Python edits. Rebuild the image if you change dependencies or the Dockerfile.

## Run without Docker

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and the media tools in the [Dockerfile](../Dockerfile). Set `WATCH_DIR`, `OUTPUT_DIR`, `ERROR_DIR` and `STATE_DIR` in your shell. For the dashboard, also set `WEB_PASSWORD`.

Run `uv run --locked python -m rabbit` from the project folder. The `WATCH_DIR` setting points to the library root. The dashboard waits for you to select a folder.

For the older command-line batch mode, `uv run --locked python -m rabbit --once` scans the input root and profile folders directly. Set `[watch].recursive` to true to scan every subfolder and keep the layout. This command can move failed files into the error directory if the source is writable. Use a separate inbox for it.

Environment variables override text and integer values under `[watch]`. For example, `SETTLE_TIME` overrides `settle_time`. If you pass `--config`, supply a complete TOML file. RABBIT skips both the project defaults and local overrides in that case.
