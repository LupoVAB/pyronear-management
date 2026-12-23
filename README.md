# Pyronear management service

Companion service for a self-hosted [Pyronear](https://github.com/pyronear) installation. It lets an administrator
manage cameras, their calibration and the Telegram bot from the platform, without touching files on the server.

> Early version, written for our own installation. The code comments and the field names of its API are in Italian.
> Camera detection was tested with simulated cameras and public webcams, not yet with a real one. The position
> estimate was validated in simulation only.

| File | Purpose |
|---|---|
| `gestore.py` | FastAPI service behind the pages: cameras, calibration, Telegram settings |
| `riconosci.py` | Detects brand and type of a camera (Reolink, Hikvision/Linovision ISAPI, ONVIF, RTSP) |
| `geo.py` | Estimates where the smoke is, by following the line of sight on a terrain model |
| `avvia_api.py` | Starts pyro-api with richer Telegram alerts: picture, map, position, labelling buttons |
| `avvia_camera.py` | Starts pyro-camera-api with separate credentials for each Reolink camera |
| `supervisore.py` | Restarts the camera API and the engine when the list of cameras changes |

![Camera management](docs/camera-management.png)
![Calibration](docs/calibration.png)
![Telegram settings](docs/telegram.png)

The pages are in [this branch](https://github.com/LupoVAB/new-pyro-platform/tree/feat/telegram-calibration) of the platform.

## How it runs

`gestore.py` runs on the `pyronear/pyro-camera-api` image, whose adapters it uses to take the test picture:

```yaml
gestore:
  image: pyronear/pyro-camera-api:latest
  command: python -m uvicorn gestore:app --app-dir /gestione --host 0.0.0.0 --port 5060
  environment:
    API_URL: http://api:5050
    ORGANIZZAZIONE: my-organization   # the new cameras are created in this one
    SUPERADMIN_LOGIN: ${SUPERADMIN_LOGIN}   # renews the camera tokens before they expire
    SUPERADMIN_PWD: ${SUPERADMIN_PWD}
  volumes:
    - ./data:/usr/src/app/data          # credentials.json, shared with the camera API and the engine
    - ./gestione:/gestione:ro           # this repository
    - ./shared:/condivisi               # calibrations, Telegram settings, terrain cache
```

The engine and the camera API are started through `supervisore.py`:

```yaml
command: python /gestione/supervisore.py --attendi-telecamere --ritardo 10 -- python run.py --pyro_camera_api_url http://camera-api:8081
```

## Security

- Every request carries the token of the platform, and pyro-api confirms that it belongs to an administrator.
- Camera passwords stay in `credentials.json` and are never returned.
- Detection first identifies a camera without credentials, then stops at the first refused login: many cameras lock
  after a few failed attempts.

Terrain: [Terrain Tiles](https://registry.opendata.aws/terrain-tiles/). Maps: © OpenStreetMap contributors.
Licensed under Apache 2.0, like Pyronear.
