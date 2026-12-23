"""pyro_camera_api con utente e password diversi per ogni telecamera Reolink
(l'originale usa per tutte le Reolink le stesse CAM_USER/CAM_PWD)."""
import uvicorn
from pyro_camera_api.camera.adapters.reolink import ReolinkCamera
from pyro_camera_api.camera.registry import CAMERA_REGISTRY
from pyro_camera_api.core.config import RAW_CONFIG
from pyro_camera_api.main import app

for chiave, cam in CAMERA_REGISTRY.items():
    if isinstance(cam, ReolinkCamera):
        cam.username = RAW_CONFIG[chiave].get("username", cam.username)
        cam.password = RAW_CONFIG[chiave].get("password", cam.password)
        cam.protocol = RAW_CONFIG[chiave].get("protocol", cam.protocol)

uvicorn.run(app, host="0.0.0.0", port=8081)
