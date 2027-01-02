# ![RABBIT AV1 video encoder](docs/rabbit.png)

*Repeated A/B Bitrate Inspection Tool*

RABBIT is a self-hosted AV1 video encoder that picks a quality setting for each video in your library.

## Get started

Build the Docker image from the project folder.

```sh
docker build -t rabbit:latest .
```

Choose a small folder for your first run. RABBIT only processes videos you add to the queue.

For [Docker Compose](compose.yaml), copy [.env.example](.env.example) to `.env`. Set `WEB_PASSWORD`, `INPUT_PATH` (your library), `STATE_PATH` and `ERROR_PATH`. Give the container user write access to all three folders.

```sh
docker compose up -d --pull never
```

If you use `docker run`, set `WEB_PASSWORD` and add `-p 127.0.0.1:8600:8080`. Mount writable folders at `/library`, `/errors` and `/state`.

RABBIT saves videos in `/library/output` by default. To keep the library read-only or save to another drive, [mount a separate output folder](docs/configuration.md#separate-output-mount).

Open [localhost:8600](http://127.0.0.1:8600) and sign in with your password. The username defaults to `admin`. Set `WEB_USERNAME` to change it.

1. Click the eye icon to show filenames, then choose **Add videos** in Overview or Queue.
2. Browse to a folder under `/library`. Check individual videos or choose **Use entire folder**, then choose where to save them.
3. Select **Preview scan**, check the output paths, then queue the files.

The input picker reopens in the last folder you browsed or previewed in this browser. You can queue a video again if you moved or deleted its output, or choose a different output folder. RABBIT skips files already in the queue and never overwrites an existing file.

## How it works

For H.264 and H.265 videos in standard dynamic range (SDR), RABBIT encodes short clips in AV1. It uses VMAF to score how closely the clips match the original.

RABBIT tries VMAF 97, then 96, then 95. It uses the first result that saves at least 20% of the whole file and fits the [10 Mbps average video limit](docs/configuration.md#limit-average-video-bitrate).

RABBIT encodes matching videos in 10-bit AV1. If every qualifying estimate exceeds the bitrate limit, the job goes to Review before encoding. If the finished encode runs above the limit, RABBIT keeps the validated output and logs a warning. If no result meets the quality and savings requirements, RABBIT copies the original streams into an MP4.

RABBIT tests the MP4 for decoding errors and saves it in the folder you chose. It leaves the original in place and never overwrites an existing file. [Metadata cleanup](docs/configuration.md#metadata-cleanup) is optional and off by default.

If a video fails or needs review, check History and the reports in `/errors`. The original stays in your library.

## Dashboard

The dashboard updates automatically as jobs progress. Choose **View log** on Overview to open the active video in Queue. You can also select it in History to follow its progress and events.

In **Queue**, show filenames to drag waiting files into order. Right-click a file or tap its handle to move it to the top or bottom. To change several files at once, check their boxes and choose **Move** or **Remove** above the list. Use **Edit job** to change a file’s destination or encoding profile.

**Stop** lets you finish the current file or stop now and choose whether to keep it in the queue. **Pause** and **Resume** work during VMAF search, encoding, passthrough and validation. Keep RABBIT running to preserve your progress.

Removing a job leaves the original file in place. Scan its folder to add it again.

Search History by filename or folder to see how long each job took, how much space it saved and why RABBIT chose **Encoded** or **Passthrough**. Passthrough keeps the original video and audio streams in the output MP4.

To run any job again, show filenames in History and choose **Add back to queue**. Check the profile and choose an unused output path. RABBIT keeps the previous attempt in History. If the original file changed, scan its folder again.

Right-click a job for actions specific to that file. Right-click the page background for shortcuts. Hold Shift while right-clicking to open the browser menu.

To keep history through a particular job, show filenames, right-click that job and choose **Clear newer history**. This removes later entries across all pages, including jobs hidden by filters. You can also delete one entry or choose **Clear history** to remove them all. Your videos and worker logs stay intact.

Keep `/state` between upgrades to preserve the queue, history and logs.

## Configuration

Show filenames and open **Settings** to edit or upload `config.local.toml`. RABBIT saves it in `/state` alongside your queue and history. The next job uses your new settings, even if it’s already queued. The current job keeps its original settings.

[config.toml](config.toml) lists the defaults. The [configuration guide](docs/configuration.md) covers nested folders, encoding profiles, video quality and file size.

## Down the Rabbit Hole

I’ve always been interested in video production and the shift from film to digital. I like digging into details like why a smooth sky sometimes turns into bands of color after compression, or how Dolby Digital and DTS encode surround sound.

When I started converting my library to AV1, I’d encode the same scene a few times to pick a CRF (the encoder’s quality setting). I enjoyed comparing the results, but doing that for every video took too long.

I built RABBIT to run those comparisons for me. I’ve been using it for a while and wanted to share it with anyone working through a large library.

## Contributing

Issues and pull requests are welcome. If a video scores well but looks bad, include the settings you used and describe what you see. Remove private filenames and paths from any logs you share.

<details>
<summary>Local tests and demo</summary>

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, run the tests from the project folder.

```sh
uv sync --locked
uv run --locked -m unittest discover
```

For the media tests, install the tools in the [Dockerfile](Dockerfile) and run `MEDIA_TESTS=1 uv run --locked -m unittest discover`.

To try the dashboard with sample data, run `uv run --locked -m tests.demo`. Sign in at [localhost:8080](http://127.0.0.1:8080) with `demo` for both the username and password. This demo simulates the queue and history. Folder imports require the worker.

For local development, [mount the source with Compose](docs/configuration.md#development-with-docker) or [run without Docker](docs/configuration.md#run-without-docker).

</details>

## Credits

- [ab-av1](https://github.com/alexheretic/ab-av1) by Alex Butler finds a CRF for each video.
- [VMAF](https://github.com/Netflix/vmaf) by Netflix scores the samples against the original.
- [SVT-AV1-HDR](https://github.com/juliobbv-p/SVT-AV1-HDR) by juliobbv-p is the [SVT-AV1](https://gitlab.com/AOMediaCodec/SVT-AV1) fork RABBIT uses to encode video.
- [QuickFatHedgehog’s FFmpeg builds](https://github.com/QuickFatHedgehog/FFmpeg-Builds-SVT-AV1-HDR) include SVT-AV1-HDR.

[MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md) · [FFmpeg licensing](https://ffmpeg.org/legal.html)
