# Configure RABBIT

RABBIT creates [a starter file](../config.local.example.toml) in the state folder on first run. Use [config.toml](../config.toml) to look up the defaults. Only put the values you want to change in `config.local.toml`. A list such as `extensions` replaces the whole default list.

1. Click the eye icon to show filenames, then open **Settings**.
2. Edit the text or choose **Open file** to load your own TOML file (UTF-8, up to 16 KiB). **Download** saves a copy of the text in the editor.
3. Choose **Save settings**. RABBIT checks the file and replaces your overrides. It keeps the previous version in `config.local.toml.bak`.

The dashboard picks up saved settings automatically. The worker reads changes between jobs, including retries. A running or paused job keeps its settings through validation. Files already in the queue use the new defaults when they start. Profiles you chose during import or in **Edit job** still take priority.

Under `[dashboard]`, `refresh_seconds` sets how often the worker reports progress and the web server checks for changes. The default is two seconds. Each visible tab listens for server-sent events on `/events` and refreshes when something changes. If you use a reverse proxy, allow streaming without buffering on that path.

You can also edit the file directly in the folder you mounted at `/state` (`STATE_PATH` in Compose). Replace the whole file in one step to avoid loading a partial edit. If validation fails, RABBIT logs the error and keeps the last valid settings. Set mount points in Docker. In the dashboard you can choose folders inside those mounts.

## Docker and Portainer

[compose.yaml](../compose.yaml) runs the code and defaults in the image. Set the paths and credentials in [`.env`](../.env.example) or in your Portainer stack. Keep passwords out of TOML because RABBIT logs its configuration.

- `WEB_USERNAME` defaults to `admin`. Set `WEB_PASSWORD` before starting RABBIT. Use these credentials on the sign-in page. Sign in again after a restart or after seven days.
- `WEB_PORT` sets the dashboard port on the host. It defaults to `8600`. The container listens on `8080`.
- `PUID` and `PGID` set the user and group IDs for the container. Both default to `1000`. If you used `NAS_UID` and `NAS_GID`, rename them before you redeploy.
- Leave `ENCODER_CPUS` unset or set it to `0` for no CPU limit. To leave room for other apps, set a limit such as `ENCODER_CPUS=8`. The limit applies to the whole container. FFmpeg, SVT-AV1-HDR and ab-av1 choose their own thread counts.
- `TZ` sets the dashboard and container time zone. Use a name such as `Europe/Paris`. The default is `UTC`. RABBIT keeps timestamps in JSON logs and error reports in UTC and rotates logs at midnight UTC.

Use the same Compose file in Portainer. The existing `/state` mount covers your settings.

If you previously mounted `/app/config.local.toml`, copy that file into your state folder before removing the old mount. You can also open **Settings** and save the existing file there while the old mount is still attached. RABBIT reads the state copy first and falls back to the older location only when the state copy is missing.

Recreate the container after changing environment variables or mounts. With Compose and a locally built image, run `docker compose up -d --pull never`.

## Search progress

During a VMAF search, the bar counts samples scored for the current CRF. It starts over for each attempt. The last mean VMAF belongs to the most recently completed attempt. The search decides how many attempts to make as it runs.

Expand **CRF tests** in the job timeline to see each trial's estimated video bitrate, whole-file savings and any limits it missed. The mean VMAF drives the search. The median uses the individual clip scores reported by ab-av1 and helps you spot outliers. If any scores are missing, RABBIT leaves the median unavailable. A full-length single sample has the same mean and median.

Check **Last progress** on Overview or open **Logs** for individual sample scores. After 30 seconds of silence, RABBIT checks whether ab-av1 is still running and logs how long it has been since the last update. A slow sample can take several minutes. A running process alone cannot confirm that the search is advancing.

## Validation

Before saving an MP4, RABBIT checks the duration, chapters, tracks, codecs, video dimensions, audio settings and any tags you asked it to remove. With `[media].verify_decode` enabled (the default), FFmpeg also decodes the video and audio to check for errors. The progress bar resets for this check.

**Pause** keeps the temporary MP4 and your place in validation. **Resume** continues the check. Stopping during validation discards the temporary MP4. To keep the result if it passes, choose **Stop → Finish this file, then stop the queue**.

## Logs and sample cache

Select a job in **History** to see which profile and CRF RABBIT chose and how the estimate compared with the final file. Expand a VMAF target’s **CRF tests** for sample scores or **Technical log** for commands and errors.

