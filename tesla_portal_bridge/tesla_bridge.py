import os
import json
import time
import hmac
import hashlib
import asyncio
import logging
from typing import Dict, Any, Optional
from aiohttp import web, ClientSession, ClientTimeout

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def load_config() -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "port": 8765,
        "ha_url": "http://supervisor/core",
        "ha_token": "",
        "ha_refresh_token": "",
        "ha_client_id": "",
        "go2rtc_url": "",
        "bridge_secret": "",
        "video_token_secret": "",
        "entities": {},
        "cameras": [],
    }

    for path in ("/data/options.json", CONFIG_PATH):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        for k, v in data.items():
                            if k == "entities_json" and isinstance(v, str) and v.strip():
                                defaults["entities"] = json.loads(v)
                            elif k == "cameras_json" and isinstance(v, str) and v.strip():
                                defaults["cameras"] = json.loads(v)
                            elif v not in (None, ""):
                                defaults[k] = v
                logging.info(f"Configurazione caricata da {path}")
                break
            except Exception as e:
                logging.error(f"Errore lettura {path}: {e}")

    defaults["port"] = int(os.getenv("PORT", defaults["port"]))
    sup_tok = os.getenv("SUPERVISOR_TOKEN", "").strip()
    if sup_tok:
        defaults["ha_url"] = "http://supervisor/core"
        defaults["ha_token"] = sup_tok
    else:
        defaults["ha_url"] = os.getenv("HA_URL", defaults["ha_url"])
        defaults["ha_token"] = os.getenv("HA_TOKEN", defaults.get("ha_token", ""))

    defaults["go2rtc_url"] = os.getenv("GO2RTC_URL", defaults.get("go2rtc_url", ""))
    defaults["bridge_secret"] = os.getenv("BRIDGE_SECRET", defaults.get("bridge_secret", ""))
    defaults["video_token_secret"] = os.getenv("VIDEO_TOKEN_SECRET", defaults.get("video_token_secret", ""))
    return defaults


CONFIG = load_config()


class HATokenManager:
    def __init__(self) -> None:
        self._token: str = str(CONFIG.get("ha_token", "") or "")
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get_token(self, session: ClientSession, force_refresh: bool = False) -> str:
        if self._token and not CONFIG.get("ha_refresh_token"):
            return self._token

        now = time.time()
        if not force_refresh and self._token and now < self._expires_at - 60:
            return self._token

        async with self._lock:
            now = time.time()
            if not force_refresh and self._token and now < self._expires_at - 60:
                return self._token

            refresh_token = str(CONFIG.get("ha_refresh_token", "") or "").strip()
            if not refresh_token:
                return self._token

            url = f"{CONFIG['ha_url'].rstrip('/')}/auth/token"
            form = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CONFIG.get("ha_client_id", f"{CONFIG['ha_url'].rstrip('/')}/"),
            }
            try:
                async with session.post(url, data=form, timeout=ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        self._token = data["access_token"]
                        self._expires_at = time.time() + int(data.get("expires_in", 1800))
                        return self._token
            except Exception as e:
                logging.error(f"Eccezione refresh token HA: {e}")
            return self._token


TOKEN_MGR = HATokenManager()


@web.middleware
async def security_middleware(request: web.Request, handler):
    path = request.path

    if path == "/health":
        return await handler(request)

    if path.startswith("/api/"):
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return web.json_response({"error": "Unauthorized"}, status=401)

        token = auth_header[7:]
        secret = str(CONFIG.get("bridge_secret", ""))
        if not secret or not hmac.compare_digest(token, secret):
            return web.json_response({"error": "Forbidden"}, status=403)

        return await handler(request)

    if path.startswith("/stream/"):
        cam_id = request.match_info.get("cam_id", "")
        exp_str = request.query.get("exp", "")
        token = request.query.get("token", "")

        try:
            exp = int(exp_str)
        except ValueError:
            return web.json_response({"error": "Invalid expiration"}, status=400)

        if time.time() > exp:
            return web.json_response({"error": "Token expired"}, status=403)

        vsecret = str(CONFIG.get("video_token_secret", ""))
        expected_msg = f"{cam_id}:{exp}".encode("utf-8")
        expected_sig = hmac.new(vsecret.encode("utf-8"), expected_msg, hashlib.sha256).hexdigest()

        if not vsecret or not hmac.compare_digest(token.lower(), expected_sig.lower()):
            return web.json_response({"error": "Invalid stream token"}, status=403)

        return await handler(request)

    return web.json_response({"error": "Not Found"}, status=404)


async def fetch_ha_state(session: ClientSession, entity_id: str) -> Optional[Dict[str, Any]]:
    if not entity_id:
        return None
    url = f"{CONFIG['ha_url'].rstrip('/')}/api/states/{entity_id}"
    for attempt in range(2):
        tok = await TOKEN_MGR.get_token(session, force_refresh=(attempt == 1))
        headers = {"Authorization": f"Bearer {tok}"}
        try:
            async with session.get(url, headers=headers, timeout=ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    return await resp.json()
                if resp.status == 401 and attempt == 0:
                    continue
                return None
        except Exception as e:
            logging.error(f"Errore lettura entità HA {entity_id}: {e}")
            return None
    return None


async def call_ha_service(session: ClientSession, domain: str, service: str, payload: Dict[str, Any]) -> bool:
    url = f"{CONFIG['ha_url'].rstrip('/')}/api/services/{domain}/{service}"
    for attempt in range(2):
        tok = await TOKEN_MGR.get_token(session, force_refresh=(attempt == 1))
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
        }
        try:
            async with session.post(url, headers=headers, json=payload, timeout=ClientTimeout(total=6)) as resp:
                if resp.status in (200, 201):
                    return True
                if resp.status == 401 and attempt == 0:
                    continue
                return False
        except Exception as e:
            logging.error(f"Errore chiamata servizio HA {domain}.{service}: {e}")
            return False
    return False


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "tesla_portal_bridge", "mode": "ha_addon"})


