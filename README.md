# RABBIT

RABBIT is a self-hosted AV1 video encoder. It queues folders you choose, tests sample clips with ab-av1 and uses VMAF to choose a quality setting for each file.

## Get started

Build the image and copy the example settings.

```sh
docker build -t rabbit:latest .
cp .env.example .env
```

Set the three folder paths and `WEB_PASSWORD` in `.env`. Give the container user write access to the library, state and error folders. Results default to `/library/output`.

```sh
docker compose up -d --pull never
```

Open [localhost:8600](http://127.0.0.1:8600) and sign in as `admin`. Click the eye icon, choose **Add folder**, then preview and queue the files.

[Configuration](docs/configuration.md) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