**Tool time by stage** shows FFmpeg’s average CPU use and peak RAM after an encode, passthrough or decode check. An average of 3.5 cores means FFmpeg used 3.5 seconds of CPU time per second. Pauses count toward elapsed time and lower the average. Peak RAM covers only that FFmpeg process.

Expand the FFmpeg entry in **Technical log** for the [benchmark](https://ffmpeg.org/ffmpeg.html#Advanced-options) values, including user time, system time and elapsed time. Older jobs and ab-av1 searches have no benchmark.

Set `retention_days` under `[watch]` to change the 90-day default. Older files can still use `log_retention_days`.

RABBIT keeps daily logs for that many days, including today in UTC. The worker checks the ab-av1 sample caches at startup and daily between jobs. Each cache holds scores, sizes and timings for one encoder build.

When a cache reaches the age limit, RABBIT clears the whole cache, even for older builds. The next search may take longer. Cleanup leaves your queue, job database and settings alone.

## Metadata cleanup

By default, RABBIT leaves metadata handling to FFmpeg. Some formats support tags that MP4 cannot store. To remove specific tags from both AV1 encodes and stream copies, put their lowercase names in `config.local.toml`.

```toml
[media]
remove_tags = ["title", "comment", "comments", "description"]
```

RABBIT clears these tags on the output file, its streams and its chapters. Removing `title` also clears chapter names. Set `remove_tags = []` to turn cleanup off.

## Import videos

Set `INPUT_PATH` to the host folder that contains your media. The dashboard shows it as `/library`. If the host folder is `/srv/media`, choose `/library/Series` to scan `/srv/media/Series`. You must select a subfolder. RABBIT never queues the whole library from the dashboard.

1. Show filenames with the eye icon. Choose **Add videos** on Overview or Queue.
2. Click **Browse** next to the input path. Check one or more videos in the same folder and confirm the count, or choose **Use entire folder**. Typing a folder path also selects the whole folder.
3. Choose a writable output folder or keep `/library/output`. Check **Save to an “output” subfolder** to save under the input folder, for example `/library/Series/output`. RABBIT creates missing destination folders when the job starts.
   For whole folders, **Include subfolders** scans all levels. **Keep subfolders** preserves the layout below the selected folder. **Flat** puts every file directly in the destination.
4. Choose **Preview scan**. RABBIT warns about existing output files and skips them. Confirm the scan to queue the remaining videos. They can start immediately, so finish copying files before you add them.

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

**Add videos** lets you queue the same source again. If the output already exists, choose another output folder or move the existing file. You can keep the old job in History.

The preview flags files RABBIT has processed before. It shows a settings match when the last successful encode used the same profile and encoding settings. Older jobs and passthroughs get a general notice.

RABBIT skips hidden files, symbolic links, its selected output folder, state and error directories, empty files, queued inputs and known results. It never overwrites existing files. If two videos would both become `One.mp4`, the scan skips both. Keep subfolders or queue them with different destinations.

In **Queue**, choose **Edit job** to browse to another folder, type a full MP4 path or change the profile before a job starts. Pause the queue first if you need time. Restarting keeps the queue, edits and queue pause state.

**Stop** stops the queue. You can finish the current file first or stop it immediately. If you stop now, keep the file in the queue to start it over later, or remove it from the queue. The original video stays in your library.

Show filenames to reorder waiting files. Shift-click a checkbox to select a range on the page. You can select more files on other pages, then choose **Move** or **Remove** above the list. Moves keep the selected files in queue order. The active job keeps running and files waiting for a retry keep their delay.

Dashboard imports leave originals in place. Show filenames in **History** to search by source or destination. Choose **Add back to queue** on any previous attempt to run the original file again. For completed jobs, RABBIT suggests a new filename. Choose an unused path and check the profile before adding it. If the source changed, rescan its folder once the file is stable.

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

### How RABBIT chooses a CRF

1. RABBIT checks the video format. By default it tries AV1 for supported SDR H.264 and HEVC files. It picks the profile, preset, tune, bit depth and any scaling before sampling.
2. [ab-av1](https://github.com/alexheretic/ab-av1/blob/v0.12.0/README.md#crf-search) searches for a CRF that meets the mean VMAF target and `max_encoded_percent` on the samples. The defaults are VMAF 97 and 100% of the input sample size. RABBIT requests 15-second samples about every 10 minutes, with at least four when the video is long enough.
3. RABBIT includes copied tracks and container overhead when estimating whole-file savings. With the average bitrate limit enabled, it tries the next configured target if the search finds no match, saves too little or exceeds the video bitrate limit.
4. RABBIT uses the first qualifying CRF for the full encode and checks savings again afterward. With the average bitrate limit disabled, only the optional savings rules below can lower the target.

A higher CRF usually gives a smaller file and less detail. VMAF measures similarity on the sampled clips. A high mean can hide a poor result in one scene. When downscaling, RABBIT compares with a downscaled reference, so VMAF excludes detail lost during resizing.

### Skip low-bitrate inputs

Set `min_input_video_kbps = 2500` under `[encode]` to copy videos below 2,500 kbps without grain detection, CRF search or resizing. The default is `0`, which disables this check. Only the primary video stream counts. At exactly 2,500 kbps or when the bitrate is unknown, the normal rules apply.

Passthrough keeps the original streams and still applies [metadata cleanup](#metadata-cleanup) and output validation. RABBIT ignores file-size estimates for this cutoff. To measure missing video bitrates, enable `packet_scan` under `[media]`.

### Limit average video bitrate

These are the defaults in `[encode]`.

```toml
[encode]
baseline_vmaf = 97
min_savings = 20
max_average_video_kbps = 10000
bitrate_vmaf_targets = [96, 95]
max_video_kbps = 0
```

The dashboard shows whole-file sizes and average video bitrates. Audio, subtitles and container overhead count toward file size. The bitrate limit applies only to the main video. With the defaults, a 10 GB source must shrink to 8 GB or less.

RABBIT calculates video kbps as `predicted video bytes × 8 ÷ video seconds ÷ 1,000`. During search, **Last estimate** follows the most recently tested CRF. **Est. output** uses the selected CRF. The [ab-av1 estimate](https://github.com/alexheretic/ab-av1/blob/v0.12.0/src/command/sample_encode.rs#L478-L490) depends on which scenes were sampled and includes a small amount of sample container overhead.

An ≈ next to the input bitrate means the source did not report a usable rate. RABBIT estimated it from the file size after subtracting likely non-video bytes. Set `packet_scan = true` under `[media]` to count the video packets when the rate is missing. This can require another full read of the source.

RABBIT starts at VMAF 97 and tries 96, then 95 if needed. Each search can reuse cached samples. The same targets apply to all profiles and resolutions. Setting `quality = "degraded"` disables these retries. Tool errors stop the search and follow the job failure policy.

Use a descending list of scores below the baseline. Half points such as `96.5` work too. Use `[]` to keep the baseline. If you change only the baseline in your local settings, RABBIT skips any default retry score at or above it.

If no target meets the quality, sample size and savings requirements, RABBIT uses **Passthrough**. If at least one result meets those requirements but all such results exceed the bitrate limit, the job goes to **Review**. Passthrough preserves the source bitrate and can exceed the limit.

Before publishing an encode, RABBIT checks the video stream bitrate reported by FFprobe. If that field is missing, it sums the primary video packet sizes and divides by the video duration. It ignores copied bitrate tags for this check. If the measured average exceeds the search limit, RABBIT saves the validated output as **Encoded** and shows a warning in History. If RABBIT cannot measure the average with the limit enabled, the job still goes to **Review**.

The average limit lets individual scenes use more bits. Set `max_average_video_kbps = 0` to turn it off. The separate `max_video_kbps` passes [SVT's capped CRF option](https://github.com/AOMediaCodec/SVT-AV1/blob/main/Docs/Parameters.md) (`mbr`) to the sample and final encodes. It can reduce quality in demanding scenes and can overshoot. On its own it only triggers a warning if the final average exceeds the cap.

### Optional savings rules

When `max_average_video_kbps = 0`, RABBIT can suggest a lower VMAF target based on estimated savings, source dimensions, codec, input video bitrate and the profile limits. The defaults consider 1080p sources up to 1920 pixels wide. The first matching entry in `candidates` sets the suggested target, subject to the profile minimum. Missing bitrate information or `quality = "degraded"` keeps the baseline.

By default, RABBIT only logs suggestions. To allow a second search, set `quality = "clean"` under `[encode]` and `auto_lower = true` in the profile. RABBIT uses the second result only if it meets the lower target and saves at least `min_extra_savings` more percentage points. The average bitrate setting replaces this search when enabled.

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

Environment variables override text and integer values under `[watch]`. For example, `SETTLE_TIME` overrides the optional CLI batch delay `settle_time`. If you pass `--config`, supply a complete TOML file. RABBIT skips both the project defaults and local overrides in that case.