async def handle_status(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    entities = CONFIG.get("entities", {})

    tasks = [
        fetch_ha_state(session, entities.get("gate_main_switch", "")),
        fetch_ha_state(session, entities.get("gate_main_sensor", "")),
        fetch_ha_state(session, entities.get("gate_small_sensor", "")),
        fetch_ha_state(session, entities.get("alarm_panel", "")),
        fetch_ha_state(session, entities.get("climate", "")),
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)
    gate_main_sw, gate_main_sns, gate_small_sns, alarm_st, climate_st = [
        r if isinstance(r, dict) else None for r in results
    ]

    climate_attrs = climate_st.get("attributes", {}) if climate_st else {}
    return web.json_response({
        "gate_main": {
            "state": gate_main_sw.get("state") if gate_main_sw else "unknown",
            "open": (gate_main_sns.get("state") == "on") if gate_main_sns else None,
        },
        "gate_small": {
            "open": (gate_small_sns.get("state") == "on") if gate_small_sns else None,
        },
        "alarm": {
            "state": alarm_st.get("state") if alarm_st else "unknown",
        },
        "climate": {
            "current_temperature": climate_attrs.get("current_temperature"),
            "temperature": climate_attrs.get("temperature"),
            "hvac_mode": climate_st.get("state") if climate_st else "unknown",
        },
        "cameras": [
            {"id": c["id"], "name": c["name"]}
            for c in CONFIG.get("cameras", [])
        ],
    })


async def handle_gate_main(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    entity = CONFIG.get("entities", {}).get("gate_main_switch")
    ok = await call_ha_service(session, "switch", "toggle", {"entity_id": entity})
    return web.json_response({"success": ok}, status=200 if ok else 500)


async def handle_gate_small(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    entity = CONFIG.get("entities", {}).get("gate_small_button")
    ok = await call_ha_service(session, "button", "press", {"entity_id": entity})
    return web.json_response({"success": ok}, status=200 if ok else 500)


async def handle_alarm_arm(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    entity = CONFIG.get("entities", {}).get("alarm_panel")
    ok = await call_ha_service(session, "alarm_control_panel", "alarm_arm_away", {"entity_id": entity})
    return web.json_response({"success": ok}, status=200 if ok else 500)


async def handle_alarm_disarm(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    code = str(body.get("code", ""))
    entity = CONFIG.get("entities", {}).get("alarm_panel")
    ok = await call_ha_service(session, "alarm_control_panel", "alarm_disarm", {"entity_id": entity, "code": code})
    return web.json_response({"success": ok}, status=200 if ok else 500)


async def handle_climate_temp(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    temp = body.get("temperature")
    if temp is None:
        return web.json_response({"error": "Missing temperature"}, status=400)
    entity = CONFIG.get("entities", {}).get("climate")
    ok = await call_ha_service(session, "climate", "set_temperature", {"entity_id": entity, "temperature": float(temp)})
    return web.json_response({"success": ok}, status=200 if ok else 500)


async def handle_climate_mode(request: web.Request) -> web.Response:
    session: ClientSession = request.app["http_session"]
    try:
        body = await request.json()
    except Exception:
        body = {}
    mode = body.get("mode")
    if mode not in ("heat", "off"):
        return web.json_response({"error": "Invalid mode"}, status=400)
    entity = CONFIG.get("entities", {}).get("climate")
    ok = await call_ha_service(session, "climate", "set_hvac_mode", {"entity_id": entity, "hvac_mode": mode})
    return web.json_response({"success": ok}, status=200 if ok else 500)


async def open_upstream_stream(session: ClientSession, camera: Dict[str, Any], kind: str):
    stream_name = camera.get("go2rtc_stream", "")
    ha_entity = camera.get("ha_entity", "")
    go2rtc_base = CONFIG.get("go2rtc_url", "").rstrip("/")
    ha_base = CONFIG.get("ha_url", "").rstrip("/")

    if go2rtc_base and stream_name:
        if kind == "snapshot":
            g_url = f"{go2rtc_base}/api/frame.jpeg?src={stream_name}"
        elif kind == "mp4":
            g_url = f"{go2rtc_base}/api/stream.mp4?src={stream_name}"
        elif kind == "mjpeg":
            g_url = f"{go2rtc_base}/api/stream.mjpeg?src={stream_name}"
        else:
            g_url = ""

        if g_url:
            try:
                up = await session.get(g_url, timeout=ClientTimeout(total=None, connect=2.5))
                if up.status == 200:
                    return up
                up.close()
            except Exception:
                pass

    if ha_base and ha_entity and kind in ("snapshot", "mjpeg"):
        tok = await TOKEN_MGR.get_token(session)
        headers = {"Authorization": f"Bearer {tok}"}
        ha_path = f"/api/camera_proxy/{ha_entity}" if kind == "snapshot" else f"/api/camera_proxy_stream/{ha_entity}"
        try:
            up = await session.get(
                f"{ha_base}{ha_path}",
                headers=headers,
                timeout=ClientTimeout(total=None, connect=5),
            )
            if up.status == 200:
                return up
            up.close()
        except Exception as e:
            logging.error(f"Fallback HA camera_proxy fallito ({ha_entity}/{kind}): {e}")

    return None


async def handle_stream(request: web.Request) -> web.StreamResponse:
    cam_id = request.match_info.get("cam_id")
    kind = request.match_info.get("kind")

    if kind not in ("snapshot", "mp4", "mjpeg"):
        return web.json_response({"error": "Invalid stream kind"}, status=400)

    camera = next((c for c in CONFIG.get("cameras", []) if c["id"] == cam_id), None)
    if not camera:
        return web.json_response({"error": "Camera not found"}, status=404)

    session: ClientSession = request.app["http_session"]
    upstream = await open_upstream_stream(session, camera, kind)
    if upstream is None:
        return web.json_response({"error": "Stream service unavailable"}, status=502)

    ct = upstream.headers.get("Content-Type", "application/octet-stream")

    # Se lo stream MP4 è H.265/HEVC (non supportato in MSE da Chrome/Tesla), transcodifica al volo in H.264
    if kind == "mp4" and ("hvc1" in ct.lower() or "hev1" in ct.lower()):
        logging.info(f"Transcoding H.265 -> H.264 al volo per {cam_id}")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-loglevel", "error",
            "-probesize", "100000",
            "-analyzeduration", "500000",
            "-fflags", "+nobuffer+discardcorrupt",
            "-flags", "low_delay",
            "-f", "mp4",
            "-i", "pipe:0",
            "-an",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-profile:v", "baseline",
            "-level", "3.1",
            "-crf", "28",
            "-r", "12",
            "-g", "24",
            "-threads", "2",
            "-pix_fmt", "yuv420p",
            "-vf", "scale='min(720,iw)':-2",
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": 'video/mp4; codecs="avc1.42E01F"',
                "Cache-Control": "no-cache, no-store",
                "Access-Control-Allow-Origin": "*",
            },
        )
        await response.prepare(request)

        async def feed_stdin():
            try:
                async for chunk in upstream.content.iter_chunked(32768):
                    if proc.stdin is None or proc.stdin.is_closing():
                        break
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
            except Exception:
                pass
            finally:
                try:
                    if proc.stdin and not proc.stdin.is_closing():
                        proc.stdin.close()
                except Exception:
                    pass
                upstream.close()

        feeder = asyncio.create_task(feed_stdin())
        try:
            while proc.stdout:
                out = await proc.stdout.read(32768)
                if not out:
                    break
                await response.write(out)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception as e:
            logging.debug(f"Transcode stream chiuso ({cam_id}): {e}")
        finally:
            feeder.cancel()
            upstream.close()
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
        return response

    response = web.StreamResponse(
        status=upstream.status,
        reason=upstream.reason,
        headers={
            "Content-Type": ct,
            "Cache-Control": "no-cache, no-store",
            "Access-Control-Allow-Origin": "*",
        },
    )
    await response.prepare(request)

    try:
        async for chunk in upstream.content.iter_chunked(65536):
            await response.write(chunk)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    except Exception as e:
        logging.debug(f"Stream chiuso ({cam_id}/{kind}): {e}")
    finally:
        upstream.close()

    return response


async def on_startup(app: web.Application) -> None:
    app["http_session"] = ClientSession()


async def on_cleanup(app: web.Application) -> None:
    await app["http_session"].close()


def create_app() -> web.Application:
    app = web.Application(middlewares=[security_middleware])
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/status", handle_status)
    app.router.add_post("/api/gate/main", handle_gate_main)
    app.router.add_post("/api/gate/small", handle_gate_small)
    app.router.add_post("/api/alarm/arm", handle_alarm_arm)
    app.router.add_post("/api/alarm/disarm", handle_alarm_disarm)
    app.router.add_post("/api/climate/temp", handle_climate_temp)
    app.router.add_post("/api/climate/mode", handle_climate_mode)
    app.router.add_get("/stream/{cam_id}/{kind}", handle_stream)
    return app


if __name__ == "__main__":
    logging.info(f"Avvio Tesla Portal Bridge sulla porta {CONFIG['port']}...")
    web.run_app(create_app(), host="0.0.0.0", port=CONFIG["port"])
