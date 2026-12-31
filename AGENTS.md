# Working on RABBIT

RABBIT runs a Python worker and a FastAPI dashboard in one container. The dashboard uses Jinja and plain JavaScript. The worker runs ab-av1, FFmpeg and FFprobe.

## Keep changes small

- Follow YAGNI (you aren't going to need it). Build only what the user needs today. Avoid speculative settings, abstractions and dependencies.
- Follow the Ponytail principle. Trace the workflow first. Can you solve the problem by removing code or changing a setting? If you need code, reuse what RABBIT or its tools already provide. Stop when the simplest correct solution passes the test.
- Reproduce bugs and fix the root cause. If the bitrate looks wrong, trace the value from the media probe to the screen before changing the display.
- Keep encoding decisions in the worker. Show the decision and its reason in the dashboard.
- Use plain English. Keep setup in the README, defaults in `config.toml` and detailed examples in `docs/configuration.md`. Link to upstream documentation for encoder options.

## Build the dashboard

- Render HTML with FastAPI and Jinja in `rabbit/templates/`. Reuse macros and partials for components that appear on several pages.
- Use Basecoat for controls. Its bundled stylesheet includes Tailwind CSS. Only use utility classes that the bundle contains. Put custom styles in `rabbit/static/app.css` and leave the vendor file unchanged.
- Use Flexbox for new layouts. Set spacing with `gap`, let controls wrap on narrow screens and give flexible text containers `min-width: 0` so long filenames fit.
- Keep the dashboard within the viewport. Scroll long lists and details inside their panels. Switching History jobs or expanding logs must keep the header and job list in place.
- Reuse the existing theme variables and SVG icons. Give icon buttons accessible names and keep keyboard focus visible.
- Keep interactions in plain JavaScript in `rabbit/static/app.js`. Use server-sent events for change notifications and HTTP for actions. Preserve selections, open logs, scroll position and unsaved input during automatic refreshes.
- Try the affected workflow on wide, narrow and short screens, in both themes and with filenames hidden. Check for clipped controls, page jumps and lost scroll positions after a refresh. Include empty queues and long filenames when relevant.
- For every UI change, include a screenshot or GIF of the change in the pull request summary. Use demo data to keep private filenames and paths out of the capture.

## Protect the library

- Only import selected folders. Never queue the library root, modify originals or overwrite existing outputs.
- Validate temporary files before publishing them. Keep the queue recoverable across restarts and prevent duplicate outputs.
- Measure average bitrate on the primary video stream and savings on the whole file. Label estimates clearly.
- In privacy mode, hide identifying details in filenames, paths, events and errors. Keep real progress and metrics visible.
- Keep private settings, credentials, logs and media out of Git. Get approval before adding media files or video generation code to the repository.
- When settings or Compose change, update the examples and any existing private `.env` and `config.local.toml` reference copies. Preserve deployment values, validate the merged config, and flag anything you couldn't verify.

## Test user behavior

Keep tests in `tests/`. For a bug, reproduce the failure in a test before fixing it. Extend existing coverage where possible.

- Use integration tests for workflows. Exercise the FastAPI routes with temporary folders and SQLite databases. Run the JavaScript for changes to clicks or live updates.
- Assert the result. After removing a waiting job, restart the worker and make sure that the job stays out of the queue and the original still exists.
- Avoid tests that only match markup, wording or mock calls. Use unit tests for calculations and policy boundaries.
- Simulate failures where they occur. Wait for state changes with a timeout instead of sleeping for a fixed time.

Run `uv run --locked -m unittest discover` for code changes. For media changes, use `MEDIA_TESTS=1 uv run --locked -m unittest discover` with the tools in the Dockerfile. Report any skipped tests and why you skipped them.

Review the diff and keep related changes together. Get explicit permission before committing, pushing, rewriting history or publishing a release.

Use Conventional Commits with an optional scope, for example `fix(search): retry lower VMAF targets` or `docs: explain bitrate limits`.
